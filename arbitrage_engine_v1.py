"""Read-only binary complete-set opportunity scanner. No order execution."""
import json
import time
import math
import requests
from threading import Thread, Lock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import sqlite3
import shutil
from ws_observer import Observer
from multi_outcome import inspect_events
from concurrent.futures import ThreadPoolExecutor

LOCK = Lock()
STATE = {"started_at":time.time(),"last_scan":None,"cycles":0,"markets":0,"checked":0,"stale":0,"missing":0,"errors":0,"opportunities":0,"recent":[],"last_error":None}

def serve():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/status':
                self.send_error(404); return
            with LOCK:
                data=json.dumps(STATE).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Cache-Control','no-store')
            self.end_headers(); self.wfile.write(data)
        def log_message(self,*args): pass
    ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()

BASE = "https://clob.polymarket.com"
MIN_ROI = .02
MIN_COST = 50
# Conservative provisional reserve per share per leg; not a verified fee quote.
RESERVE = .025

def levels(book):
    return sorted((float(x["price"]), float(x["size"])) for x in book.get("asks", [])
                  if 0 < float(x["price"]) < 1 and float(x["size"]) > 0
                  and math.isfinite(float(x["size"])))

def evaluate(a, b, min_roi=MIN_ROI, reserve=RESERVE):
    a, b = levels(a), levels(b)
    i = j = 0
    shares = cost = 0.
    while i < len(a) and j < len(b):
        p, x = a[i]
        q, y = b[j]
        unit = p + q + 2 * reserve
        if unit > 1 / (1 + min_roi):
            break
        n = min(x, y)
        shares += n
        cost += n * unit
        a[i], b[j] = (p, x-n), (q, y-n)
        if x <= y: i += 1
        if y <= x: j += 1
    if cost < MIN_COST:
        return None
    return dict(shares=shares, estimated_cost=cost, estimated_profit=shares-cost,
                estimated_roi_pct=100*(shares-cost)/cost, fee_reserve_per_leg=reserve)

def discover(session):
    seen=set()
    for offset in range(0,1500,100):
        r=session.get("https://gamma-api.polymarket.com/markets",params={"active":"true","closed":"false","limit":100,"offset":offset,"order":"volume24hr","ascending":"false"},timeout=10)
        r.raise_for_status()
        page=r.json()
        for m in page:
            if not m.get("acceptingOrders") or not m.get("enableOrderBook"): continue
            try:
                ids=m["clobTokenIds"]
                ids=json.loads(ids) if isinstance(ids,str) else ids
                outcomes=m["outcomes"]
                outcomes=json.loads(outcomes) if isinstance(outcomes,str) else outcomes
                mid=str(m["id"])
                if mid not in seen and len(ids)==2 and len(set(ids))==2 and set(str(x).lower() for x in outcomes)=={"yes","no"}:
                    seen.add(mid)
                    yield mid,ids
                    if len(seen)>=500: return
            except (KeyError,TypeError,ValueError): continue
        if len(page)<100: return

def fetch_batch(batch):
    requested_at=time.monotonic()
    response=requests.post(BASE+'/books',json=[{'token_id':str(t)} for _,ids in batch for t in ids],timeout=8)
    response.raise_for_status()
    return batch,{str(b['asset_id']):b for b in response.json()},requested_at

def scan(session, markets, counts, observer=None):
    batches=[markets[i:i+20] for i in range(0,len(markets),20)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures=[pool.submit(fetch_batch,batch) for batch in batches]
        from concurrent.futures import as_completed
        for future in as_completed(futures):
            try:
                batch,books,requested_at=future.result()
            except (requests.RequestException,ValueError,KeyError,TypeError):
                counts['batch_errors']+=1
                continue
            if observer: observer.seed(books,requested_at)
            yield from inspect_batch(batch,books,counts)

def inspect_batch(batch,books,counts):
        for mid,ids in batch:
            if any(str(t) not in books for t in ids):
                counts['missing']+=1; continue
            a,b=(books[str(t)] for t in ids)
            try:
                now=time.time()*1000
                ts=[float(x["timestamp"]) for x in (a,b)]
                if any(not 0 <= now-t <= 5000 for t in ts) or abs(ts[0]-ts[1])>2000:
                    counts['stale']+=1; continue
                counts['checked']+=1
                aa,bb=levels(a),levels(b)
                if aa and bb:
                    gross=100*(1/(aa[0][0]+bb[0][0])-1)
                    old=counts['best_gross_roi_pct']
                    counts['best_gross_roi_pct']=gross if old is None else max(old,gross)
                    for threshold in (0.5,1,2,3,5):
                        if gross>=threshold: counts['gross_thresholds'][str(threshold)]+=1
                    roi=100*(1/(aa[0][0]+bb[0][0]+2*RESERVE)-1)
                    old=counts['best_quote_roi_pct']
                    counts['best_quote_roi_pct']=roi if old is None else max(old,roi)
                result=evaluate(a,b)
            except (KeyError,TypeError,ValueError,OverflowError):
                continue
            if result: yield dict(market_id=mid,**result)

def multi_loop():
    session=requests.Session()
    while True:
        try:
            from paper_tracker import settle_positions
            settle_positions(session)
            report=inspect_events(session)
        except Exception as exc:
            report={"error":type(exc).__name__,"observed_at":time.time()}
        with LOCK:
            STATE["multi_outcome"]=report
        time.sleep(60)

def maintain_history(db):
    # Only disposable scan samples. Never touch signals or paper databases.
    free=shutil.disk_usage('/arb-data').free
    db.execute('DELETE FROM samples WHERE observed_at<?',(time.time()-86400,))
    db.commit()
    pages=db.execute('PRAGMA page_count').fetchone()[0]
    unused=db.execute('PRAGMA freelist_count').fetchone()[0]
    page_size=db.execute('PRAGMA page_size').fetchone()[0]
    live_bytes=(pages-unused)*page_size
    result=dict(free_bytes=free,history_bytes=pages*page_size,reusable_bytes=unused*page_size,compaction='not_needed')
    if pages and unused/pages>=.15:
        # VACUUM requires temporary disk space; do not attempt on a full volume.
        if free>=2*live_bytes+32*1024*1024:
            db.execute('VACUUM')
            result['compaction']='completed'
        else:
            result['compaction']='deferred_low_disk'
    result['free_bytes']=shutil.disk_usage('/arb-data').free
    return result

def main():
    # One-time emergency reset of disposable scan history only.
    # Preserve signals in the same database; reuse freed pages even if VACUUM cannot run.
    db=sqlite3.connect('/arb-data/history.sqlite3')
    db.execute('CREATE TABLE IF NOT EXISTS samples (observed_at REAL, payload TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS maintenance_flags (name TEXT PRIMARY KEY)')
    if not db.execute("SELECT 1 FROM maintenance_flags WHERE name='emergency_samples_20261217'").fetchone():
        try:
            db.execute('DELETE FROM samples')
            db.execute("INSERT INTO maintenance_flags VALUES ('emergency_samples_20261217')")
            db.commit()
            print('Emergency scan history cleared; signals and PAPER databases preserved',flush=True)
        except sqlite3.Error as exc:
            db.rollback()
            print('Emergency cleanup failed:',str(exc),flush=True)
    db.execute('CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY, observed_at REAL, payload TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS samples (observed_at REAL, payload TEXT)')
    STATE['recent']=[json.loads(row[0]) for row in db.execute('SELECT payload FROM signals ORDER BY id DESC LIMIT 100')]
    STATE['opportunities']=db.execute('SELECT count(*) FROM signals').fetchone()[0]
    db.execute('CREATE INDEX IF NOT EXISTS samples_time ON samples(observed_at)')
    db.commit()
    # Delete only regenerable scan samples, never signals or paper portfolios.
    try:
        db.execute('DELETE FROM samples WHERE observed_at<?',(time.time()-86400,))
        db.commit()
    except sqlite3.Error as exc:
        db.rollback()
        print('history cleanup deferred:',str(exc),flush=True)
    Thread(target=serve,daemon=True).start()
    Thread(target=multi_loop,daemon=True).start()
    observer=Observer()
    session=requests.Session()
    markets=[]
    refresh=0
    seen={}
    last_sample=0
    last_maintenance=-1e12
    while True:
        started=time.monotonic()
        counts=dict(batch_errors=0,checked=0,stale=0,missing=0,best_quote_roi_pct=None,best_gross_roi_pct=None,gross_thresholds={str(t):0 for t in (0.5,1,2,3,5)})
        error=None
        try:
            if started>=refresh:
                markets=list(discover(session))
                observer.subscribe(markets)
                refresh=started+300
            for result in scan(session,markets,counts,observer):
                mid=result["market_id"]
                if started-seen.get(mid,-1e9)>=60:
                    print(json.dumps(result),flush=True)
                    seen[mid]=started
                    with LOCK:
                        record=dict(result,observed_at=time.time())
                        db.execute('INSERT INTO signals(observed_at,payload) VALUES (?,?)',(record['observed_at'],json.dumps(record)))
                        db.commit()
                        STATE['opportunities']+=1
                        STATE['recent']=( [dict(result,observed_at=time.time())]+STATE['recent'])[:100]
        except (requests.RequestException,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
            db.rollback()
            error=type(exc).__name__
        windows={}
        for hours in (1,24,72):
            rows=db.execute("SELECT max(json_extract(payload,'$.best_gross_roi_pct')),max(json_extract(payload,'$.best_quote_roi_pct')) FROM samples WHERE observed_at>=?",(time.time()-hours*3600,)).fetchone()
            windows[str(hours)]={k:max(v for v in (old,counts[field]) if v is not None) if old is not None or counts[field] is not None else None for k,old,field in zip(('gross','reserved'),rows,('best_gross_roi_pct','best_quote_roi_pct'))}
        with LOCK:
            STATE['websocket']=observer.status()
            STATE['roi_windows']=windows
            STATE.update(counts,markets=len(markets),last_scan=time.time(),last_error=error or ('BatchError' if counts['batch_errors'] else None),cycle_seconds=round(time.monotonic()-started,3))
            STATE['cycles']+=1
            STATE['errors']+=int(error is not None)+counts['batch_errors']
            summary={k:v for k,v in STATE.items() if k!='recent'}
        if started-last_maintenance>=86400:
            try:
                maintenance=maintain_history(db)
            except sqlite3.Error as exc:
                db.rollback()
                maintenance=dict(error=str(exc))
            with LOCK:
                STATE['storage_maintenance']=maintenance
            last_maintenance=started
        free=shutil.disk_usage('/arb-data').free
        with LOCK:
            STATE['storage']=dict(free_bytes=free,history_paused=free<32*1024*1024)
        try:
            if started-last_sample>=60:
                db.execute('DELETE FROM samples WHERE observed_at<?',(time.time()-86400,))
                if free>=32*1024*1024:
                    compact={k:counts[k] for k in ('best_gross_roi_pct','best_quote_roi_pct','checked','gross_thresholds')}
                    db.execute('INSERT INTO samples VALUES (?,?)',(time.time(),json.dumps(compact)))
                db.commit()
                last_sample=started
        except sqlite3.Error as exc:
            db.rollback()
            print('history write deferred:',str(exc),flush=True)
        if error or summary['cycles']%12==1:
            print(json.dumps(summary),flush=True)
        time.sleep(max(0,5-(time.monotonic()-started)))

if __name__=="__main__":
    main()

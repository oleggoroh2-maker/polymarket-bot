"""Read-only binary complete-set opportunity scanner. No order execution."""
import json
import time
import math
import requests

BASE = "https://clob.polymarket.com"
MIN_ROI = .02
MIN_COST = 50
# Conservative provisional reserve per share per leg; not a verified fee quote.
RESERVE = .025

def levels(book):
    return sorted((float(x["price"]), float(x["size"])) for x in book.get("asks", [])
                  if 0 < float(x["price"]) < 1 and float(x["size"]) > 0
                  and math.isfinite(float(x["size"])))

def evaluate(a, b):
    a, b = levels(a), levels(b)
    i = j = 0
    shares = cost = 0.
    while i < len(a) and j < len(b):
        p, x = a[i]
        q, y = b[j]
        unit = p + q + 2 * RESERVE
        if unit > 1 / (1 + MIN_ROI):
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
                estimated_roi_pct=100*(shares-cost)/cost, fee_reserve_per_leg=RESERVE)

def discover(session):
    # Bounded rotating universe, refreshed by caller; not full market coverage.
    r = session.get("https://gamma-api.polymarket.com/markets",
                    params={"active":"true","closed":"false","limit":100,
                            "order":"volume24hr","ascending":"false"}, timeout=10)
    r.raise_for_status()
    for m in r.json():
        if not m.get("acceptingOrders") or not m.get("enableOrderBook"):
            continue
        try:
            ids = m["clobTokenIds"]
            ids = json.loads(ids) if isinstance(ids,str) else ids
            outcomes = m["outcomes"]
            outcomes = json.loads(outcomes) if isinstance(outcomes,str) else outcomes
            if len(ids)==2 and len(set(ids))==2 and set(str(x).lower() for x in outcomes)=={"yes","no"}:
                yield str(m["id"]), ids
        except (KeyError, TypeError, ValueError):
            continue

def scan(session, markets):
    for start in range(0,len(markets),20):
        batch=markets[start:start+20]
        response=session.post(BASE+"/books",json=[{"token_id":str(t)} for _,ids in batch for t in ids],timeout=8)
        response.raise_for_status()
        books={str(b["asset_id"]):b for b in response.json()}
        for mid,ids in batch:
            if any(str(t) not in books for t in ids): continue
            a,b=(books[str(t)] for t in ids)
            try:
                now=time.time()*1000
                ts=[float(x["timestamp"]) for x in (a,b)]
                if any(not 0 <= now-t <= 5000 for t in ts) or abs(ts[0]-ts[1])>2000: continue
                result=evaluate(a,b)
            except (KeyError,TypeError,ValueError,OverflowError):
                continue
            if result: yield dict(market_id=mid,**result)

def main():
    session=requests.Session()
    markets=[]
    refresh=0
    seen={}
    while True:
        started=time.monotonic()
        try:
            if started>=refresh:
                markets=list(discover(session))
                refresh=started+300
            for result in scan(session,markets):
                mid=result["market_id"]
                if started-seen.get(mid,-1e9)>=60:
                    print(json.dumps(result),flush=True)
                    seen[mid]=started
        except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
            print(json.dumps({"error":type(exc).__name__}),flush=True)
        time.sleep(max(0,5-(time.monotonic()-started)))

if __name__=="__main__":
    main()

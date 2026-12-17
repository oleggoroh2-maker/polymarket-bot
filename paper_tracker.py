import sqlite3
import json
import time
import math
import threading

_gate=threading.Lock()
_recent={}
_suppressed=0

DB='/arb-data/paper.sqlite3'
def connect():
    db=sqlite3.connect(DB,timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, ts REAL, payload TEXT)')
    db.execute("""CREATE TABLE IF NOT EXISTS paper_positions (
        event_id TEXT PRIMARY KEY, opened_at REAL NOT NULL,
        cost REAL NOT NULL CHECK(cost>0 AND cost<=50),
        payload TEXT NOT NULL, settled_at REAL, payout REAL CHECK(payout>=0))""")
    db.commit()
    return db

def portfolio(db):
    count,opened,locked,pnl,spent=db.execute("""
        SELECT count(*),coalesce(sum(settled_at IS NULL),0),
        coalesce(sum(CASE WHEN settled_at IS NULL THEN cost ELSE 0 END),0),
        coalesce(sum(CASE WHEN settled_at IS NOT NULL THEN payout-cost ELSE 0 END),0),
        coalesce(sum(cost),0) FROM paper_positions
    """).fetchone()
    return dict(starting_balance=1000,cash=1000+pnl-locked,
                locked_capital=locked,realized_pnl=pnl,open_positions=opened,
                trades=count,settled_positions=count-opened,total_deployed=spent,
                equity_at_cost=1000+pnl)

def reserve_paper(db,record):
    # Fail closed: no caller currently authorizes payout rules or fee semantics.
    if record.get('payout_rules_verified') is not True or record.get('fee_semantics_verified') is not True or record.get('strict_fresh') is not True:
        raise ValueError('PAPER_VERIFICATION_REQUIRED')
    cost=float(record['total_cost'])
    roi=float(record['net_roi'])
    if not math.isfinite(cost) or not math.isfinite(roi) or not 0<cost<=50 or roi<2:
        raise ValueError('PAPER_LIMIT')
    db.execute('BEGIN IMMEDIATE')
    try:
        p=portfolio(db)
        if p['open_positions']>=10 or p['cash']<cost:
            raise ValueError('PAPER_CAPITAL_LIMIT')
        db.execute('INSERT INTO paper_positions(event_id,opened_at,cost,payload) VALUES (?,?,?,?)',
                   (str(record['event_id']),time.time(),cost,json.dumps(record)))
        db.commit()
    except Exception:
        db.rollback()
        raise

def payout_structure(event,tokens):
    if event.get('negRisk') is not True or event.get('negRiskAugmented') is not False:
        raise ValueError('PAYOUT_STRUCTURE_UNVERIFIED')
    expected=[]
    for m in event['markets']:
        if m.get('negRisk') is not True or m.get('closed') is not False or m.get('acceptingOrders') is not True:
            raise ValueError('PAYOUT_MARKET_INACTIVE_OR_UNVERIFIED')
        ids=m['clobTokenIds']
        outcomes=m['outcomes']
        if isinstance(ids,str): ids=json.loads(ids)
        if isinstance(outcomes,str): outcomes=json.loads(outcomes)
        if len(ids)!=2 or len(outcomes)!=2 or set(outcomes)!={'Yes','No'}:
            raise ValueError('PAYOUT_OUTCOMES_INVALID')
        expected.append(str(ids[outcomes.index('Yes')]))
    if len(expected)<3 or len(set(expected))!=len(expected) or sorted(expected)!=sorted(map(str,tokens)):
        raise ValueError('PAYOUT_SET_INCOMPLETE')
    return True

def market_rates(session,eid,tokens,record):
    response=session.get('https://gamma-api.polymarket.com/events/'+str(eid),timeout=5)
    response.raise_for_status()
    event=response.json()
    record['fee_diagnostics']=[dict(market_id=m.get('id'),feesEnabled=m.get('feesEnabled'),feeSchedule=m.get('feeSchedule'),feeType=m.get('feeType')) for m in event['markets']]
    payout_structure(event,tokens)
    mapping={}
    for m in event['markets']:
        ids=m['clobTokenIds']
        if isinstance(ids,str): ids=json.loads(ids)
        if not set(map(str,ids)).intersection(tokens): continue
        if m.get('feesEnabled') is False:
            rate=0.
        else:
            schedule=m.get('feeSchedule') or {}
            if m.get('feesEnabled') is not True or schedule.get('exponent')!=1 or schedule.get('takerOnly') is not True:
                raise ValueError('FEE_SCHEDULE_UNVERIFIED')
            rate=float(schedule['rate'])
            if not math.isfinite(rate) or not 0<=rate<=1: raise ValueError('INVALID_FEE_SCHEDULE')
        for t in ids: mapping[str(t)]=rate
    if not all(t in mapping for t in tokens): raise ValueError('FEE_SCHEDULE_MISSING')
    return [mapping[t] for t in tokens]

def verify(session,eid,title,tokens,prices,roi,source='rest'):
    global _suppressed
    key=(str(eid),tuple(sorted(map(str,tokens))))
    with _gate:
        now=time.monotonic()
        if now-_recent.get(key,-1e9)<60:
            _suppressed+=1
            return dict(status='SKIPPED',reason='DUPLICATE_WINDOW')
        _recent[key]=now
        for k,v in list(_recent.items()):
            if now-v>600: del _recent[k]
    record=dict(engine_version='v3.1',source=source,event_id=eid,title=title,tokens=tokens,prices=prices,gross_roi=roi,observed_at=time.time(),status='REJECTED')
    try:
        time.sleep(.5)
        start=time.monotonic()
        response=session.post('https://clob.polymarket.com/books',json=[{'token_id':t} for t in tokens],timeout=8)
        response.raise_for_status()
        books={str(b['asset_id']):b for b in response.json()}
        record['snapshot_latency_ms']=round((time.monotonic()-start)*1000)
        if time.monotonic()-start>2: raise ValueError('SLOW_SNAPSHOT')
        costs=[]
        fills=[]
        stamps=[float(books[t]['timestamp']) for t in tokens]
        now=time.time()*1000
        record['strict_fresh']=all(0<=now-s<=5000 for s in stamps) and max(stamps)-min(stamps)<=2000
        for t in tokens:
            remaining=20.
            cost=0.
            leg=[]
            for p,s in sorted((float(a['price']),float(a['size'])) for a in books[t]['asks']):
                if not (0<p<1 and s>0 and math.isfinite(s)): continue
                take=min(s,remaining)
                cost+=p*take
                leg.append((p,take))
                remaining-=take
                if remaining<=1e-9: break
            if remaining>1e-9: raise ValueError('INSUFFICIENT_DEPTH')
            costs.append(cost)
            fills.append(leg)
        record['verified_snapshot_cost']=sum(costs)
        record['depth_gross_roi']=100*(20/sum(costs)-1)
        if sum(costs)>50: raise ValueError('STAKE_LIMIT')
        if record['depth_gross_roi']<2: raise ValueError('GROSS_BELOW_MINIMUM')
        rates=[]
        for t in tokens:
            r=session.get('https://clob.polymarket.com/fee-rate',params={'token_id':t},timeout=5)
            r.raise_for_status()
            rate=float(r.json()['base_fee'])
            if not math.isfinite(rate) or rate<0: raise ValueError('INVALID_FEE')
            rates.append(rate)
        record['reported_base_fees']=rates
        # Scenario estimates only: API base_fee units are not established.
        scenarios={}
        for rate in (0.01,0.05,0.10):
            fee=sum(round(q*rate*p*(1-p),5) for leg in fills for p,q in leg)
            total=sum(costs)+fee
            scenarios[str(rate)]=dict(fee_usdc=fee,net_roi=100*(20/total-1),total_cost=total)
        record['fee_scenarios_unverified']=scenarios
        actual=market_rates(session,eid,tokens,record)
        record['payout_structure_checked']=True
        record['market_fee_rates']=actual
        record['fee_source']='gamma_feeSchedule'
        fee=sum(round(q*rate*p*(1-p),5) for rate,leg in zip(actual,fills) for p,q in leg)
        total=sum(costs)+fee
        record['fee_usdc']=fee
        record['net_roi']=100*(20/total-1)
        record['total_cost']=total
        if total>50: raise ValueError('STAKE_LIMIT_WITH_FEES')
        if record['net_roi']<2: raise ValueError('NET_BELOW_MINIMUM')
        if not record['strict_fresh']: raise ValueError('STALE_BOOKS')
        record['reason']='PAYOUT_RULES_REVIEW_REQUIRED'
    except ValueError as exc:
        record['reason']=str(exc)[:120]
    except Exception as exc:
        record['reason']=type(exc).__name__
    with connect() as db:
        db.execute('INSERT INTO observations(ts,payload) VALUES (?,?)',(record['observed_at'],json.dumps(record)))
    return record

def settle_positions(session):
    # Only final, explicitly resolved outcomes; never infer settlement from quotes.
    with connect() as db:
        pending=db.execute('SELECT event_id,payload FROM paper_positions WHERE settled_at IS NULL').fetchall()
    for eid,payload in pending:
        try:
            record=json.loads(payload)
            response=session.get('https://gamma-api.polymarket.com/events/'+eid,timeout=5)
            response.raise_for_status()
            event=response.json()
            if event.get('closed') is not True: continue
            outcomes={}
            for m in event['markets']:
                if m.get('closed') is not True or m.get('umaResolutionStatus')!='resolved': continue
                ids=m['clobTokenIds']; prices=m['outcomePrices']
                if isinstance(ids,str): ids=json.loads(ids)
                if isinstance(prices,str): prices=json.loads(prices)
                if len(ids)!=2 or len(prices)!=2: continue
                values=list(map(float,prices))
                if sorted(values)!=[0.,1.]: continue
                outcomes.update(zip(map(str,ids),values))
            tokens=list(map(str,record['tokens']))
            if not all(t in outcomes for t in tokens): continue
            shares=float(record['shares'])
            if not math.isfinite(shares) or shares<=0: continue
            payout=shares*sum(outcomes[t] for t in tokens)
            with connect() as db:
                db.execute('UPDATE paper_positions SET settled_at=?,payout=? WHERE event_id=? AND settled_at IS NULL',
                           (time.time(),payout,eid))
        except Exception:
            continue

def summary():
    with connect() as db:
        capital=portfolio(db)
        positions=[dict(event_id=e,opened_at=o,cost=c,settled_at=s,payout=p) for e,o,c,s,p in db.execute('SELECT event_id,opened_at,cost,settled_at,payout FROM paper_positions ORDER BY opened_at DESC LIMIT 100')]
        count=db.execute('SELECT count(*) FROM observations').fetchone()[0]
        recent=[json.loads(r[0]) for r in db.execute('SELECT payload FROM observations ORDER BY id DESC LIMIT 20')]
        reasons=dict(db.execute("SELECT coalesce(json_extract(payload,'$.reason'),'UNKNOWN'),count(*) FROM observations GROUP BY 1"))
        current_reasons=dict(db.execute("SELECT coalesce(json_extract(payload,'$.reason'),'UNKNOWN'),count(*) FROM observations WHERE json_extract(payload,'$.engine_version')='v3.1' GROUP BY 1"))
        versions=dict(db.execute("SELECT coalesce(json_extract(payload,'$.engine_version'),'legacy'),count(*) FROM observations GROUP BY 1"))
        sources=dict(db.execute("SELECT coalesce(json_extract(payload,'$.source'),'legacy'),count(*) FROM observations GROUP BY 1"))
        titles=dict(db.execute("SELECT json_extract(payload,'$.event_id'),max(json_extract(payload,'$.title')) FROM observations GROUP BY 1"))
        grouped=db.execute("SELECT json_extract(payload,'$.event_id'),count(*),min(ts),max(ts),max(json_extract(payload,'$.gross_roi')) FROM observations GROUP BY 1 ORDER BY max(ts) DESC LIMIT 100").fetchall()
    groups=[dict(event_id=r[0],title=titles.get(r[0]),count=r[1],first_seen=r[2],last_seen=r[3],best_gross=r[4]) for r in grouped]
    return dict(engine_version='v3.1',current_rejection_counts=current_reasons,version_counts=versions,rejection_counts=reasons,source_counts=sources,duplicates_suppressed=_suppressed,groups=groups,**capital,positions=positions,observations=count,recent=recent,execution_enabled=False)

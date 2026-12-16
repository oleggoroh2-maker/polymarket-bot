import sqlite3
import json
import time
import math

DB='/arb-data/paper.sqlite3'
def connect():
    db=sqlite3.connect(DB,timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, ts REAL, payload TEXT)')
    return db

def verify(session,eid,title,tokens,prices,roi):
    record=dict(event_id=eid,title=title,tokens=tokens,prices=prices,gross_roi=roi,observed_at=time.time(),status='REJECTED')
    try:
        time.sleep(.5)
        start=time.monotonic()
        response=session.post('https://clob.polymarket.com/books',json=[{'token_id':t} for t in tokens],timeout=8)
        response.raise_for_status()
        books={str(b['asset_id']):b for b in response.json()}
        if time.monotonic()-start>2: raise ValueError('SLOW_SNAPSHOT')
        costs=[]
        for t in tokens:
            remaining=20.
            cost=0.
            for p,s in sorted((float(a['price']),float(a['size'])) for a in books[t]['asks']):
                if not (0<p<1 and s>0 and math.isfinite(s)): continue
                take=min(s,remaining)
                cost+=p*take
                remaining-=take
                if remaining<=1e-9: break
            if remaining>1e-9: raise ValueError('INSUFFICIENT_DEPTH')
            costs.append(cost)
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
        if any(r!=0 for r in rates): raise ValueError('FEE_FORMULA_UNVERIFIED')
        record['reason']='PAYOUT_COMPLETENESS_UNVERIFIED'
    except ValueError as exc:
        record['reason']=str(exc)[:120]
    except Exception as exc:
        record['reason']=type(exc).__name__
    with connect() as db:
        db.execute('INSERT INTO observations(ts,payload) VALUES (?,?)',(record['observed_at'],json.dumps(record)))
    return record

def summary():
    with connect() as db:
        count=db.execute('SELECT count(*) FROM observations').fetchone()[0]
        recent=[json.loads(r[0]) for r in db.execute('SELECT payload FROM observations ORDER BY id DESC LIMIT 20')]
    return dict(starting_balance=1000,cash=1000,realized_pnl=0,open_positions=0,trades=0,observations=count,recent=recent,execution_enabled=False)

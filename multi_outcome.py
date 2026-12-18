"""Read-only discovery of negative-risk event candidates; not verified arbitrage."""
import json
import requests
import time
from paper_tracker import verify, summary
from ws_observer import MultiObserver

observer=None

def inspect_events(session):
    all_events={}
    for offset in range(0,1000,100):
        response=session.get("https://gamma-api.polymarket.com/events",params={"active":"true","closed":"false","limit":100,"offset":offset},timeout=10)
        response.raise_for_status()
        page=response.json()
        if not isinstance(page,list): raise ValueError("unexpected events response")
        for event in page:
            all_events[str(event["id"])]=event
        if len(page)<100: break
    groups=[]
    for event in all_events.values():
        if event.get("negRisk") is not True or event.get("negRiskAugmented"): continue
        markets=event.get("markets",[])
        if not 3<=len(markets)<=30: continue
        tokens=[]
        try:
            for m in markets:
                if m.get("closed") or not m.get("acceptingOrders") or m.get("negRisk") is not True: break
                ids=m["clobTokenIds"]
                outcomes=m["outcomes"]
                if isinstance(ids,str): ids=json.loads(ids)
                if isinstance(outcomes,str): outcomes=json.loads(outcomes)
                if len(ids)!=2 or set(outcomes)!={"Yes","No"}: break
                tokens.append(str(ids[outcomes.index("Yes")]))
            else:
                if len(set(tokens))==len(markets): groups.append((str(event["id"]),tokens))
        except (KeyError,ValueError,TypeError): continue
    global observer
    if observer is None: observer=MultiObserver()
    with observer.lock:
        observer.titles={eid:all_events[eid].get('title',eid) for eid,_ in groups}
    observer.subscribe(groups)
    zero_fee_groups={eid for eid,_ in groups if all(m.get('feesEnabled') is False for m in all_events[eid]['markets'])}
    strategy_stats={name:dict(checked=0,positive=0,best_roi=None) for name in ('taker_gross','zero_fee','maker_bid_indicative')}
    def observe(name,roi):
        s=strategy_stats[name]
        s['checked']+=1
        s['positive']+=int(roi>=2)
        s['best_roi']=roi if s['best_roi'] is None else max(s['best_roi'],roi)
    best=None
    checked=positive=stale=missing=depth_checked=depth_positive=0
    best_depth=None
    snapshot_checked=0
    snapshot_best=None
    snapshot_positive=0
    batch_errors=0
    start=int(time.time()//60)*20%max(1,len(groups))
    rotated=groups[start:]+groups[:start]
    priority=[g for g in rotated if g[0] in zero_fee_groups][:5]
    selected=(priority+[g for g in rotated if g not in priority])[:20]
    for eid,tokens in selected:
        try:
            requested=time.monotonic()
            response=session.post("https://clob.polymarket.com/books",json=[{"token_id":t} for t in tokens],timeout=8)
            response.raise_for_status()
            books={str(b["asset_id"]):b for b in response.json()}
            observer.seed_multi(books,requested)
        except (requests.RequestException,ValueError,KeyError,TypeError):
            batch_errors+=1
            continue
        try:
            now=time.time()*1000
            stamps=[float(books[t]["timestamp"]) for t in tokens]
            strict=all(0<=now-s<=5000 for s in stamps) and max(stamps)-min(stamps)<=2000
            prices=[min(float(a["price"]) for a in books[t]["asks"] if float(a["size"])>0 and 0<float(a["price"])<1) for t in tokens]
            roi=100*(1/sum(prices)-1)
        except (KeyError,ValueError,TypeError):
            missing+=1
            continue
        if time.monotonic()-requested<=2 and all(0<s<=now for s in stamps):
            snapshot_checked+=1
            snapshot_positive+=int(roi>0)
            if roi>0:
                verify(session,eid,all_events[eid].get('title',eid),tokens,prices,roi)
            snapshot_best=roi if snapshot_best is None else max(snapshot_best,roi)
        if not strict:
            stale+=1
            continue
        checked+=1
        positive+=int(roi>0)
        best=roi if best is None else max(best,roi)
        # Equal quantity of 20 shares per outcome; diagnostic gross only.
        costs=[]
        for t in tokens:
            remaining=20.0
            cost=0.0
            try:
                levels=sorted((float(a["price"]),float(a["size"])) for a in books[t]["asks"] if 0<float(a["price"])<1 and float(a["size"])>0)
                for price,size in levels:
                    take=min(remaining,size)
                    cost+=take*price
                    remaining-=take
                    if remaining<=1e-9: break
            except (KeyError,ValueError,TypeError): break
            if remaining>1e-9: break
            costs.append(cost)
        if len(costs)==len(tokens) and sum(costs)>0:
            depth_roi=100*(20/sum(costs)-1)
            observe('taker_gross',depth_roi)
            if eid in zero_fee_groups: observe('zero_fee',depth_roi)
            # Bid-side basket is an indicative maker quote, never an assumed fill.
            try:
                bids=[max(float(a['price']) for a in books[t]['bids'] if 0<float(a['price'])<1 and float(a['size'])>0) for t in tokens]
                observe('maker_bid_indicative',100*(1/sum(bids)-1))
            except (KeyError,ValueError,TypeError,ZeroDivisionError): pass
            depth_checked+=1
            depth_positive+=int(depth_roi>0)
            best_depth=depth_roi if best_depth is None else max(best_depth,depth_roi)
    return dict(strategy_stats=strategy_stats,zero_fee_candidates=len(zero_fee_groups),maker_execution_enabled=False,websocket=observer.status(),paper=summary(),snapshot_checked=snapshot_checked,snapshot_positive_unverified=snapshot_positive,snapshot_best_gross_unverified=snapshot_best,events_seen=len(all_events),attempted=len(selected),stale=stale,missing=missing,batch_errors=batch_errors,depth_checked=depth_checked,depth_positive_unverified=depth_positive,best_depth_gross_unverified=best_depth,candidate_events=len(groups),checked=checked,positive_unverified=positive,best_gross_unverified=best,observed_at=time.time())

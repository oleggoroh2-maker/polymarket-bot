"""Read-only discovery of negative-risk event candidates; not verified arbitrage."""
import json
import requests
import time

def inspect_events(session):
    events=session.get("https://gamma-api.polymarket.com/events",params={"active":"true","closed":"false","limit":100},timeout=10)
    events.raise_for_status()
    groups=[]
    for event in events.json():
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
    best=None
    checked=positive=0
    for eid,tokens in groups[:20]:
        response=session.post("https://clob.polymarket.com/books",json=[{"token_id":t} for t in tokens],timeout=8)
        response.raise_for_status()
        books={str(b["asset_id"]):b for b in response.json()}
        try:
            now=time.time()*1000
            stamps=[float(books[t]["timestamp"]) for t in tokens]
            if any(not 0<=now-s<=5000 for s in stamps) or max(stamps)-min(stamps)>2000: continue
            prices=[min(float(a["price"]) for a in books[t]["asks"] if float(a["size"])>0 and 0<float(a["price"])<1) for t in tokens]
            roi=100*(1/sum(prices)-1)
        except (KeyError,ValueError,TypeError): continue
        checked+=1
        positive+=int(roi>0)
        best=roi if best is None else max(best,roi)
    return dict(candidate_events=len(groups),checked=checked,positive_unverified=positive,best_gross_unverified=best,observed_at=time.time())

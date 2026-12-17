"""Public market feed observer. No credentials, orders or trading signals."""
import json
import time
import threading
import websocket

class Observer:
    def __init__(self):
        self.lock=threading.Lock()
        self.ids=()
        self.pairs={}
        self.quotes={}
        self.active={}
        self.state_extra=dict(quote_tokens=0,paired_markets=0,gross_positive_events=0,best_live_gross=None,longest_observed_seconds=0)
        self.state=dict(connected=False,messages=0,books=0,changes=0,reconnects=0,last_message=None,subscribed=0)
        threading.Thread(target=self.run,daemon=True).start()

    def subscribe(self,markets):
        with self.lock:
            self.pairs={str(t):(str(mid),str(ids[1-i])) for mid,ids in markets for i,t in enumerate(ids)}
            self.ids=tuple(sorted({str(t) for _,ids in markets for t in ids}))

    def status(self):
        with self.lock:
            now=time.monotonic()
            fresh={t for t,(_,ts) in self.quotes.items() if now-ts<=5}
            return dict(self.state,**dict(self.state_extra,paired_markets=sum(1 for t,(mid,o) in self.pairs.items() if t<o and t in self.quotes and o in self.quotes),fresh_tokens=len(fresh),fresh_pairs=sum(1 for t,(mid,o) in self.pairs.items() if t<o and t in fresh and o in fresh)))

    def seed(self,books,requested_at):
        # REST snapshots are diagnostic only; never overwrite newer WS observations.
        with self.lock:
            if not self.state['connected'] or requested_at<self.connected_at: return
            for token,book in books.items():
                if token not in self.pairs or token in self.quotes: continue
                try:
                    age=time.time()-float(book['timestamp'])/1000
                    if not 0<=age<=5: continue
                    asks=[float(x['price']) for x in book['asks'] if float(x['size'])>0 and 0<float(x['price'])<1]
                    if asks: self.quotes[token]=(min(asks),time.monotonic()-age)
                except (KeyError,ValueError,TypeError): continue
            self.state_extra['quote_tokens']=len(self.quotes)

    def update_quotes(self,event):
        kind=event.get('event_type')
        if kind=='book':
            try:
                asks=[float(x['price']) for x in event['asks'] if float(x['size'])>0]
                changes=[{'asset_id':event['asset_id'],'best_ask':min(asks) if asks else 0}]
            except (KeyError,ValueError,TypeError): return
        elif kind=='price_change':
            changes=event.get('price_changes',[])
        else: return
        now=time.monotonic()
        affected=set()
        for change in changes:
            try:
                token=str(change['asset_id'])
                price=float(change['best_ask'])
                if token not in self.pairs: continue
                if 0<price<1: self.quotes[token]=(price,now)
                else: self.quotes.pop(token,None)
                affected.add(token)
            except (KeyError,ValueError,TypeError): continue
        for token in affected:
            mid,other=self.pairs[token]
            a,b=self.quotes.get(token),self.quotes.get(other)
            if not a or not b or now-min(a[1],b[1])>5:
                self.active.pop(mid,None)
                continue
            roi=100*(1/(a[0]+b[0])-1)
            old=self.state_extra['best_live_gross']
            self.state_extra['best_live_gross']=roi if old is None else max(old,roi)
            if roi>0:
                if mid not in self.active:
                    self.active[mid]=now
                    self.state_extra['gross_positive_events']+=1
                self.state_extra['longest_observed_seconds']=max(self.state_extra['longest_observed_seconds'],round(now-self.active[mid],3))
            else: self.active.pop(mid,None)
        self.state_extra['quote_tokens']=len(self.quotes)


    def run(self):
        while True:
            with self.lock:
                ids=self.ids
            if not ids:
                time.sleep(1)
                continue
            ws=None
            reason='remote_close'
            try:
                ws=websocket.create_connection("wss://ws-subscriptions-clob.polymarket.com/ws/market",timeout=2)
                ws.send(json.dumps({"assets_ids":list(ids),"type":"market"}))
                with self.lock:
                    self.connected_at=time.monotonic()
                    self.state.update(connected=True,subscribed=len(ids))
                ping=time.monotonic()
                while True:
                    with self.lock:
                        if ids!=self.ids:
                            reason='subscription_change'
                            break
                    if time.monotonic()-ping>=10:
                        ws.send("PING")
                        ping=time.monotonic()
                    try:
                        raw=ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw: break
                    if raw=="PONG": continue
                    try: data=json.loads(raw)
                    except ValueError: continue
                    events=data if isinstance(data,list) else [data]
                    with self.lock:
                        for event in events:
                            if not isinstance(event,dict): continue
                            self.state["messages"]+=1
                            self.state["last_message"]=time.time()
                            kind=event.get("event_type")
                            self.state["books"]+=int(kind=="book")
                            self.state["changes"]+=int(kind=="price_change")
                            self.update_quotes(event)
            except Exception as exc:
                with self.lock:
                    reason=type(exc).__name__
                    self.state['last_disconnect_error']=reason
            finally:
                with self.lock:
                    self.quotes.clear()
                    self.active.clear()
                    self.state_extra.update(quote_tokens=0,paired_markets=0)
                    self.state.update(connected=False,subscribed=0)
                    self.state["reconnects"]+=1
                    reasons=self.state.setdefault('disconnect_reasons',{})
                    reasons[reason]=reasons.get(reason,0)+1
                if ws:
                    try: ws.close()
                    except Exception: pass
            time.sleep(3 if reason=='subscription_change' else min(30,3+reasons.get(reason,0)))

class MultiObserver(Observer):
    def __init__(self):
        self.groups={}
        self.titles={}
        self.pending=__import__('queue').Queue(maxsize=100)
        self.last_verify={}
        super().__init__()
        threading.Thread(target=self.verify_loop,daemon=True).start()

    def verify_loop(self):
        import requests
        from paper_tracker import verify
        session=requests.Session()
        while True:
            mid,title,ids,prices,roi,detected=self.pending.get()
            try:
                if time.monotonic()-detected<=2:
                    verify(session,mid,title,ids,prices,roi,source='websocket')
            except Exception as exc:
                with self.lock: self.state['verification_error']=type(exc).__name__
            finally: self.pending.task_done()

    def subscribe(self,groups):
        with self.lock:
            new={str(mid):tuple(map(str,ids)) for mid,ids in groups}
            if new!=self.groups:
                self.active.clear()
            self.groups=new
            self.pairs={t:True for ids in new.values() for t in ids}
            self.ids=tuple(sorted(self.pairs))

    def evaluate_groups(self,now):
        fresh=positive=0
        for mid,ids in self.groups.items():
            quotes=[self.quotes.get(t) for t in ids]
            if not all(q and now-q[1]<=5 for q in quotes):
                self.active.pop(mid,None)
                continue
            fresh+=1
            roi=100*(1/sum(q[0] for q in quotes)-1)
            old=self.state_extra['best_live_gross']
            self.state_extra['best_live_gross']=roi if old is None else max(old,roi)
            if roi>0:
                positive+=1
                if mid not in self.active:
                    self.active[mid]=now
                    self.state_extra['gross_positive_events']+=1
                    if now-self.last_verify.get(mid,-1e9)>=10:
                        try:
                            self.pending.put_nowait((mid,self.titles.get(mid,mid),list(ids),[q[0] for q in quotes],roi,now))
                            self.last_verify[mid]=now
                        except __import__('queue').Full:
                            self.state['verification_queue_full']=self.state.get('verification_queue_full',0)+1
                self.state_extra['longest_observed_seconds']=max(self.state_extra['longest_observed_seconds'],round(now-self.active[mid],3))
            else:
                self.active.pop(mid,None)
        return fresh,positive

    def status(self):
        with self.lock:
            fresh,positive=self.evaluate_groups(time.monotonic())
            return dict(self.state,**self.state_extra,fresh_groups=fresh,positive_groups=positive,groups=len(self.groups))

    def update_quotes(self,event):
        kind=event.get('event_type')
        if kind not in ('book','price_change'): return
        now=time.monotonic()
        # Reject old or missing exchange timestamps; invalidate affected quotes.
        try:
            age=time.time()-float(event['timestamp'])/1000
            valid=0<=age<=5
        except (KeyError,ValueError,TypeError):
            valid=False
            age=0
        if kind=='book':
            try:
                asks=[float(a['price']) for a in event['asks'] if float(a['size'])>0]
                changes=[dict(asset_id=event['asset_id'],best_ask=min(asks) if asks else 0)]
            except (KeyError,ValueError,TypeError): return
        else:
            changes=event.get('price_changes',[])
        for change in changes:
            try:
                t=str(change['asset_id'])
                if t not in self.pairs: continue
                p=float(change['best_ask'])
                if valid and 0<p<1:
                    previous=self.quotes.get(t)
                    if previous and previous[1]>now-age: continue
                    self.quotes[t]=(p,now-age)
                else:
                    self.quotes.pop(t,None)
            except (KeyError,ValueError,TypeError): continue
        self.state_extra['quote_tokens']=len(self.quotes)
        self.evaluate_groups(now)

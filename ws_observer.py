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
                    if hasattr(self,'maker'): self.maker.reset()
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

class ShardedObserver:
    """Keep binary pairs together across four independent public feeds."""
    def __init__(self):
        self.shards=[Observer() for _ in range(4)]
    def subscribe(self,markets):
        import zlib
        buckets=[[] for _ in self.shards]
        for mid,ids in markets:
            buckets[zlib.crc32(str(mid).encode())%len(buckets)].append((mid,ids))
        for observer,bucket in zip(self.shards,buckets):
            observer.subscribe(bucket)
    def seed(self,books,requested_at):
        for observer in self.shards: observer.seed(books,requested_at)
    def status(self):
        rows=[s.status() for s in self.shards]
        result={k:sum(r.get(k,0) for r in rows) for k in ('messages','books','changes','reconnects','subscribed','quote_tokens','paired_markets','fresh_tokens','fresh_pairs','gross_positive_events')}
        for k in ('best_live_gross','longest_observed_seconds','last_message'):
            result[k]=max((r[k] for r in rows if r.get(k) is not None),default=None)
        reasons={}
        for r in rows:
            for k,v in r.get('disconnect_reasons',{}).items(): reasons[k]=reasons.get(k,0)+v
        result.update(connected=all(r['connected'] for r in rows),connected_shards=sum(r['connected'] for r in rows),shard_count=len(rows),disconnect_reasons=reasons)
        return result


class MakerPaper:
    """Conservative queue experiment. Never submits orders."""
    def __init__(self,db_path='/arb-data/maker.sqlite3',ttl=30):
        self.ttl=ttl
        self.books={}
        self.levels={}
        self.book_stamps={}
        self.orders={}
        self.stats=dict(started=0,completed=0,expired=0,partial=0,invalidated=0)
        self.exposure=0.
        self.partial_lots=[]
        self.exit_estimates=[]
        self.committed=0.
        self.hypothetical_edge=0.
        self.diagnostics={}
        self.db_path=db_path
        self.restore()
    def count(self,key):
        self.diagnostics[key]=self.diagnostics.get(key,0)+1
    def persist(self):
        import sqlite3
        with sqlite3.connect(self.db_path,timeout=5) as db:
            db.execute('CREATE TABLE IF NOT EXISTS maker_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('INSERT OR REPLACE INTO maker_state VALUES (1,?)',(json.dumps(dict(stats=self.stats,orders=self.orders,exposure=self.exposure,partial_lots=self.partial_lots,committed=self.committed,hypothetical_edge=self.hypothetical_edge)),))
    def restore(self):
        import sqlite3
        with sqlite3.connect(self.db_path,timeout=5) as db:
            db.execute('CREATE TABLE IF NOT EXISTS maker_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
            row=db.execute('SELECT payload FROM maker_state WHERE id=1').fetchone()
        if row:
            s=json.loads(row[0])
            self.stats.update(s['stats'])
            self.orders=s['orders']
            self.partial_lots=s.get('partial_lots',[])
            self.exposure=s['exposure']; self.committed=s['committed']; self.hypothetical_edge=s['hypothetical_edge']
            self.reset()
    def retain_partial(self,order):
        for token,l in order['legs'].items():
            if l['filled']>0:
                self.partial_lots.append(dict(token=token,shares=l['filled'],cost=l['filled']*l['price']))
                self.exposure+=l['filled']*l['price']
    def reset(self):
        self.stats['invalidated']+=len(self.orders)
        for order in self.orders.values():
            self.retain_partial(order)
        self.orders.clear()
        self.books.clear()
        self.levels.clear()
        self.book_stamps.clear()
        self.persist()
    def tick(self,event,groups,now):
        for mid,o in list(self.orders.items()):
            if now-o['start']>=self.ttl:
                cost=sum(l['filled']*l['price'] for l in o['legs'].values())
                self.retain_partial(o)
                self.stats['expired']+=1
                self.stats['partial']+=int(cost>0)
                del self.orders[mid]
                self.persist()
        kind=event.get('event_type')
        try:
            age=time.time()-float(event['timestamp'])/1000
            if not 0<=age<=5: return
            t=str(event.get('asset_id',''))
            if kind=='book':
                bids=[(float(x['price']),float(x['size'])) for x in event['bids'] if 0<float(x['price'])<1 and 0<float(x['size'])<1e12]
                if now-age<self.book_stamps.get(t,0): return
                if not bids:
                    self.books.pop(t,None)
                    self.levels.pop(t,None)
                    self.book_stamps.pop(t,None)
                    return
                p=max(x[0] for x in bids)
                self.books[t]=(p,sum(s for b,s in bids if b==p),now-age)
                self.levels[t]=dict(bids)
                self.book_stamps[t]=now-age
            elif kind=='price_change':
                affected=set()
                for change in event.get('price_changes',[]):
                    token=str(change.get('asset_id'))
                    if token not in self.levels: continue
                    if now-age<self.book_stamps.get(token,0): continue
                    try:
                        p=float(change['price']); size=float(change['size'])
                        if not 0<p<1 or not 0<=size<1e12: raise ValueError()
                        if change['side']=='BUY':
                            if size: self.levels[token][p]=size
                            else: self.levels[token].pop(p,None)
                        elif change['side']!='SELL': raise ValueError()
                        levels=self.levels[token]
                        best=max(levels,default=0)
                        if best!=float(change['best_bid']): raise ValueError()
                        self.book_stamps[token]=now-age
                        if best: self.books[token]=(best,levels[best],now-age)
                        else: self.books.pop(token,None)
                        affected.add(token)
                    except (KeyError,ValueError,TypeError):
                        self.books.pop(token,None)
                        self.levels.pop(token,None)
                        self.book_stamps[token]=now
                        self.count('BOOK_DESYNC')
                if not affected: return
                t=next(iter(affected))
            elif kind=='last_trade_price' and event.get('side')=='SELL':
                p=float(event['price']); size=float(event['size'])
                if not 0<size<1e12: return
                # Allocate each observed trade at most once across baskets.
                for mid,o in list(self.orders.items()):
                    l=o['legs'].get(t)
                    if not l or p!=l['price'] or now-age<=o['start']: continue
                    ahead=min(size,l['ahead']); l['ahead']-=ahead; size-=ahead
                    fill=min(size,20-l['filled']); l['filled']+=fill; size-=fill
                    if all(x['filled']>=20 for x in o['legs'].values()):
                        self.stats['completed']+=1
                        self.committed+=o['cost']
                        self.hypothetical_edge+=20-o['cost']
                        del self.orders[mid]
                    self.persist()
                    if size<=0: break
                return
            else: return
        except (KeyError,ValueError,TypeError): return
        if len(self.orders)>=10: return
        for mid,ids in groups.items():
            if (not set(ids).intersection(affected) if kind=='price_change' else t not in ids) or mid in self.orders: continue
            if any(set(ids).intersection(o['legs']) for o in self.orders.values()): continue
            quotes=[self.books.get(x) for x in ids]
            if not all(q and 0<=now-q[2]<=5 for q in quotes):
                self.count('MISSING_OR_STALE_BOOK'); continue
            cost=20*sum(q[0] for q in quotes)
            reserved=sum(o['cost'] for o in self.orders.values())
            if not 0<cost<=50 or 100*(20/cost-1)<2:
                self.count('ROI_OR_STAKE'); continue
            if reserved+cost+self.exposure+self.committed>1000:
                self.count('CAPITAL_LIMIT'); continue
            self.orders[mid]=dict(start=now,cost=cost,legs={x:dict(price=q[0],ahead=q[1],filled=0.) for x,q in zip(ids,quotes)})
            self.stats['started']+=1
            self.persist()
            if len(self.orders)>=10: break
    def exit_mark(self):
        # Mark only, no simulated liquidation; aggregate lots to avoid reusing depth.
        now=time.monotonic()
        totals={}
        for lot in self.partial_lots:
            t=lot['token']
            q,c=totals.get(t,(0.,0.))
            totals[t]=(q+lot['shares'],c+lot['cost'])
        proceeds=covered=0.
        for t,(q,c) in totals.items():
            if now-self.book_stamps.get(t,-1e9)>5: continue
            remaining=q
            value=0.
            for p,s in sorted(self.levels.get(t,{}).items(),reverse=True):
                take=min(s,remaining)
                value+=take*p
                remaining-=take
                if remaining<=1e-9: break
            if remaining>1e-9: continue
            proceeds+=value
            covered+=c
        return dict(exit_gross_value=proceeds,exit_covered_cost=covered,exit_unpriced_cost=max(0.,self.exposure-covered),exit_gross_pnl=proceeds-covered,exit_fees_verified=False)
    def status(self):
        return dict(self.stats,**self.exit_mark(),active=len(self.orders),reserved=sum(o['cost'] for o in self.orders.values()),unresolved_partial_cost=self.exposure,completed_cost=self.committed,hypothetical_edge=self.hypothetical_edge,execution_enabled=False,persistent=True,diagnostics=dict(self.diagnostics))

class MakerExperiments:
    """Independent counterfactual portfolios; never aggregate simulated fills."""
    def __init__(self):
        self.variants={'A':MakerPaper()}
        for name,ttl in [('B',120),('C',300),('D',900)]:
            self.variants[name]=MakerPaper('/arb-data/maker_'+name.lower()+'.sqlite3',ttl)
    def reset(self):
        for m in self.variants.values(): m.reset()
    def tick(self,event,groups,now):
        for m in self.variants.values(): m.tick(event,groups,now)
    def status(self):
        return dict(self.variants['A'].status(),variants={k:dict(m.status(),ttl_seconds=m.ttl) for k,m in self.variants.items()})
    def __getattr__(self,name):
        return getattr(self.variants['A'],name)

class MultiObserver(Observer):
    def __init__(self):
        self.maker=MakerExperiments()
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
                self.maker.reset()
            self.groups=new
            self.pairs={t:True for ids in new.values() for t in ids}
            self.ids=tuple(sorted(self.pairs))

    def seed_multi(self,books,requested_at):
        # Strict REST recovery only. Never replace a WS update received during the request.
        with self.lock:
            now=time.monotonic()
            if not self.state['connected'] or requested_at<self.connected_at or now-requested_at>2: return
            for t,b in books.items():
                if t not in self.pairs: continue
                try:
                    age=time.time()-float(b['timestamp'])/1000
                    if not 0<=age<=5: continue
                    stamp=now-age
                    asks=[float(x['price']) for x in b['asks'] if float(x['size'])>0 and 0<float(x['price'])<1]
                    bids={float(x['price']):float(x['size']) for x in b['bids'] if 0<float(x['price'])<1 and 0<float(x['size'])<1e12}
                    prev=self.quotes.get(t)
                    if not prev or prev[1]<min(requested_at,stamp):
                        if asks: self.quotes[t]=(min(asks),stamp)
                        else: self.quotes.pop(t,None)
                    for maker in self.maker.variants.values():
                        old=maker.book_stamps.get(t,-1e9)
                        if old<min(requested_at,stamp):
                            maker.levels[t]=dict(bids)
                            maker.book_stamps[t]=stamp
                            if bids:
                                p=max(bids)
                                maker.books[t]=(p,bids[p],stamp)
                            else: maker.books.pop(t,None)
                            maker.count('REST_BOOK_RECOVERED')
                except (KeyError,ValueError,TypeError): continue
            self.state_extra['quote_tokens']=len(self.quotes)
            self.evaluate_groups(now)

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
            return dict(self.state,**self.state_extra,fresh_groups=fresh,positive_groups=positive,groups=len(self.groups),maker_paper=self.maker.status())

    def update_quotes(self,event):
        kind=event.get('event_type')
        self.maker.tick(event,self.groups,time.monotonic())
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

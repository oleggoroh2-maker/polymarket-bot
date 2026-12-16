"""Public market feed observer. No credentials, orders or trading signals."""
import json
import time
import threading
import websocket

class Observer:
    def __init__(self):
        self.lock=threading.Lock()
        self.ids=()
        self.state=dict(connected=False,messages=0,books=0,changes=0,reconnects=0,last_message=None,subscribed=0)
        threading.Thread(target=self.run,daemon=True).start()

    def subscribe(self,markets):
        with self.lock:
            self.ids=tuple(sorted({str(t) for _,ids in markets for t in ids}))

    def status(self):
        with self.lock:
            return dict(self.state)

    def run(self):
        while True:
            with self.lock:
                ids=self.ids
            if not ids:
                time.sleep(1)
                continue
            ws=None
            try:
                ws=websocket.create_connection("wss://ws-subscriptions-clob.polymarket.com/ws/market",timeout=2)
                ws.send(json.dumps({"assets_ids":list(ids),"type":"market"}))
                with self.lock:
                    self.state.update(connected=True,subscribed=len(ids))
                ping=time.monotonic()
                while True:
                    with self.lock:
                        if ids!=self.ids: break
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
            except Exception:
                pass
            finally:
                with self.lock:
                    self.state.update(connected=False,subscribed=0)
                    self.state["reconnects"]+=1
                if ws:
                    try: ws.close()
                    except Exception: pass
            time.sleep(3)

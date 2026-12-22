"""Private single-user SQLite journal. No orders, account info or API credentials."""
import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from threading import Thread,Event
from historical_data import parse_page,identity,ms
from market_data import utc_ms,json_value
from futures_data import BinanceFutures

MIN=60000
SPAN=360*MIN


def now():
    return time.time_ns()//1000000


def encode(data):
    return json.dumps(data,default=json_value,allow_nan=False,ensure_ascii=False)


def outcome(rows,asset,start,clock):
    if clock<start+SPAN:
        raise ValueError('Not due')
    candles=parse_page(rows,identity(asset,'1m'),start,start+SPAN,utc_ms(clock))
    if len(candles)!=360 or any(ms(c.open_time)!=start+i*MIN for i,c in enumerate(candles)):
        raise ValueError('Incomplete candles')
    entry=candles[0].open
    close=candles[-1].close
    move=entry*Decimal('0.0109')
    up=next((i for i,c in enumerate(candles,1) if c.high>=entry+move),None)
    down=next((i for i,c in enumerate(candles,1) if c.low<=entry-move),None)
    first=('neither' if not up and not down else 'ambiguous' if up==down else
           'long' if not down or up and up<down else 'short')
    return dict(entry=entry,close=close,change_pct=float((close/entry-1)*100),
                direction='long' if close>entry else 'short' if close<entry else 'flat',
                long_minute=up,short_minute=down,first=first,
                max_pct=float((max(c.high for c in candles)/entry-1)*100),
                min_pct=float((min(c.low for c in candles)/entry-1)*100))


class Journal:
    def __init__(self,path):
        self.path=path
        with closing(self.db()) as db,db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(
              id INTEGER PRIMARY KEY,asset TEXT NOT NULL,clicked INTEGER NOT NULL,
              ready INTEGER,start INTEGER,payload TEXT,state TEXT NOT NULL,
              retry INTEGER DEFAULT 0,error TEXT,actual TEXT);
            CREATE INDEX IF NOT EXISTS pending ON runs(state,retry,start);
            """)
            db.execute("UPDATE runs SET state='interrupted' WHERE state='running' AND clicked<?",(now()-3600000,))

    def db(self):
        return sqlite3.connect(self.path,timeout=2)

    def begin(self,asset):
        with closing(self.db()) as db,db:
            return db.execute("INSERT INTO runs(asset,clicked,state) VALUES(?,?,'running')",(asset,now())).lastrowid

    def finish(self,id,r=None,clock=None):
        t=now() if clock is None else clock
        start=(t//MIN+1)*MIN
        state='failed'
        data=None
        if r:
            a=r['research']
            tgt=a.get('target') or {}
            state='unscored'
            lean=None
            if (a.get('status')=='computed' and tgt.get('horizon_bars')==6 and
                tgt.get('target_price_pct')==1.09 and tgt.get('stop_price_pct') is None):
                l,s=(a['sides'][k]['hits'] for k in ('long','short'))
                lean='long' if l>s else 'short' if l<s else 'tie'
                state='pending'
            data={k:r.get(k) for k in ('ticker_time','price','regimes','metrics','data_quality',
                    'path_risk','market_tiles','requested_sections','available_sections','research')}
            ctx=r.get('market_context') or {}
            data.update(version='4.16',lean=lean,market='binance_usdt_perpetual',context={
                k:ctx.get(k) for k in ('targets','zones','obstacles','divergence','oi_change_6h_pct')})
        with closing(self.db()) as db,db:
            db.execute("UPDATE runs SET ready=?,start=?,payload=?,state=? WHERE id=? AND state='running'",
                       (t,start,encode(data),state,id))

    def settle(self,get=None,clock=None):
        t=now() if clock is None else clock
        get=get or BinanceFutures(timeout=6)._get
        with closing(self.db()) as db:
            due=db.execute("""SELECT DISTINCT asset,start FROM runs WHERE state='pending'
                AND start<=? AND retry<=? ORDER BY start LIMIT 10""",(t-SPAN,t)).fetchall()
            for asset,start in due:
                try:
                    rows=get('/fapi/v1/klines',dict(symbol=asset+'USDT',interval='1m',
                             startTime=start,endTime=start+SPAN-1,limit=360))
                    actual=outcome(rows,asset,start,t)
                except Exception as exc:
                    with db:
                        db.execute("""UPDATE runs SET retry=?,error=? WHERE asset=? AND start=?
                                   AND state='pending'""",(t+900000,type(exc).__name__,asset,start))
                    continue
                with db:
                    db.execute("""UPDATE runs SET state='done',actual=?,error=NULL WHERE
                             asset=? AND start=? AND state='pending'""",(encode(actual),asset,start))

    def worker(self):
        stop=Event()
        def loop():
            while not stop.is_set():
                try:
                    self.settle()
                except Exception as exc:
                    print('Journal:',type(exc).__name__,flush=True)
                stop.wait(120)
        Thread(target=loop,daemon=True).start()
        return stop

    def report(self):
        with closing(self.db()) as db:
            states=dict(db.execute('SELECT state,count(*) FROM runs GROUP BY state'))
            retries=db.execute("SELECT count(*) FROM runs WHERE state='pending' AND error IS NOT NULL").fetchone()[0]
            rows=db.execute("SELECT asset,start,payload,actual FROM runs WHERE state='done' ORDER BY start,id").fetchall()
        groups={}
        seen=set()
        for asset,start,p,a in rows:
            if (asset,start) in seen:
                continue
            seen.add((asset,start))
            p,a=json.loads(p),json.loads(a)
            side=p['lean']
            for k in ['all']+(p['regimes'] or ['unknown']):
                g=groups.setdefault(asset,{}).setdefault(k,dict(n=0,direction_trials=0,correct=0,
                    ties=0,flat=0,first_trials=0,first_correct=0,ambiguous=0,both=0,neither=0,
                    long_hits=0,short_hits=0))
                g['n']+=1
                g['both']+=bool(a['long_minute'] and a['short_minute'])
                for name in ('long','short'):
                    g[name+'_hits']+=bool(a[name+'_minute'])
                g['ties']+=side=='tie'
                g['flat']+=a['direction']=='flat'
                if a['first'] in ('ambiguous','neither'):
                    g[a['first']]+=1
                if side!='tie' and a['direction']!='flat':
                    g['direction_trials']+=1
                    g['correct']+=side==a['direction']
                if side!='tie' and a['first'] in ('long','short'):
                    g['first_trials']+=1
                    g['first_correct']+=side==a['first']
                g['direction_pct']=round(100*g['correct']/g['direction_trials'],2) if g['direction_trials'] else None
        return dict(states=states,retries=retries,duplicate_minutes=len(rows)-len(seen),groups=groups,
                    warnings=['first_run_per_asset_minute','windows_overlap','no_execution_costs'])

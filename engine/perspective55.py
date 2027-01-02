"""Request-time BTC/ETH USDT perpetual research. All timestamps are UTC ms."""
import json, time, math, re, html, statistics, os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from futures_data import BinanceFutures
from market_context import zones, targets
from dashboard_chart import level_overlays
from journal_416 import MIN, SPAN, Journal, now
from macro_data import fetch

ROOT=Path(__file__).resolve().parent
DAY=1440*MIN
HOUR=60*MIN

def iso(t):
    return datetime.fromtimestamp(t/1000,timezone.utc).isoformat()

def check_asset(asset):
    if asset not in ('BTC','ETH'):raise ValueError('Unknown asset')
    return asset+'USDT'

def candles(get,asset,start,end):
    n=(end-start)//MIN
    if not 0<n<=1500 or start%MIN or end%MIN:raise ValueError('Bad window')
    data=get('/fapi/v1/klines',dict(symbol=check_asset(asset),interval='1m',startTime=start,endTime=end-1,limit=n))
    if len(data)!=n:raise ValueError('Incomplete minute history')
    out=[]
    for i,r in enumerate(data):
        if r[0]!=start+i*MIN or r[6]!=r[0]+MIN-1:raise ValueError('Minute mismatch')
        o,h,l,c,v,q,b=[float(r[j]) for j in (1,2,3,4,5,7,10)]
        if not (0<l<=min(o,c)<=max(o,c)<=h<1e10 and 0<=v<1e16 and 0<=b<=q<1e20):
            raise ValueError('Invalid candle')
        out.append([r[0],o,h,l,c,v,q,b])
    return out

def trades(get,asset,start,end):
    # Half-open interval. Split capped pages, never trust a truncated last price.
    if end<=start:return []
    page=get('/fapi/v1/aggTrades',dict(symbol=check_asset(asset),startTime=start,endTime=end-1,limit=1000))
    if not isinstance(page,list):raise ValueError('Trades unavailable')
    if len(page)>=1000:
        if end-start<250:raise ValueError('Trade page overflow')
        mid=(start+end)//2
        return trades(get,asset,start,mid)+trades(get,asset,mid,end)
    rows=sorted((int(r['T']),int(r['a']),float(r['p']),float(r['q'])) for r in page)
    if any(not(start<=t<end and 0<p<1e10 and 0<q<1e16) for t,_,p,q in rows):
        raise ValueError('Trade timestamp or price')
    return rows

def history(get,asset,end,root=ROOT):
    file=root/('perp53_'+asset+'.json')
    rows=[]
    try:
        saved=json.loads(file.read_text(encoding='utf8'))
        if saved['symbol']==check_asset(asset):
            rows=[r for r in saved['bars'] if end-21*DAY<=r[0]<end]
            if any(len(r)!=8 or r[0]!=rows[0][0]+i*MIN or not all(math.isfinite(v) for v in r)
                   or not 0<r[3]<=min(r[1],r[4])<=max(r[1],r[4])<=r[2]
                   or not 0<=r[7]<=r[6] or r[5]<0 for i,r in enumerate(rows)):rows=[]
    except Exception:rows=[]
    last=rows[-1][0]+MIN if rows else 0
    if not rows or end-last>1440*MIN or (end-last)%MIN:
        rows=candles(get,asset,end-DAY,end)
    elif last<end:
        rows.extend(candles(get,asset,last,end))
    deadline=time.monotonic()+32
    while len(rows)<21*1440 and time.monotonic()<deadline:
        right=rows[0][0]
        try:older=candles(get,asset,max(end-21*DAY,right-DAY),right)
        except Exception:break
        rows=older+rows
    try:
        tmp=file.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(symbol=check_asset(asset),bars=rows),separators=(',',':')),encoding='utf8')
        os.replace(tmp,file)
    except OSError:pass
    return rows

def features(rows,i,p):
    # i is exclusive. Only the last trade updates intra-minute returns.
    hour=rows[i-60:i]
    six=rows[i-360:i]
    depth=(rows[i-1][0]//MIN)%60+1
    def change(n):return 100*(p/rows[i-n][1]-1)
    def imbalance(n):
        w=rows[i-n:i]
        volume=sum(r[6] for r in w)
        return 100*(2*sum(r[7] for r in w)/volume-1) if volume else None
    return [change(5),change(15),change(60),change(240),change(depth),
            100*(max(r[2] for r in hour)-min(r[3] for r in hour))/p,
            100*(max(r[2] for r in six)/p-1),100*(min(r[3] for r in six)/p-1),
            imbalance(15),imbalance(60)]

def path(bars,ref):
    goal=targets(ref,10.9,10)
    u,d=float(goal['long']),float(goal['short'])
    up=next((i for i,r in enumerate(bars,1) if r[2]>=u),None)
    down=next((i for i,r in enumerate(bars,1) if r[3]<=d),None)
    last=bars[-1][4]
    # Strictly earlier bars only. Intrabar order cannot be inferred.
    def adverse(hit,index,sign):
        if not hit:return None
        return max([0.]+[100*sign*(r[index]/ref-1) for r in bars[:hit-1]])
    return dict(long_minute=up,short_minute=down,
        long_mae=adverse(up,3,-1),short_mae=adverse(down,2,1),
        first='neither' if not up and not down else 'ambiguous' if up==down else
        'long' if not down or up and up<down else 'short',
        direction='long' if last>ref else 'short' if last<ref else 'flat')

def spot_5m(asset,end,get=None):
    from market_data import BinanceSpot
    get=get or BinanceSpot(timeout=4)._get
    # The newest incomplete 5-minute candle is never used.
    stop=end//(5*MIN)*(5*MIN)
    out={}
    for _ in range(6):
        rows=get('/api/v3/klines',dict(symbol=check_asset(asset),interval='5m',endTime=stop-1,limit=1000))
        if not rows:break
        for r in rows:
            t=r[0]+5*MIN
            q,b=float(r[7]),float(r[10])
            if t>stop or t%(5*MIN) or r[6]!=t-1 or t in out or not 0<=b<=q<1e20:
                raise ValueError('Spot alignment')
            out[t]=(q,b)
        stop=min(out)-5*MIN
        if len(rows)<1000:break
    return out

def oi_1h(asset,end,get=None):
    get=get or BinanceFutures(timeout=4)._get
    data=get('/futures/data/openInterestHist',dict(symbol=check_asset(asset),period='1h',endTime=end-1,limit=500))
    out={}
    for row in data:
        t=int(row['timestamp'])
        q=float(row['sumOpenInterest'])
        if row['symbol']!=asset+'USDT' or t>=end or t%HOUR or t in out or not 0<q<1e20:
            raise ValueError('OI alignment')
        out[t]=q
    return out

def extras(at,spot,oi):
    t=at//(5*MIN)*(5*MIN)
    s=h=None
    if all(t-i*5*MIN in spot for i in range(3)):
        q,b=map(sum,zip(*(spot[t-i*5*MIN] for i in range(3))))
        if q:s=100*(2*b/q-1)
    t=(at-1)//HOUR*HOUR
    if t in oi and t-HOUR in oi:h=100*(oi[t]/oi[t-HOUR]-1)
    return [s,h]


def estimate(rows,p,spot=None,oi=None):
    # Same minute of the hour. All outcomes are fully mature before the query.
    n=len(rows)
    if n<360:return {}
    spot,oi=spot or {},oi or {}
    def vector(i,price):
        return features(rows,i,price)+extras(rows[i-1][0]+MIN,spot,oi)
    x=vector(n,p)
    pool=[(i,vector(i,rows[i-1][4])) for i in range(n-360,359,-60)]
    report=dict(samples=0,eligible=len(pool),move15=x[1],move60=x[2],flow15=x[8],spot15=x[10],oi1=x[11])
    if len(pool)<20:return report
    scales={}
    for j,v in enumerate(x):
        if v is None:continue
        values=[z[j] for _,z in pool if z[j] is not None]
        if len(values)<max(20,.9*len(pool)):continue
        med=statistics.median(values)
        mad=statistics.median(abs(a-med) for a in values)
        if mad>1e-9:scales[j]=mad
    if len(scales)<5:return report
    ranked=[]
    for i,z in pool:
        if any(z[j] is None for j in scales):continue
        distance=sum(abs(z[j]-x[j])/scales[j] for j in scales)/len(scales)
        ranked.append((distance,-i))
    selected=[]
    for distance,neg in sorted(ranked):
        i=-neg
        if all(abs(i-k)>=360 for k in selected):selected.append(i)
        if len(selected)==40:break
    report['available']=len(selected)
    if len(selected)<20:return report
    results=[path(rows[i:i+360],rows[i-1][4]) for i in selected]
    m=len(results)
    baseline=[path(rows[i:i+360],rows[i-1][4]) for i in range(n-360,359,-360)]
    report.update(baseline_n=len(baseline),samples=m,features=len(scales),spot_used=10 in scales,oi_used=11 in scales,starts=[rows[i][0] for i in selected],
        both=sum(bool(r['long_minute'] and r['short_minute']) for r in results),
        neither=sum(r['first']=='neither' for r in results),
        ambiguous=sum(r['first']=='ambiguous' for r in results))
    for side in ('long','short'):
        hits=[r[side+'_minute'] for r in results if r[side+'_minute']]
        pullback=[r[side+'_mae'] for r in results if r[side+'_mae'] is not None]
        report[side]=dict(hits=len(hits),pct=100*len(hits)/m,
            median_adverse=statistics.median(pullback) if pullback else None,
            baseline_pct=100*sum(bool(r[side+'_minute']) for r in baseline)/len(baseline),
            by2=sum(t<=120 for t in hits),first=sum(r['first']==side for r in results),
            direction=sum(r['direction']==side for r in results))
    a,b=report['long']['direction'],report['short']['direction']
    report['lean']='long' if a>b else 'short' if b>a else 'tie'
    return report

def chart(rows,partial,cut):
    out=dict(source='Binance USDT perpetual',market='usdt_perpetual',status='computed',
             as_of=iso(cut),last_closed_at=iso(cut//HOUR*HOUR),stale=False,timeframes={})
    for label,minutes in (('15m',15),('1h',60),('4h',240)):
        frame=minutes*MIN
        groups={}
        for r in rows[-(121*minutes):]+partial:
            groups.setdefault(r[0]//frame*frame,[]).append(r)
        bars=[]
        for t,w in groups.items():
            if w[0][0]!=t:continue
            bars.append(dict(time=iso(t),end=iso(t+frame),open=w[0][1],close=w[-1][4],
                high=max(r[2] for r in w),low=min(r[3] for r in w),volume=sum(r[5] for r in w),
                forming=t+frame>cut))
        out['timeframes'][label]=bars[-120:]
    return out

def load(asset,cut,get=None,root=ROOT,extra=True,retain=False):
    get=get or BinanceFutures(timeout=6)._get
    boundary=cut//MIN*MIN
    try:part=trades(get,asset,boundary,cut+1)
    except Exception:part=[]
    spot=oi=None
    try:
        if extra:
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(spot_5m,asset,boundary)
                b=pool.submit(oi_1h,asset,boundary)
                rows=history(get,asset,boundary,root)
                spot,oi=safe(a),safe(b)
        else:rows=history(get,asset,boundary,root)
    except Exception:
        if not part:raise
        stamp,_,price,_=part[-1]
        return (dict(samples=0,stamp=stamp,cut=cut,price=price,delayed=cut-stamp>15000,minute_proxy=False),
                dict(status='unavailable',timeframes={'1h':[],'4h':[]},market='usdt_perpetual'))
    p=rows[-1][4]
    stamp=boundary-1
    tail=[]
    if part:
        stamp,_,p,_=part[-1]
        prices=[a[2] for a in part]
        tail=[[boundary,prices[0],max(prices),min(prices),p,sum(a[3] for a in part)]]
    stats=estimate(rows,p,spot,oi)
    stats.update(cut=cut,price=p,stamp=stamp,minute_proxy=not part,days=len(rows)/1440,
                 delayed=cut-stamp>15000)
    if len(rows)>=1440:stats['change']=100*(p/rows[-1440][1]-1)
    result=stats,chart(rows,tail,cut)
    return result+((rows,spot,oi),) if retain else result

def dxy(cut,request=fetch):
    raw=json.loads(request('https://xaus.com/api/v1/chart?symbol=dxy&range=5d&interval=5m',5))
    if (raw.get('symbol'),raw.get('interval'),raw.get('currency'))!=('dxy','5m','USD'):return None
    data=raw.get('data_state') or {}
    if data.get('status') not in ('fresh','stale'):return None
    values={}
    for pt in raw['points']:
        end=int(pt['t'])*1000+300000
        if end>cut or pt.get('c') is None:continue
        value=float(pt['c'])
        if not 0<value<10000 or end in values:return None
        values[end]=value
    if not values:return None
    end=max(values)
    return dict(value=values[end],observed_at=iso(end),intraday=True,
                stale=cut-end>900000 or data['status']=='stale')

def clean_news(items,cut):
    seen=set()
    out=[]
    for item in items:
        try:
            title=html.unescape(html.unescape(str(item['title'] or '')))
            title=re.sub(r'<[^>]*>|https?://\S+|[\x00-\x1f\u200b-\u200f\ufeff]',' ',title)
            title=' '.join(title.split())
            key=re.sub('[^a-z0-9]','',title.lower())
            date=datetime.fromisoformat(str(item['published']).replace('Z','+00:00'))
            if not date.tzinfo:date=date.replace(tzinfo=timezone.utc)
            if not 0<=cut-int(date.timestamp()*1000)<=3*DAY:continue
            if key in seen or len(key)<8 or not re.search(r'\b(bitcoin|btc|eth|ethereum|crypto\w*|ETF\w*|rates?|monetary|inflation|employment|consumer prices?|payroll\w*|CPI|PPI|FOMC|policy|liquidity|treasury|outlook|labor|stablecoins?|digital assets?)\b',title,re.I):continue
            seen.add(key)
            source=dict(fed_policy='Fed',fed_speeches='Fed',bls='BLS',boj='Bank of Japan',sec='SEC').get(item.get('source'),'Market news')
            out.append(dict(title=title[:175]+('…' if len(title)>175 else ''),source=source,published=iso(int(date.timestamp()*1000))))
        except (ValueError,TypeError,KeyError,OverflowError):continue
    return sorted(out,key=lambda x:x['published'],reverse=True)[:3]

def combine(r,live,fx,cut,db):
    tiles=r.setdefault('market_tiles',{})
    daily=tiles.get('dxy')
    if fx and (not daily or fx['observed_at'][:10]>=daily['observed_at'][:10]):tiles['dxy']=fx
    elif daily:daily.update(stale=True,intraday=False)
    r['headlines']=clean_news(r.get('headlines') or [],cut)
    r['request_ms']=cut
    if not live:
        r['perspective']=None
        if r.get('market_context'):
            r['market_context'].update(targets=None,obstacles={},reference=None)
        tiles.pop('target_roi',None)
        return r
    stats,ch=live[:2]
    p=stats['price']
    r.update(price=p,ticker_time=iso(stats['stamp']),change_pct=stats.get('change'),candle_chart=ch,perspective=stats)
    levels=level_overlays(dict(asset=r['asset'],completed_at=iso(cut)),ch,db,
                          include_candidates=True,allow_usd_reference=True)
    r['author_levels']=levels
    ctx=r.setdefault('market_context',{})
    goal=targets(p,10.9,10)
    ctx.update(targets=goal,basis='USDT perpetual',reference=p,
               zones=zones([b for b in ch['timeframes']['1h'] if not b['forming']],p),obstacles={})
    tiles['target_roi']=dict(value=10.9,leverage=10)
    for side in ('long','short'):
        lo,hi=sorted((p,float(goal[side])))
        items=[z['role'] for z in ctx['zones'] if z['low']<=hi and z['high']>=lo]
        for line in levels.get('levels',[]):
            point=line['points'][-1]
            if point['low']<=hi and point['high']>=lo:
                items.append('author level' if line['review_status']=='approved' else 'unverified level')
        ctx['obstacles'][side]=list(dict.fromkeys(items))
    return r

def realized(get,asset,cut,p):
    # Do not count a wick earlier in the entry minute or later in the final minute.
    start=(cut//MIN+1)*MIN
    end=cut+SPAN
    bars=candles(get,asset,start,end//MIN*MIN)
    def edge(a,b):
        prices=[r[2] for r in trades(get,asset,a,b)]
        if not prices:return []
        return [[a,prices[0],max(prices),min(prices),prices[-1]]]
    head=edge(cut+1,start)
    tail=edge(end//MIN*MIN,end+1)
    if not head:head=[[cut,p,p,p,p]]
    full=head+bars+tail
    out=path(full,p)
    # Sub-hour boundaries within a minute are not observable from OHLC.
    # Use the last complete minute at 1/2/4h. The 6h endpoint is exact.
    out['horizons']={}
    for hours in (.25,1,2,4,6):
        limit=cut+int(hours*HOUR)
        rows=full if hours==6 else head+[b for b in bars if b[0]+MIN<=limit]
        result=out if hours==6 else path(rows,p)
        block=dict(as_of_ms=limit if hours==6 else (limit//MIN)*MIN-1,
                   close=rows[-1][4],direction=result['direction'],first=result['first'])
        for side,index,sign in [('long',3,-1),('short',2,1)]:
            hit=result[side+'_minute']
            def drawdown(subset):
                return max([0.]+[100*sign*(b[index]/p-1) for b in subset])
            block[side]=dict(hit=bool(hit),order=pullback_case(rows,p,side),
                  mae_min=drawdown(rows[:hit-1] if hit else rows),
                  mae_max=drawdown(rows[:hit] if hit else rows))
        out['horizons']['15m' if hours==.25 else str(hours)]=block
    return out

class ForwardJournal(Journal):
    def record(self,r):
        stats=r.get('perspective')
        if not stats:return
        payload=dict(study59=r.get('_study59'),context58=r.get('context58'),
            version='5.9' if '_study59' in r else '5.8' if 'context58' in r else '5.7' if 'outlook57' in r else '5.6',
            outlook57=r.get('outlook57'),sources=r.get('_sources57'),tiles=r.get('market_tiles'),
            flows=r['market_context'].get('flows'),assessment=r.get('assessment'),lean=stats.get('lean','tie'),regimes=r.get('regimes') or [],
            stats=stats,targets=r['market_context']['targets'],obstacles=r['market_context']['obstacles'],
            coverage=r.get('available_sections'),requested=r.get('requested_sections'),quality=r.get('data_quality'))
        if '_flow510' in r:
            payload.update(version='5.10',flow510=r['_flow510'])
        if '_two5101' in r:
            payload.update(version='5.10.1',two5101=r['_two5101'])
        if '_social591' in r:
            payload['social591']=r['_social591']
            payload['social_prediction']=r.get('_social_prediction')
        payload.update({k:r[k] for k in ('trajectory524','scenario523','fast519','turn517','adaptive516','behavior515','reaction513','windows512','pressure512') if k in r})
        if r.get('outlook518'):
            try:
                from outlook518 import compact
                payload['outlook518']=compact(r['outlook518'])
            except Exception:
                r.setdefault('_audit',{})['outlook']='invalid summary'
        if '_audit' in r:
            from audit5102 import VERSION
            payload.update(version=VERSION,skips=r['_audit'])
            if not stats.get('samples') or stats.get('minute_proxy'):
                payload['skips']['base']='minute proxy' if stats.get('minute_proxy') else 'no matches'
        try:
            from behavior525 import classify
            flags=classify(payload)
            if flags:payload['behavior525']=flags
        except Exception:payload.setdefault('skips',{})['behavior525']='invalid inputs'
        try:
            from validation526 import REV,build
            windows=build(payload,r.get('_background526'),r.get('_order526'))
            if windows:
                payload['validation526']=dict(rev=REV,windows=windows)
            else:
                payload.setdefault('skips',{})['validation526']='no valid windows'
        except Exception as exc:
            payload.setdefault('skips',{})['validation526']=type(exc).__name__
        if payload.get('validation526'):
            try:
                from calibration527 import predict
                shadow = predict(r['asset'], stats['cut'], payload)
                if shadow:
                    payload['calibration527'] = shadow
                else:
                    payload.setdefault('skips', {})['calibration527'] = 'no comparable inputs'
            except Exception as exc:
                payload.setdefault('skips', {})['calibration527'] = type(exc).__name__
        from journal_416 import encode
        # Keep the actual forecast even when an optional experiment cannot be encoded.
        for key in ('calibration527','validation526','behavior525','trajectory524','scenario523','fast519','outlook518','turn517','adaptive516','behavior515','reaction513','windows512','pressure512','study59','flow510','two5101','social591','social_prediction','sources','tiles','flows'):
            if key not in payload:continue
            try:encode(payload[key])
            except (ValueError,TypeError,OverflowError):
                payload[key]=None
                payload.setdefault('skips',{})[key]='invalid optional data'
        encoded=encode(payload)
        state='pending' if stats['samples'] and not stats['minute_proxy'] else 'unscored'
        return self.save_forecast(r['asset'],stats['cut'],encoded,state)

    def save_forecast(self,asset,cut,encoded,state):
        with closing(self.db()) as db,db:
            row=db.execute('INSERT INTO runs(asset,clicked,ready,start,payload,state) VALUES(?,?,?,?,?,?) RETURNING id',
                (asset,cut,now(),cut,encoded,state)).fetchone()
        return row[0]

    def report(self):
        report=super().report()
        # Compare the two independent touch estimates with unfiltered, mature history.
        seen=set()
        losses={}
        social_records=[]
        records59=[]
        from audit5102 import Audit
        audit=Audit()
        records510=[]
        intraday=[]
        stable=[]
        entries=report['entries57']={}
        sources=report['sources57']={}
        checks=report['checks54']={}
        with closing(self.db()) as db:
            for asset,t,raw,observed,ready,state in db.execute("SELECT asset,start,payload,actual,ready,state FROM runs ORDER BY id"):
                payload=json.loads(raw or '{}')
                audit.record(payload,ready)
                if state!='done' or (asset,t) in seen:continue
                seen.add((asset,t))
                stats=payload['stats']
                actual=json.loads(observed)
                audit.checked(asset,payload,actual)
                stable.append((asset,t,payload,actual))
                if payload.get('two5101'):
                    intraday.append((asset,t,payload['two5101'],actual))
                if payload.get('flow510'):
                    records510.append((asset,t,payload['flow510'],actual))
                if payload.get('study59'):
                    if payload.get('social_prediction'):
                        social_records.append((asset,t,payload['study59'],payload['social_prediction'],actual))
                    records59.append((asset,t,payload['study59'],actual))
                if payload.get('context58'):
                    try:
                        from context58 import tally
                        tally(report,asset,payload['context58'],actual)
                    except ImportError:
                        report['context_missing']=True
                outlook=payload.get('outlook57')
                horizon=actual.get('horizons',{}).get('6')
                if outlook and horizon:
                    for side,item in outlook['sides'].items():
                        key=side.upper()+' '+item['entry']
                        group=entries.setdefault(asset,{}).setdefault(key,dict(n=0,target=0,unknown=0))
                        group['n']+=1
                        for outcome in ('target','unknown'):
                            group[outcome]+=int(horizon[side]['order']==outcome)
                votes=(payload.get('assessment') or {}).get('votes')
                if votes:
                    section=checks.setdefault(asset,{})
                    group='conflict' if votes['conflict'] else ('tie' if 'tie' in [votes[k] for k in ('hits','first','direction')] else 'aligned')
                    bucket=section.setdefault(group,dict(n=0,close=0,close_n=0,first=0,first_n=0))
                    bucket['n']+=1
                    if votes['direction']!='tie' and actual['direction']!='flat':
                        bucket['close_n']+=1
                        bucket['close']+=int(votes['direction']==actual['direction'])
                    if not votes['first_order_uncertain'] and actual['first'] in ('long','short'):
                        bucket['first_n']+=1
                        bucket['first']+=int(votes['first']==actual['first'])
                for side in ('long','short'):
                    y=int(bool(actual[side+'_minute']))
                    row=stats[side]
                    if 'baseline_pct' not in row:continue
                    a,b=losses.setdefault((asset,side),([],[]))
                    a.append((row['pct']/100-y)**2)
                    b.append((row['baseline_pct']/100-y)**2)
            for asset in ('BTC','ETH'):
                latest=db.execute("SELECT start,payload FROM runs WHERE asset=? ORDER BY start DESC,id DESC LIMIT 1",(asset,)).fetchone()
                if not latest:continue
                t,raw=latest
                payload=json.loads(raw)
                stats=payload.get('stats',{})
                if 'two5101' in payload:
                    report.setdefault('latest5101',{})[asset]=payload['two5101']
                if 'flow510' in payload:
                    report.setdefault('latest510',{})[asset]=payload['flow510']
                if 'sources' in payload:
                    missing=[g['name']+'.'+str(k) for g in payload.get('sources') or [] for k in g.get('failed',[])]
                    sources[asset]=(f"Latest request · {iso(t)[:16]} UTC · sections {payload.get('coverage')}/{payload.get('requested')} · "
                        f"features {stats.get('features',0)}/12 · spot {bool(stats.get('spot_used'))} · OI {bool(stats.get('oi_used'))}"
                        + (' · failed '+', '.join(missing)[:250] if missing else ''))
                    if 'study59' in payload and payload.get('version') not in ('5.6','5.7','5.8'):
                        study=payload.get('study59')
                        if study:
                            sources[asset]+=' · inputs '+', '.join(study['inputs'])
                            if 'combined' not in study['models']:sources[asset]+=' · combined unavailable'
                        else:sources[asset]+=' · study unavailable'
                    if 'social591' in payload:
                        soc=payload['social591']
                        sources[asset]+=(f" · X {soc['net_pp']:+d} pp · {soc['authors']} authors · {iso(soc['published'])[11:16]} UTC" if soc else ' · X unavailable')
        from audit5102 import spaced
        report['audit']=audit.lines()+spaced(stable)
        try:
            from validation526 import report as validation
            report['audit'].extend(validation(stable))
        except Exception as exc:
            report['audit'].append('5.26 unavailable · '+type(exc).__name__)
        try:
            from behavior525 import audit as counter525
            report['audit'].extend(counter525(stable))
        except Exception as exc:report['audit'].append('5.25 unavailable · '+type(exc).__name__)
        try:
            from trajectory524 import audit as audit524
            report['audit'].extend(audit524(stable))
        except Exception as exc:report['audit'].append('5.24 unavailable · '+type(exc).__name__)
        try:
            from scenario523 import audit as check_scenarios
            report['audit'].extend(check_scenarios(stable))
        except Exception as exc:
            report['audit'].append('5.23 audit unavailable · '+type(exc).__name__)
        try:
            from research512 import diagnostics
            report['audit'].extend(diagnostics(stable))
        except Exception as exc:
            report['audit'].append('Window audit unavailable · '+type(exc).__name__)
        try:
            from reaction513 import audit as reaction_audit
            report['audit'].extend(reaction_audit(stable))
        except Exception as exc:
            report['audit'].append('Reaction audit unavailable · '+type(exc).__name__)
        try:
            from regime515 import audit as bias_audit
            report['audit'].extend(bias_audit(stable))
        except Exception as exc:
            report['audit'].append('Bias audit unavailable · '+type(exc).__name__)
        try:
            from adaptive516 import report as paired516
            report['audit'].extend(paired516(stable))
        except Exception as exc:
            report['audit'].append('Adaptive audit unavailable · '+type(exc).__name__)
        try:
            from turn517 import report as turn_report
            report['audit'].extend(turn_report(stable))
        except Exception as exc:
            report['audit'].append('Turn audit unavailable · '+type(exc).__name__)
        try:
            from outlook518 import report as report518
            report['audit'].extend(report518(stable))
        except Exception as exc:
            report['audit'].append('Outlook audit unavailable · '+type(exc).__name__)
        try:
            from fast519 import report as report519
            report['audit'].extend(report519(stable))
        except Exception as exc:
            report['audit'].append('15m audit unavailable · '+type(exc).__name__)
        if social_records:
            try:
                from social591 import compare
                report['social591']=compare(social_records)
            except ImportError:
                report['audit'].append('Social comparison unavailable · module missing')
        if intraday:
            try:
                from intraday5101 import compare as compare_two
                report['scores5101']=compare_two(intraday)
                from reaction511 import compare as paired_reaction
                report['reaction511']=paired_reaction(intraday)
            except Exception as exc:
                print('2h report skipped',type(exc).__name__)
        if records510:
            try:
                from flow510 import compare as paired
                report['scores510']=paired(records510)
            except Exception as exc:
                print('Flow report skipped',type(exc).__name__)
        if records59:
            try:
                from study59 import score
                report['study59']=score(records59)
            except ImportError:
                report['audit'].append('5.9 comparison unavailable · module missing')
        if report.get('context_missing'):
            report['audit'].append('Momentum comparison unavailable · module missing')
        report['forward_brier']={asset+'_'+side:dict(n=len(a),model=statistics.mean(a),
            baseline=statistics.mean(b)) for (asset,side),(a,b) in losses.items()}
        report['warnings']=['first_run_per_asset_timestamp','windows_overlap','no_execution_costs']
        return report

    def settle(self,get=None,clock=None,*,limit=6,deadline=None):
        t=now() if clock is None else clock
        get=get or BinanceFutures(timeout=6)._get
        with closing(self.db()) as db:
            due=db.execute("SELECT id,asset,start,payload FROM runs WHERE state='pending' AND start<=? AND retry<=? ORDER BY start,id LIMIT ?",(t-SPAN-3000,t,limit)).fetchall()
        # Never reserve a Postgres connection while waiting for the exchange.
        for base in range(0,len(due),6):
            updates=[]
            for uid,asset,cut,raw in due[base:base+6]:
                if deadline is not None and time.monotonic()>=deadline:break
                try:
                    actual=realized(get,asset,cut,json.loads(raw)['stats']['price'])
                    updates.append(("UPDATE runs SET state='done',actual=?,error=NULL WHERE id=? AND state='pending'",(json.dumps(actual),uid)))
                except Exception as exc:
                    updates.append(("UPDATE runs SET error=?,retry=? WHERE id=? AND state='pending'",(type(exc).__name__,t+900000,uid)))
            if not updates:break
            with closing(self.db()) as db,db:
                for sql,args in updates:db.execute(sql,args)

def safe(future):
    try:return future.result()
    except Exception as exc:
        print('5.3 data unavailable:',type(exc).__name__,str(exc)[:90],flush=True)
        return None


def leader(f,key):
    margin=f['long'][key]-f['short'][key]
    return 'long' if margin>0 else 'short' if margin<0 else 'tie'


def alignment(f):
    """Avoid treating a one-case margin as confirmation or a third trade side."""
    votes={k:leader(f,k) for k in ('direction','hits','first')}
    sides=set(votes.values())-{'tie'}
    gaps={k:abs(f['long'][k]-f['short'][k]) for k in votes}
    return dict(**votes,gaps=gaps,conflict=len(sides)>1,
        first_order_uncertain=gaps['first']<=f.get('ambiguous',0),
        one_case=[k for k,v in gaps.items() if v==1])


def route(context,levels,side):
    price=context['reference']
    target=float(context['targets'][side])
    sign=1 if side=='long' else -1
    found=[]
    def add(a,b,label,mid):
        left,right=sorted((sign*(a-price),sign*(b-price)))
        if right<0 or left>abs(target-price):return
        edge=max(0,left)
        found.append(dict(label=label,edge=price+sign*edge,mid=mid,
                          distance=100*edge/price,inside=left<=0))
    for z in context.get('zones',[]):
        add(z['low'],z['high'],z['role'],z['pivot'])
    for line in levels:
        if not line.get('points'):continue
        last=line['points'][-1]
        label='author level' if line.get('review_status')=='approved' else 'unverified level'
        add(last['low'],last['high'],label,(last['low']+last['high'])/2)
    return sorted(found,key=lambda x:x['distance'])


def pullback_case(bars,price,side):
    # Check the 0.5% adverse excursion for ALL windows, including misses.
    goal=float(targets(price,10.9,10)[side])
    long=side=='long'
    for r in bars:
        hit=r[2]>=goal if long else r[3]<=goal
        adverse=r[3]<=price*.995 if long else r[2]>=price*1.005
        if hit and adverse:return 'unknown'
        if hit:return 'target'
        if adverse:return 'pullback'
    return 'neither'


def entry_paths(data,f):
    rows=data[0]
    index={r[0]:i for i,r in enumerate(rows)}
    out={}
    for side in ('long','short'):
        count=dict(target=0,pullback=0,unknown=0,neither=0)
        for t in f['starts']:
            i=index[t]
            if i<1 or i+360>len(rows):raise ValueError('Incomplete path')
            count[pullback_case(rows[i:i+360],rows[i-1][4],side)]+=1
        out[side]=count
    return out


def relationship(btc,eth):
    def relation(k):
        a,b=leader(btc,k),leader(eth,k)
        return 'tied' if 'tie' in (a,b) else ('same' if a==b else 'opposite')
    return (relation('direction'),relation('hits'))


def replay(btc,eth,pattern,orientation=None):
    """Six-hour non-overlapping outcomes. Refit each historical query on eligible past rows."""
    rows1,rows2=btc[0],eth[0]
    if rows1[-1][0]!=rows2[-1][0]:raise ValueError('Different cutoffs')
    total=matched=split=exact=exact_split=0
    counts={'BTC':0,'ETH':0}
    for lag in range(360,min(len(rows1),len(rows2))-20*360,360):
        guesses=[]
        observed=[]
        for rows,spot,oi in (btc,eth):
            i=len(rows)-lag
            price=rows[i-1][4]
            forecast=estimate(rows[:i],price,spot,oi)
            if not forecast.get('samples'):break
            guesses.append(forecast)
            close=rows[i+359][4]
            observed.append('long' if close>price else 'short' if close<price else 'tie')
        if len(guesses)!=2:continue
        total+=1
        if relationship(*guesses)!=pattern:continue
        matched+=1
        diverged=set(observed)=={'long','short'}
        split+=int(diverged)
        if orientation==tuple(leader(g,k) for g in guesses for k in ('direction','hits')):
            exact+=1
            exact_split+=int(diverged)
        for name,side in zip(('BTC','ETH'),observed):counts[name]+=side=='long'
    return dict(tested=total,matched=matched,opposite_closes=split,up=counts,exact=exact,exact_split=exact_split)


def pair_summary(asset,primary,other):
    if not other or len(other)<3 or len(primary)<3:return None
    ordered=(primary,other) if asset=='BTC' else (other,primary)
    a,b=[x[0] for x in ordered]
    if a['cut']!=b['cut'] or any(not x.get('samples') or x.get('delayed') or x.get('minute_proxy') for x in (a,b)):
        return None
    data1,data2=[x[2] for x in ordered]
    rows1,rows2=data1[0],data2[0]
    if rows1[-1][0]!=rows2[-1][0]:return None
    # Hourly log returns, not correlation of price levels.
    length=min(72,(min(len(rows1),len(rows2))-1)//60)
    def returns(rows):
        return [math.log(rows[-1-i*60][4]/rows[-61-i*60][4]) for i in range(length)]
    try:corr=round(statistics.correlation(returns(rows1),returns(rows2)),3)
    except statistics.StatisticsError:corr=None
    pattern=relationship(a,b)
    out=dict(close=pattern[0],touch=pattern[1],hours=length,correlation=corr,
             BTC=alignment(a),ETH=alignment(b))
    if 'opposite' in pattern or out['BTC']['conflict'] or out['ETH']['conflict']:
        out['study']=replay(data1,data2,pattern,tuple(leader(g,k) for g in (a,b) for k in ('direction','hits')))
    return out


def assess(r,primary,other):
    r['pilot']='5.6'
    f=r.get('perspective')
    if not f:return
    assessment=r['assessment']={}
    try:
        assessment['routes']={s:route(r['market_context'],r.get('author_levels',{}).get('levels',[]),s)
                              for s in ('long','short')}
        if not f.get('samples'):return
        assessment['votes']=alignment(f)
        if primary and len(primary)>2:
            assessment['paths']=entry_paths(primary[2],f)
        assessment['pair']=pair_summary(r['asset'],primary,other)
    except Exception as exc:
        print('5.5 partial comparison',type(exc).__name__,flush=True)

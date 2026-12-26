"""Closed-bar events. Freeze geometry before the possible break, never refit through it."""
from collections import defaultdict, Counter
from statistics import median
from levels55 import ms
from market_context import zones
from research512 import geometry, TIMES, M
from flow510 import imbalance

FRAMES={'15m':15,'1h':60,'4h':240}

def classify(prev,bar,lo,hi,sign,retest=False):
    # Mirror resistance into support. Positive means on the original side.
    near,far=sorted((sign*lo,sign*hi))
    close=sign*bar['close']
    low,high=sorted((sign*bar['low'],sign*bar['high']))
    if retest:
        if high<near:return
        if close<near:return 'Retest',-sign
        if close>far:return 'Failed breakout',sign
        return
    if sign*prev<=far or low>far:return
    if close<near:return 'Breakout',-sign
    if close>far:return ('Sweep' if low<near else 'Hold'),sign

def boundaries(history,levels,tf,shift):
    price=history[-1]['close']
    if tf=='1h':
        for z in zones(history,price):
            yield 'Pivot',z['low'],z['high'],1 if z['role']=='support' else -1,None
        for level in levels:
            if (level.get('review_status')!='approved' or level.get('reference_only')
                or level.get('shape')=='trendline' or ms(level['available_from'])>ms(history[-1]['end'])):continue
            point=level['points'][-1]
            yield 'Author',point['low'],point['high'],1 if price>point['high'] else -1,None
    pattern=geometry(history).get('pattern')
    if not pattern:return
    size=min(48,len(history))-1
    pad=.15*median(c['high']-c['low'] for c in history[-20:])
    def projection(pair):
        return pair[1]+shift*(pair[1]-pair[0])/size
    top,bottom=map(projection,(pattern['upper'],pattern['lower']))
    if top-bottom<=2*pad:return
    for mid,sign in ((top,-1),(bottom,1)):
        yield pattern['name'],mid-pad,mid+pad,sign,pattern

def events(bars,levels,tf):
    if len(bars)<6:return []
    # First test a prior breakout using exactly its original model.
    found=[]
    for lag in (2,1):
        history=bars[:-lag]
        if len(history)<5:continue
        first=bars[-lag]
        for source,lo,hi,sign,shape in boundaries(history,levels,tf,1):
            e=classify(history[-1]['close'],first,lo,hi,sign)
            if lag==2:
                if not e or e[0]!='Breakout':continue
                if shape:
                    def step(pair):return (pair[1]-pair[0])/(min(48,len(history))-1)
                    slope=step(shape['lower' if sign==1 else 'upper'])
                    lo+=slope
                    hi+=slope
                    if shape['upper'][1]+2*step(shape['upper'])-shape['lower'][1]-2*step(shape['lower'])<=hi-lo:continue
                e=classify(first['close'],bars[-1],lo,hi,sign,True)
            if not e:continue
            if any(v['source']==source and v['lo']<=hi and v['hi']>=lo for v in found):continue
            found.append(dict(source=source,kind=e[0],side='long' if e[1]>0 else 'short',
                              lo=lo,hi=hi,tf=tf,at=ms(bars[-1]['end'])))
    return found

def flows(rows,spot,end,minutes):
    flows={}
    i=(end-rows[0][0])//M
    if i<2*minutes or i>len(rows) or rows[i-1][0]+M!=end:return flows
    for venue in ('spot','perp'):
        values=[]
        try:
            for j in (i-minutes,i):
                if venue=='spot':
                    pairs=[spot[rows[j-1][0]+M-k*5*M] for k in range(minutes//5)]
                else:pairs=[(b[6],b[7]) for b in rows[j-minutes:j]]
                values.append(imbalance(pairs)[1])
            flows[venue]=values
        except (KeyError,ValueError,TypeError,IndexError,ArithmeticError):pass
    return flows

def flow_label(e,flow):
    sign=1 if e['side']=='long' else -1
    if len(flow)<2:return 'missing'
    if all(sign*b>0 for a,b in flow.values()):
        return 'reversal' if all(sign*a<0 for a,b in flow.values()) else 'aligned'
    if all(sign*b<0 for a,b in flow.values()):return 'opposed'
    return 'mixed'

def scan(r,data):
    f=r['perspective']
    rows,spot,_=data
    if (f.get('minute_proxy') or f.get('delayed') or not rows or
        not 0<=f['cut']-f['stamp']<=15000 or rows[-1][0]+M!=f['cut']//M*M or
        any(b[0]!=rows[0][0]+i*M for i,b in enumerate(rows))):return
    out={}
    for tf,minutes in FRAMES.items():
        bars=[b for b in r['candle_chart']['timeframes'].get(tf,[]) if not b.get('forming')]
        end=f['cut']//(minutes*M)*(minutes*M)
        if len(bars)<6 or any(ms(b['end'])!=end-i*minutes*M or ms(b['time'])!=end-(i+1)*minutes*M
                              for i,b in enumerate(reversed(bars))):continue
        group=events(bars,r['author_levels']['levels'],tf)
        flow=flows(rows,spot,end,minutes)
        for e in group:
            e['flow']=flow_label(e,flow)
            e['holds']=f['price']>e['hi'] if e['side']=='long' else f['price']<e['lo']
        out[tf]=dict(at=end,events=group,flows=flow)
    return out

def audit(stable):
    # First snapshot per event, then exclude overlapping windows within each cohort.
    cells=defaultdict(Counter)
    seen=set()
    last={}
    for asset,t,p,y in sorted(stable,key=lambda x:x[1]):
        for tf,g in (p.get('reaction513') or {}).items():
            for e in g['events']:
                key=(asset,tf,e['source'],e['kind'],e['side'],e['flow'],e['holds'])
                uid=(asset,tf,e['source'],e['at'],e['lo'],e['hi'])
                if uid in seen:continue
                seen.add(uid)
                for h,m in TIMES.items():
                    bucket=key+(h,)
                    if t-last.get(bucket,-10**15)<m*M:continue
                    block=y.get('horizons',{}).get(h.removesuffix('h'),{}).get(e['side'],{})
                    if 'order' not in block:continue
                    last[bucket]=t
                    c=cells[key]
                    c[h]+=1
                    c[h+'hit']+=int(block['hit'])
                    c[h+block['order']]+=1
    if not cells:return []
    lines=['5.13 · request price · hit / before 0.5% / unclear / n · 15m 1h 2h 4h 6h']
    for (asset,tf,source,kind,side,flow,holds),c in sorted(cells.items()):
        scores=' '.join(f"{c[h+'hit']}/{c[h+'target']}/{c[h+'unknown']}/{c[h]}" for h in TIMES)
        lines.append(f"{asset} {tf} {source} {kind} {side} {flow} {'held' if holds else 'lost'} · {scores}")
    return lines

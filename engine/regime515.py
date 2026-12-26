"""Forward-only diagnostics. No weights or overrides on the active forecast."""
from collections import Counter,defaultdict
from math import isfinite
from flow510 import M,imbalance

PATHS={'top':'topLongShortAccountRatio','crowd':'globalLongShortAccountRatio','positions':'topLongShortPositionRatio'}

def series(asset,cut,kind,get=None):
    if get is None:
        from futures_data import BinanceFutures
        get=BinanceFutures(timeout=3)._get
    symbol=asset+'USDT'
    stop=cut//(5*M)*5*M
    points={}
    for v in get('/futures/data/'+PATHS[kind],dict(symbol=symbol,period='5m',endTime=stop-1,limit=10)):
        t=int(v['timestamp'])
        if t>=stop:continue
        a,b=float(v['longAccount']),float(v['shortAccount'])
        if (v['symbol']!=symbol or t%(5*M) or t in points or not 0<=a<=1 or not 0<=b<=1
                or not abs(a+b-1)<.002):return {}
        points[t]=a*100
    return points

def positioning(sources,cut):
    out={}
    for k in PATHS:
        data=sources.get(k) or {}
        t=cut//(5*M)*5*M-5*M
        if t in data and t-30*M in data:
            out[k]=dict(long=data[t],change=data[t]-data[t-30*M],at=t)
    if 'top' in out and 'crowd' in out:
        out['gap']=out['top']['long']-out['crowd']['long']
    return out

def transition(data,cut):
    rows,spot,_=data
    end=cut//(5*M)*5*M
    if not rows or not spot:return
    i=(end-rows[0][0])//M
    if i<30 or i>len(rows):return
    bars=rows[i-30:i]
    if any(b[0]!=end+(k-30)*M for k,b in enumerate(bars)):return
    blocks=[]
    for j in (0,15):
        w=bars[j:j+15]
        try:
            s=imbalance([spot[b[0]+M] for b in w[4::5]])[1]
            p=imbalance([(b[6],b[7]) for b in w])[1]
        except (ValueError,KeyError,ArithmeticError):return
        blocks.append([s,p,100*(w[-1][4]/w[0][1]-1)])
    before,now=blocks
    if not all(isfinite(x) for x in before+now):return
    state='mixed'
    for sign,label in [(1,'buy'),(-1,'sell')]:
        if all(sign*x>0 for x in now[:2]):
            state=label+(' reversal' if all(sign*x<0 for x in before[:2]) else ' flow')
    return dict(state=state,blocks=blocks,end=end)

def observe(r,data,sources):
    f=r['perspective']
    if f.get('delayed') or f.get('minute_proxy') or not 0<=f['cut']-f['stamp']<=15000:return
    return dict(flow=transition(data,f['cut']),positioning=positioning(sources,f['cut']))

def audit(records):
    from audit5102 import leader,version
    cells=defaultdict(Counter)
    last={}
    for asset,t,p,y in sorted(records,key=lambda row:row[1]):
        side=leader(p)
        if not side:continue
        group=(asset,version(p))
        c=cells[group]
        c['raw']+=1
        c['short_raw']+=int(side=='short')
        if t-last.get(group,-10**15)<360*M:continue
        last[group]=t
        c[side]+=1
        if y.get('direction') in ('long','short'):
            c[side+'n']+=1
            c[side+'err']+=int(y['direction']!=side)
        h=y.get('horizons',{}).get('6',{})
        opposite='long' if side=='short' else 'short'
        order=[h.get(s,{}).get('order') for s in (side,opposite)]
        if not all(x in ('pullback','target','neither') for x in order):continue
        obs=p.get('behavior515') or {}
        flow=(obs.get('flow') or {}).get('state','')
        pos=obs.get('positioning',{})
        social=p.get('social591') or {}
        tags=['all']
        if flow.endswith('reversal'):
            tags.append('flow flip '+('with' if flow.startswith('buy')==(side=='long') else 'against'))
        if 'gap' in pos and pos['gap']!=0:
            tags.append('top share '+('higher' if pos['gap']>0 else 'lower'))
        if social.get('net_pp'):tags.append('X '+('bullish' if social['net_pp']>0 else 'bearish'))
        for tag in tags:
            c[tag+' n']+=1
            for k,v in enumerate(order):c[tag+str(k)]+=int(v=='target')
    lines=[]
    for (a,v),c in sorted(cells.items()):
        lines.append(f"{a} {v} · 6h SHORT touch lead {c['short_raw']}/{c['raw']} non-ties · spaced close errors L {c['longerr']}/{c['longn']} S {c['shorterr']}/{c['shortn']}")
        for tag in ('all','flow flip with','flow flip against','top share higher','top share lower','X bullish','X bearish'):
            if c[tag+' n']:lines.append(f"{tag} · target before 0.5% · lead {c[tag+'0']} vs inverse {c[tag+'1']} of {c[tag+' n']}")
    return lines

"""One matched cohort across horizons. Optional flow/price disagreement and chart overlays."""
from collections import Counter,defaultdict
from statistics import median,mean
from math import isfinite
from flow510 import imbalance,M

TIMES={'15m':15,'1h':60,'2h':120,'4h':240,'6h':360}

def curves(rows,f):
    from perspective55 import path
    if not f or not f.get('samples') or not f.get('starts'):return {}
    starts=sorted(f['starts'])
    idx=[(t-rows[0][0])//M for t in starts]
    if (len(idx)!=f['samples'] or idx[0]<1 or idx[-1]+360>len(rows)
        or rows[-1][0]+M!=f['cut']//M*M
        or any(a!=rows[i][0] for i,a in zip(idx,starts))
        or any(j-i<360 for i,j in zip(idx,idx[1:]))
        or any(b[0]!=rows[0][0]+k*M for k,b in enumerate(rows))):return {}
    out={}
    adverse={}
    for i in idx:
        ref=rows[i-1][4]
        adverse[i]=dict(long=next((k for k,b in enumerate(rows[i:i+360],1) if b[3]<=ref*.995),361),
                        short=next((k for k,b in enumerate(rows[i:i+360],1) if b[2]>=ref*1.005),361))
    for label,h in TIMES.items():
        paths=[path(rows[i:i+h],rows[i-1][4]) for i in idx]
        part=dict(n=len(paths),first=dict(Counter(x['first'] for x in paths)))
        for side in ('long','short'):
            part[side]=sum(x[side+'_minute'] is not None for x in paths)
            hits=[(x[side+'_minute'],adverse[i][side]) for i,x in zip(idx,paths) if x[side+'_minute']]
            part[side+'_clean']=sum(t<a for t,a in hits)
            part[side+'_unclear']=sum(t==a for t,a in hits)
            part[side+'_close']=sum(x['direction']==side for x in paths)
        part['both']=sum(bool(x['long_minute'] and x['short_minute']) for x in paths)
        out[label]=part
    for side in ('long','short'):
        if out['6h'][side]!=f[side]['hits'] or out['2h'][side]!=f[side]['by2']:return {}
    return out

def pressure(rows,spot):
    """Closed aligned 30m blocks. Compare with up to seven prior days (no current block)."""
    if not spot or len(rows)<31:return None
    end=rows[-1][0]+M
    i=len(rows)-(end//M)%5
    def block(j):
        w=rows[j-30:j]
        if len(w)!=30 or any(r[0]!=w[0][0]+k*M for k,r in enumerate(w)):raise ValueError
        t=w[-1][0]+M
        a=imbalance([spot[t-k*5*M] for k in range(6)])[1]
        b=imbalance([(r[6],r[7]) for r in w])[1]
        return a,b,100*(w[-1][4]/w[0][1]-1)
    try:a,b,move=block(i)
    except (KeyError,ValueError,ArithmeticError):return None
    history=[]
    for j in range(i-30,max(29,i-337*30),-30):
        try:history.append(block(j))
        except (KeyError,ValueError,ArithmeticError):continue
    if len(history)<96:return None
    limits=[sorted(abs(x[k]) for x in history)[int(.75*len(history))] for k in (0,1)]
    side=None
    if a*b>0 and abs(a)>=limits[0] and abs(b)>=limits[1] and a*move<=0:
        side='buy' if a>0 else 'sell'
    return dict(end=rows[i-1][0]+M,spot=a,perp=b,move=move,side=side,n=len(history),limits=limits)

def report(records):
    cells=defaultdict(list)
    last={}
    for asset,t,p,y in sorted(records,key=lambda v:v[1]):
        if t-last.get(asset,-10**15)<120*M:continue
        h=y.get('horizons',{}).get('2',{})
        if h.get('direction') not in ('long','short'):continue
        last[asset]=t
        cells[asset+' '+(p.get('side') or 'other')].append(h['direction']=='long')
    return [f'{k} · 30m pressure vs price · 2h up {sum(v)}/{len(v)}' for k,v in sorted(cells.items())]

def geometry(candles):
    """Latest 48 completed candles. Confirm extrema two closed bars later."""
    bars=[b for b in candles if not b.get('forming')][-48:]
    n=len(bars)
    if n<15:return {}
    unit=median(b['high']-b['low'] for b in bars)
    if unit<=0:return {}
    def pivots(key,sign):
        return [(i,b[key]) for i,b in enumerate(bars) if 2<=i<n-2 and
                all(sign*(b[key]-bars[j][key])>0 for j in (i-2,i-1,i+1,i+2))]
    highs,lows=pivots('high',1),pivots('low',-1)
    out={}
    if highs and lows:
        options=[(abs(a-b),i,j,a,b) for i,a in highs for j,b in lows if abs(i-j)>=4 and a>b]
        if options:
            span,i,j,a,b=max(options)
            if span>=3*unit:
                start,end=(a,b) if i<j else (b,a)
                out['fib']=dict(start=start,end=end,time=bars[max(i,j)]['time'],
                    lines=[[k,end+k*(start-end)] for k in (.382,.5,.618)])
    def fit(points):
        if len(points)<3 or points[-1][0]-points[0][0]<n*.4:return
        slope=median((b-a)/(j-i) for i,a in points for j,b in points if j>i)
        intercept=median(v-slope*i for i,v in points)
        if sum(abs(v-intercept-slope*i)<=.5*unit for i,v in points)<max(3,.7*len(points)):return
        return intercept,intercept+slope*(n-1)
    u,d=fit(highs),fit(lows)
    if not u or not d:return out
    w,z=u[0]-d[0],u[1]-d[1]
    if min(w,z)<unit:return out
    a,b=u[1]-u[0],d[1]-d[0]
    outside=[i for i,bar in enumerate(bars) if not d[0]+b*i/(n-1)-.25*unit<=bar['close']<=u[0]+a*i/(n-1)+.25*unit]
    if len(outside)>.1*n or n-1 in outside:return out
    if z<=.75*w and a<=.5*unit and b>=-.5*unit:
        name='Ascending triangle' if abs(a)<=.5*unit and b>.5*unit else 'Descending triangle' if abs(b)<=.5*unit and a<-.5*unit else 'Symmetrical triangle' if a<-.5*unit and b>.5*unit else None
    elif abs(z-w)<=.15*w and (a*b>=0 or max(abs(a),abs(b))<=.5*unit):
        name='Trading channel'
    else:return out
    if name:out['pattern']=dict(name=name,upper=u,lower=d,start=bars[0]['time'],end=bars[-1]['time'])
    return out

def diagnostics(stable):
    lines=report([(a,t,f['pressure512'],y) for a,t,f,y in stable if f.get('pressure512')])
    for label,minutes in TIMES.items():
        groups=defaultdict(list)
        last={}
        for asset,t,f,y in sorted(stable,key=lambda v:v[1]):
            w=(f.get('windows512') or {}).get(label)
            actual=y.get('horizons',{}).get(label.removesuffix('h'),{})
            if not w or not w['n'] or t-last.get(asset,-10**15)<minutes*M:continue
            if not all('hit' in actual.get(s,{}) for s in ('long','short')):continue
            groups[asset].append([(w[s]/w['n']-int(actual[s]['hit']))**2 for s in ('long','short')])
            last[asset]=t
        for asset,pairs in groups.items():
            a,b=map(mean,zip(*pairs))
            lines.append(f'{asset} {label} · touch Brier L/S {a:.3f}/{b:.3f} · spaced n={len(pairs)}')
    return lines

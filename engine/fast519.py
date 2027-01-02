"""15-minute horizon. Compare non-overlapping historical paths by pre-event volatility."""
from collections import defaultdict
from math import sqrt,log,isfinite
from statistics import mean,median
from market_context import targets
from research512 import M,geometry

REV='519a'
SIDES=('long','short')

def smooth(k,n):
    if not 0<=k<=n or n<1:raise ValueError('bad count')
    return (k+.5)/(n+1)

def snapshots(rows):
    # Roll the origin with the last complete minute. Geometry uses UTC candle boundaries only.
    bars=[]
    shapes={}
    for i in range(1,len(rows)+1):
        b=rows[i-1]
        if b[0]!=rows[0][0]+(i-1)*M or any(not isfinite(v) or v<=0 for v in b[1:5]) or not b[3]<=min(b[1],b[4])<=max(b[1],b[4])<=b[2]:
            raise ValueError('invalid minute series')
        if i>=15 and (b[0]+M)%(15*M)==0:
            chunk=rows[i-15:i]
            bars.append(dict(high=max(x[2] for x in chunk),low=min(x[3] for x in chunk),close=b[4],time=b[0]+M))
        if i<61 or (len(rows)-i)%15:continue
        p=b[4]
        rv=sqrt(sum(log(rows[j][4]/rows[j-1][4])**2 for j in range(i-60,i)))
        g=geometry(bars[-48:]) if len(bars)>=48 else {}
        name=g.get('pattern',{}).get('name')
        lines=g.get('fib',{}).get('lines',[])
        near=min(lines,key=lambda line:abs(line[1]-p)) if lines else None
        fib=near[0] if near and abs(near[1]/p-1)<=.001 else None
        shapes[i]=(rv,name,fib)
    return shapes

def outcome(rows,i):
    p=rows[i-1][4]
    goal=targets(p,10.9,10)
    bars=rows[i:i+15]
    if len(bars)!=15:raise ValueError('incomplete window')
    hi=max(x[2] for x in bars)
    lo=min(x[3] for x in bars)
    c=bars[-1][4]
    return (int(hi>=float(goal['long'])),int(lo<=float(goal['short'])),
            int(c>p)-int(c<p),100*(hi/p-1),100*(lo/p-1))

def rates(pool):
    return [smooth(sum(x[j] for x in pool),len(pool)) for j in (0,1)]

def fit(history,q,indices=None):
    if len(history)<240:return
    # Closest third in realized volatility. Include exact boundary ties.
    distances=[abs(x[0]-q[0]) for x,y in history]
    edge=sorted(distances)[len(history)//3-1]
    selected=[(x,y) for (x,y),d in zip(history,distances) if d<=edge]
    if indices is not None:indices.extend(j for j,d in enumerate(distances) if d<=edge)
    paths=[y for x,y in selected]
    up=sum(y[2]>0 for y in paths)
    down=sum(y[2]<0 for y in paths)
    info=dict(rev=REV,n=len(paths),total=len(history),rv=q[0]*100,
              hits=[sum(y[j] for y in paths) for j in (0,1)],
              neither=sum(not(y[0] or y[1]) for y in paths),
              up=up,down=down,high=median(y[3] for y in paths),low=median(y[4] for y in paths),
              estimate=rates(paths),background=rates([y for x,y in history]),studies={})
    for j,label in [(1,'pattern'),(2,'fib')]:
        if q[j] is None:continue
        sub=[y for x,y in selected if x[j]==q[j]]
        info['studies'][label]=dict(value=q[j],n=len(sub),estimate=rates(sub) if len(sub)>=30 else None)
    return info

def predict(rows,f,windows,outlook=None,*,selected=None):
    if not windows or not windows.get('15m') or not f or f.get('delayed') or f.get('minute_proxy'):return
    if not rows or rows[-1][0]+M!=f['cut']//M*M or not 0<=f['cut']-f['stamp']<=15000:return
    points=snapshots(rows)
    if not points:return
    q=points.pop(len(rows))
    indices=[]
    result=fit([(x,outcome(rows,i)) for i,x in points.items()],q,indices)
    if result and selected is not None:
        origins=list(points)
        selected.extend(origins[j] for j in indices)
    if result and outlook:
        from outlook518 import distribution
        origins=list(points)
        outlook['windows']['15m']=distribution(rows,[origins[j] for j in indices],15,f['price'])
    return result

def report(records):
    last={}
    losses=defaultdict(list)
    slices=defaultdict(list)
    for asset,t,p,y in sorted(records,key=lambda r:r[1]):
        model=p.get('fast519') or {}
        if model.get('rev')!=REV or t-last.get(asset,-10**15)<15*M:continue
        w=(p.get('windows512') or {}).get('15m')
        a=(y.get('horizons') or {}).get('15m',{})
        if not w or not all('hit' in a.get(s,{}) for s in SIDES):continue
        last[asset]=t
        obs=[int(a[s]['hit']) for s in SIDES]
        raw=[w[s]/w['n'] for s in SIDES]
        def loss(ps):return mean((x-v)**2 for x,v in zip(ps,obs))
        losses[asset].append([loss(raw),loss([smooth(w[s],w['n']) for s in SIDES]),loss(model['background']),loss(model['estimate']),int(not any(raw)),*obs])
        for k,v in model['studies'].items():
            if v['estimate']:slices[asset,k].append((loss(model['estimate']),loss(v['estimate'])))
    lines=[]
    for asset,data in losses.items():
        cols=list(zip(*data))
        lines.append(f'5.19 {asset} 15m n={len(data)} · old 0/0 {sum(cols[4])} · actual hits L/S {sum(cols[5])}/{sum(cols[6])}')
        lines.append('Brier raw / smoothed / all / volatility · '+' / '.join(f'{mean(c):.6f}' for c in cols[:4]))
    for (asset,k),values in slices.items():
        lines.append(f'{asset} {k} paired n={len(values)} · vol / subset '+' / '.join(f'{mean(c):.6f}' for c in zip(*values)))
    return lines

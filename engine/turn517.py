"""Forward-only challenge to directional bias. Never changes trading cards."""
from collections import defaultdict, Counter
from math import log, sqrt, isfinite
from statistics import mean
from adaptive516 import M, BLOCK, realized, distance_weights, TIMES
from regime515 import transition

REV='517a'

def features(data,i):
    rows=data[0]
    if i<121:return
    end=rows[i-1][0]+M
    j=i-end//M%5
    if j<121:return
    flow=transition(data,end)
    if not flow:return
    a,b=flow['blocks']
    prices=[rows[k-1][4] for k in range(j-120,j+1,5)]
    moves=[log(y/x) for x,y in zip(prices,prices[1:])]
    def z(xs):
        return sum(xs)/max(1e-12,sqrt(sum(x*x for x in xs)))
    x=(z(moves[:-6]),z(moves[-6:]),z(moves[-3:]),a[0],a[1],b[0],b[1])
    if not all(map(isfinite,x)):return
    return x

def describe(x):
    old,new,fast,_,_,spot,perp=x
    turn=old*new<0 and min(abs(old),abs(new))>=1
    state=('upturn' if new>0 else 'downturn') if turn else 'no confirmed turn'
    mismatch='selling while price rose' if max(spot,perp)<0<fast else (
        'buying while price fell' if min(spot,perp)>0>fast else 'no divergence')
    return state,mismatch

def estimate(q,pool):
    n=len(pool)
    if n<20:return
    points=[x for x,y in pool]
    # Identical robust bandwidth in direct and reflected arms.
    w=distance_weights(q,points+[tuple(-a for a in x) for x in points])
    if not w:return
    d,r=w[:n],w[n:]
    paired=[a+b for a,b in zip(d,r)]
    def ess(ws):return sum(ws)**2/sum(v*v for v in ws)
    if min(ess(d),ess(paired))<8:return
    scores={}
    for h in ('2h','6h'):
        scores[h]={}
        for side,other in [('long','short'),('short','long')]:
            direct=sum(v*y[h][side] for v,(_,y) in zip(d,pool))
            mirror=sum(v*y[h][other] for v,(_,y) in zip(r,pool))
            scores[h][side]=[direct/sum(d),(direct+mirror)/sum(paired)]
    state,gap=describe(q)
    return dict(rev=REV,state=state,gap=gap,n=n,effective=ess(paired),scores=scores)

def predict(data,f,trial):
    if not trial or trial.get('rev')!='516a' or f.get('delayed') or f.get('minute_proxy'):return
    rows=data[0]
    if not rows or rows[-1][0]+M!=f['cut']//M*M or not 0<=f['cut']-f['stamp']<=15000:return
    n=len(rows)
    q=features(data,n)
    if q is None:return
    pool=[]
    for i in range(n-BLOCK,max(120,n-85*BLOCK),-BLOCK):
        x=features(data,i)
        if x is not None:pool.append((x,realized(rows[i:i+BLOCK],rows[i-1][4])))
    result=estimate(q,pool)
    if result:result['flow_end']=f['cut']//(5*M)*(5*M)
    return result

def report(records):
    last={}
    paths=defaultdict(Counter)
    errors=defaultdict(list)
    leads=defaultdict(Counter)
    for asset,t,p,y in sorted(records,key=lambda row:row[1]):
        for h in ('2h','6h'):
            key=asset,h
            obs=y.get('horizons',{}).get(h[0]) or {}
            if not all('hit' in obs.get(s,{}) for s in ('long','short')):continue
            trial=p.get('turn517') or {}
            if trial.get('rev')!=REV:continue
            if t-last.get(key,-10**15)<TIMES[h]*M:continue
            last[key]=t
            scores=trial['scores'][h]
            old=p['adaptive516']['scores'][h]
            vals={}
            for side,other in [('long','short'),('short','long')]:
                a=obs[side]
                if a.get('order')=='pullback':
                    paths[key,side]['total']+=1
                    paths[key,side]['recovered']+=int(a['hit'])
                vals[side]=[old[side][0],old[side][3],*scores[side],old[other][0]]
            for j,(l,s) in enumerate(zip(vals['long'],vals['short'])):
                leads[key,j]['S' if s>l+1e-9 else 'L' if l>s+1e-9 else '=']+=1
            loss=[mean((vals[side][j]-obs[side]['hit'])**2 for side in vals) for j in range(5)]
            errors[key,'all'].append(loss)
            if trial['state'] in ('upturn','downturn'):errors[key,trial['state']].append(loss)
            if trial['gap']!='no divergence':errors[key,trial['gap']].append(loss)
    if not errors:return []
    out=['5.17 paired Brier (target hits) · base / adaptive / direct / mirror / inverse · spaced']
    for (key,label),rows in errors.items():
        tag=' '.join(key)
        out.append(f'{tag} {label} n={len(rows)} · '+' / '.join(f'{mean(c):.4f}' for c in zip(*rows)))
        if label=='all':
            out.append('SHORT leads · '+' / '.join(str(leads[key,j]['S']) for j in range(5)))
            def fraction(c):return f"{c['recovered']}/{c['total']}" if c['total'] else '—'
            out.append('Hit after 0.50% adverse · L / S · '+' / '.join(fraction(paths[key,s]) for s in ('long','short')))
    return out

"""Causal six-hour blocks, multi-output kernel forecasts and discounted Brier losses."""
from collections import defaultdict,Counter
from statistics import median,mean
from math import exp,log,sqrt,isfinite
from research512 import TIMES,M
from perspective55 import path
from intraday5101 import vector
from regime515 import transition

REV='516a'
BLOCK=360
KEYS=('up','long','short','long_clean','short_clean')
EXPERTS=('history','regime','impulse','flows','oi')
DECAY=2**(-1/12)
MIN_HISTORY=12

def state(rows,i,p):
    # 24 five-minute returns. No quote after the decision boundary.
    series=[rows[j-1][4] for j in range(i-120,i,5)]+[p]
    moves=[log(b/a) for a,b in zip(series,series[1:])]
    vol=sqrt(sum(x*x for x in moves))
    return (sum(moves)/max(vol,1e-12),100*vol)

def features(data,i,p):
    rows,spot,oi=data
    g=vector(rows,spot,oi,i,p)
    out={'history':(), 'regime':state(rows,i,p),'impulse':g['structure']+g['impulse']}
    if 'oi' in g:out['oi']=g['oi']
    if 'flows' in g:
        change=transition(data,rows[i-1][0]+M)
        if change:
            out['flows']=g['flows']+tuple(v for block in change['blocks'] for v in block[:2])
    return out

def realized(bars,p):
    # Single path scan. A same-minute collision is not a confirmed clean hit.
    r=path(bars,p)
    adverse={'long':next((j for j,b in enumerate(bars,1) if b[3]<=p*.995),361),
             'short':next((j for j,b in enumerate(bars,1) if b[2]>=p*1.005),361)}
    out={}
    for h,n in TIMES.items():
        close=bars[n-1][4]
        a=out[h]={'up':None if close==p else int(close>p)}
        for s in ('long','short'):
            hit=r[s+'_minute'] or 361
            a[s]=int(hit<=n)
            a[s+'_clean']=int(hit<=n and hit<adverse[s])
    return out

def base(windows):
    out={}
    for h in TIMES:
        w=windows[h]
        n=w['n']
        votes=w['long_close']+w['short_close']
        out[h]={'up':w['long_close']/votes if votes else None,
                **{k:w[k]/n for k in KEYS[1:]}}
    return out

def distance_weights(query,points):
    dist=[0.]*len(points)
    if query:
        count=0
        for v,col in zip(query,zip(*points)):
            mid=median(col)
            scale=1.4826*median(abs(x-mid) for x in col)
            if scale<1e-9:continue
            count+=1
            for j,x in enumerate(col):
                dist[j]+=min(9,((x-v)/scale)**2)
        if not count:return
        dist=[d/count for d in dist]
    w=[exp(-d/2) for d in dist]
    if sum(w)**2/sum(x*x for x in w)<8:return
    return w

def estimates(history,query):
    result={}
    for key,x in query.items():
        pool=[(g[key],y) for g,y in history if key in g]
        if len(pool)<MIN_HISTORY:continue
        weights=distance_weights(x,[a for a,_ in pool])
        if not weights:continue
        scores={}
        total=sum(weights)
        for h in TIMES:
            part=scores[h]={}
            for k in KEYS:
                val=sum(w*(y[h][k] or 0) for w,(_,y) in zip(weights,pool))
                denom=total if k!='up' else sum(w for w,(_,y) in zip(weights,pool) if y[h][k] is not None)
                part[k]=val/denom if denom else None
        result[key]=scores
    return result

def loss(pred,actual):
    return mean((pred[h][k]-actual[h][k])**2 for h in TIMES for k in KEYS
                if pred[h][k] is not None and actual[h][k] is not None)

def affinity(now,past):
    z,v=now
    a,b=past
    return .25+.75*exp(-.5*((z-a)**2+log((v+.001)/(b+.001))**2))

def weights_for(preds,records,current):
    # Relative to history on exactly the same dates. Missing experts cannot earn rewards.
    raw={}
    for name in preds:
        diffs=[(i,affinity(current,g)*d[name]) for i,(g,d) in enumerate(reversed(records)) if name in d]
        if len(diffs)<6:continue
        raw[name]=exp(-sum((DECAY**i)*diff for i,diff in diffs))
    total=sum(raw.values())
    return {k:v/total for k,v in raw.items()}

def combine(b,preds,weights):
    out={}
    for h in TIMES:
        part=out[h]={}
        for k in KEYS:
            primary=b[h][k]
            pairs=[(w,preds[name][h][k]) for name,w in weights.items() if preds[name][h][k] is not None]
            if primary is None or not pairs:continue
            model=sum(w*x for w,x in pairs)/sum(w for w,x in pairs)
            equal=mean(x for _,x in pairs)
            # Same anchor for both contenders isolates the weight update.
            part[k]=[primary,preds['history'][h][k],(primary+equal)/2,(primary+model)/2]
    return out

def predict(data,f,windows):
    if not f or not windows or f.get('minute_proxy') or f.get('delayed'):return
    rows,_,_=data
    n=len(rows)
    if (not 0<=f['cut']-f['stamp']<=15000 or n<20*BLOCK or
        rows[-1][0]+M!=f['cut']//M*M or any(b[0]!=rows[0][0]+j*M for j,b in enumerate(rows))
        or any(windows[h]['n']!=f['samples'] for h in TIMES)):return
    history=[]
    records=[]
    for i in reversed(range(n-BLOCK,max(120,n-85*BLOCK),-BLOCK)):
        ref=rows[i-1][4]
        q=features(data,i,ref)
        experts=estimates(history,q)
        y=realized(rows[i:i+BLOCK],ref)
        if 'history' in experts:
            ref_loss=loss(experts['history'],y)
            records.append((q['regime'],{k:loss(m,y)-ref_loss for k,m in experts.items()}))
        history.append((q,y))
    current=features(data,n,f['price'])
    experts=estimates(history,current)
    weights=weights_for(experts,records,current["regime"])
    if 'history' not in weights or len(weights)<2:return
    scores=combine(base(windows),experts,weights)
    trend,vol=current['regime']
    vols=sorted(g['regime'][1] for g,_ in history)
    state_name='Rising' if trend>=1 else 'Falling' if trend<=-1 else 'Range'
    band='high' if vol>vols[3*len(vols)//4] else 'low' if vol<vols[len(vols)//4] else 'typical'
    if not all(v is None or isfinite(v) and 0<=v<=1 for part in scores.values() for val in part.values() for v in val):return
    return dict(rev=REV,regime=state_name,volatility=band,z=trend,rv=vol,n=len(history),checks=len(records),
                weights=weights,scores=scores)

def paired(stable):
    groups=defaultdict(list)
    last={}
    for asset,t,p,y in sorted(stable,key=lambda x:x[1]):
        model=p.get('adaptive516') or {}
        if model.get('rev')!=REV:continue
        for h,minutes in TIMES.items():
            actual=(y.get('horizons') or {}).get(h.removesuffix('h'),{})
            for k,scores in model['scores'][h].items():
                key=asset,h,k
                if t-last.get(key,-10**15)<minutes*M or None in scores:continue
                last[key]=t
                if k=='up':
                    if actual.get('direction') not in ('long','short'):continue
                    truth=actual['direction']=='long'
                else:
                    a=actual.get(k.split('_')[0],{})
                    if 'hit' not in a:continue
                    if k.endswith('_clean'):
                        if a.get('order') not in ('target','pullback','neither'):continue
                        truth=a['order']=='target'
                    else:truth=a['hit']
                groups[key].append(tuple((v-truth)**2 for v in scores))
    return groups

def report(stable,full=False):
    groups=paired(stable)
    if not groups:return []
    lines=['5.16 paired Brier · base / history / equal / adaptive · lower is better']
    for (a,h,k),rows in sorted(groups.items()):
        if not full and (h not in ('2h','6h') or k=='up'):continue
        lines.append(f"{a} {h} {k} n={len(rows)} · "+' / '.join(f'{mean(v):.4f}' for v in zip(*rows)))
    return lines+by_regime(stable)

def by_regime(stable):
    """One observation per six hours per asset, selected before grouping."""
    cells=defaultdict(Counter)
    last={}
    for asset,t,p,y in sorted(stable,key=lambda x:x[1]):
        model=p.get('adaptive516') or {}
        if model.get('rev')!=REV or t-last.get(asset,-10**15)<360*M:continue
        last[asset]=t
        truth=y.get('horizons',{}).get('6',{})
        if not all('hit' in truth.get(k,{}) for k in ('long','short')):continue
        c=cells[asset,model['regime']]
        c['n']+=1
        scores=model['scores']['6h']
        for k in ('long','short'):c[k]+=int(truth[k]['hit'])
        for index in (0,3):
            c['short',index]+=int(scores['short'][index]>scores['long'][index]+1e-9)
            c['loss',index]+=mean((scores[k][index]-truth[k]['hit'])**2 for k in ('long','short'))
    lines=[]
    for (a,regime),c in sorted(cells.items()):
        n=c['n']
        lines.append(f"{a} {regime} 6h n={n} · S lead base/adaptive {c['short',0]}/{c['short',3]} · hits L/S {c['long']}/{c['short']} · Brier {c['loss',0]/n:.4f}/{c['loss',3]/n:.4f}")
    return lines

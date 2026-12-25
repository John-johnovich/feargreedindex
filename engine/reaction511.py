"""Shadow comparison only. The reference range ends before the final 30 minutes."""
from collections import defaultdict
from statistics import mean
from math import isfinite

def reaction(rows,i,price):
    reference=rows[i-120:i-30]
    recent=rows[i-30:i]
    hi=max(r[2] for r in reference)
    lo=min(r[3] for r in reference)
    top=max(r[2] for r in recent)
    bottom=min(r[3] for r in recent)
    return tuple(100*v/price for v in (top-hi,lo-bottom,price-hi,price-lo,price-top,price-bottom))

def state(v):
    up=v[0]>0 and v[2]<0
    down=v[1]>0 and v[3]>0
    if up and down:return 'Both edges crossed and reclaimed'
    if up:return 'Back below prior high'
    if down:return 'Back above prior low'
    if v[2]>0:return 'Above prior range'
    if v[3]<0:return 'Below prior range'
    return 'Inside prior range'

def candidate(rows,price,pool,blocks,at,choose,distance,summarize,n):
    if 'flows' not in blocks:return None
    q=reaction(rows,len(rows),price)
    values={i:{'range':reaction(rows,i,rows[i-1][4])} for i in pool}
    d=distance({'range':q},values,'range')
    if not d:return None
    # One extra group, same universe, same separation and sample size as joint.
    ids=choose(sorted(pool,key=lambda i:(sum(b[i] for b in blocks.values())+d[i],-i)),n)
    if len(ids)<n:return None
    return dict(state=state(q),scores=summarize([at(i) for i in ids]))

def compare(records):
    seen={}
    cells=defaultdict(list)
    for asset,t,m,y in sorted(records,key=lambda r:r[1]):
        if not m.get('reaction') or t-seen.get(asset,-10**15)<7200000:continue
        h=y.get('horizons',{}).get('2') or {}
        if not h:continue
        seen[asset]=t
        for key in ('up','long','short'):
            truth={'long':1,'short':0}.get(h.get('direction')) if key=='up' else h.get(key,{}).get('hit')
            preds=[p.get(key) for p in (m['scores']['joint'],m['reaction']['scores'])]
            if truth is None or any(x is None or not isfinite(x) for x in preds):continue
            cells[asset+' '+key].append([(x-truth)**2 for x in preds])
    return {k:(len(v),*map(mean,zip(*v))) for k,v in cells.items()}

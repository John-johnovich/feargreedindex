"""Historical distributions from the forecast snapshot. No user fills on server."""
from statistics import median,quantiles,mean
from collections import defaultdict
from math import isfinite
from research512 import TIMES,M

REV='518a'
EXTENDED={'12h':720,'24h':1440,'36h':2160,'48h':2880}

def distribution(rows,starts,n,price):
    highs,lows,closes=[],[],[]
    for i in starts:
        bars=rows[i:i+n]
        scale=price/rows[i-1][4]
        highs.append(max(b[2] for b in bars)*scale)
        lows.append(min(b[3] for b in bars)*scale)
        closes.append(bars[-1][4]*scale)
    if not all(isfinite(x) and x>0 for x in highs+lows+closes):raise ValueError('prices')
    return dict(n=len(closes),high=sorted(highs),low=sorted(lows),
                band=quantiles(closes,n=4,method='inclusive'),
                up=sum(x>price+1e-8 for x in closes),down=sum(x<price-1e-8 for x in closes))

def build(rows,f,windows):
    # windows is produced by research512.curves on this same snapshot.
    if not windows or not f or f.get('minute_proxy') or f.get('delayed'):return
    if not rows or not 0<=f['cut']-f['stamp']<=15000 or rows[-1][0]+M!=f['cut']//M*M:return
    p=f['price']
    indices=sorted((s-rows[0][0])//M for s in f['starts'])
    if len(indices)<20 or indices[0]<1 or indices[-1]+360>len(rows):return
    if any(j-i<360 for i,j in zip(indices,indices[1:])):return
    if any(b[0]!=rows[0][0]+i*M for i,b in enumerate(rows)):return
    if any(rows[i][0]!=s for i,s in zip(indices,sorted(f['starts']))):return
    result={}
    for h,n in TIMES.items():
        if windows[h]['n']!=len(indices):return
        result[h]=distribution(rows,indices,n,p)
    for h,n in EXTENDED.items():
        idx=range(len(rows)-n,0,-n)
        if len(idx)>=8:result[h]=distribution(rows,idx,n,p)
    return dict(rev=REV,price=p,windows=result)

def compact(model):
    return dict(rev=REV,price=model['price'],bands={k:model['windows'][k]['band'] for k in TIMES})

def evaluate(band,ref,close):
    lo,mid,hi=band
    scale=100/ref
    return (scale*abs(close-mid),scale*abs(close-ref),int(lo<=close<=hi),
            scale*(hi-lo+4*max(lo-close,close-hi,0)))

def report(records):
    last={}
    groups=defaultdict(list)
    for asset,t,p,y in sorted(records,key=lambda x:x[1]):
        model=p.get('outlook518') or {}
        if model.get('rev')!=REV:continue
        for h,n in TIMES.items():
            a=(y.get('horizons') or {}).get(h.removesuffix('h')) or {}
            close=a.get('close')
            key=asset,h
            if not close or t-last.get(key,-10**15)<n*M:continue
            last[key]=t
            groups[key].append(evaluate(model['bands'][h],model['price'],close))
    if not groups:return []
    out=['5.18 close · median MAE / unchanged MAE · middle 50% coverage · interval score (lower better)']
    for (asset,h),data in groups.items():
        a,b,c,d=map(mean,zip(*data))
        out.append(f'{asset} {h} n={len(data)} · {a:.3f}% / {b:.3f}% · {c:.1%} · {d:.3f}')
    return out

"""Experimental time-aligned return motifs. Never changes the live forecast."""
from collections import Counter, defaultdict
from itertools import combinations
from math import log, sqrt
from statistics import mean, median
from market_context import targets
from research512 import TIMES,M

REV='524a'
SIDES=('long','short')
OUTCOMES=('direct','dip','reversal','opposite','neither','unclear')

def classify(hit,other,order):
    if not hit:return 'opposite' if other else 'neither'
    if other and hit==other:return 'unclear'
    if other and other<hit:return 'reversal'
    if order=='unknown':return 'unclear'
    return 'dip' if order=='pullback' else 'direct'

def paths(rows,ref,excursions=None):
    """First barrier times, including ties in the same OHLC minute."""
    goal=targets(ref,10.9,10)
    up,dn=float(goal['long']),float(goal['short'])
    hit=[0,0]
    against=[0,0]
    lower=[0.,0.]
    upper=[0.,0.]
    out={}
    labels={n:h for h,n in TIMES.items()}
    for j,b in enumerate(rows,1):
        for i,adverse in enumerate((100*(1-b[3]/ref),100*(b[2]/ref-1))):
            if not hit[i]:upper[i]=max(upper[i],adverse)
        if b[2]>=up and not hit[0]:hit[0]=j
        if b[3]<=dn and not hit[1]:hit[1]=j
        if b[3]<=ref*.995 and not against[0]:against[0]=j
        if b[2]>=ref*1.005 and not against[1]:against[1]=j
        for i in (0,1):
            if not hit[i]:lower[i]=upper[i]
        if j in labels:
            if excursions is not None:
                excursions[labels[j]]={s:(lower[i],upper[i]) for i,s in enumerate(SIDES)}
            pair={}
            for i,side in enumerate(SIDES):
                a,t=against[i],hit[i]
                order='target' if not a or t<a else 'unknown' if t==a else 'pullback'
                pair[side]=classify(t,hit[1-i],order)
            out[labels[j]]=pair
    return out

def fingerprint(rows,i):
    """24 five-minute blocks immediately before i. No outcome bars."""
    if not 120<=i<=len(rows):return
    r=[]; flow=[]; volume=[]
    for j in range(i-120,i,5):
        window=rows[j:j+5]
        if any(not (0<b[1]<1e10 and 0<b[4]<1e10 and 0<=b[7]<=b[6]<1e20) for b in window):return
        total=sum(b[6] for b in window)
        if not total:return
        r.append(log(window[-1][4]/window[0][1]))
        flow.append(2*sum(b[7] for b in window)/total-1)
        volume.append(log(total))
    norm=sqrt(sum(x*x for x in r))
    if norm<1e-10:return
    center=mean(volume)
    volume=[max(-3,min(3,v-center)) for v in volume]
    peaks=[]
    for k in sorted(range(24),key=lambda j:-abs(r[j])):
        if abs(r[k])>1e-12 and all(abs(k-j)>1 for j in peaks):peaks.append(k)
        if len(peaks)==4:break
    if len(peaks)<2:return
    # Ordered sign pairs and spacing. No absolute price or time-of-day code.
    pairs={(r[a]>0,r[b]>0,b-a) for a,b in combinations(sorted(peaks),2)}
    return [x/norm for x in r],flow,volume,pairs,norm

def distance(x,y):
    def rms(a,b):return sqrt(sum((u-v)**2 for u,v in zip(a,b))/len(a))
    pairs=1-len(x[3]&y[3])/len(x[3]|y[3])
    return (sqrt(24)*rms(x[0],y[0])/2+rms(x[1],y[1])/2+
            rms(x[2],y[2])/6+pairs+min(1,abs(log(x[4]/y[4]))))/5

def build(rows,f):
    if (not f or f.get('delayed') or f.get('minute_proxy') or not rows or
        not 0<=f['cut']-f['stamp']<=15000 or rows[-1][0]+M!=f['cut']//M*M or
        any(b[0]!=rows[0][0]+j*M for j,b in enumerate(rows))):return
    starts=sorted(f.get('starts') or [])
    if len(starts)!=f.get('samples') or len(starts)<20:return
    indices=[(t-rows[0][0])//M for t in starts]
    if (indices[0]<120 or indices[-1]+360>len(rows) or
        any(rows[i][0]!=t for i,t in zip(indices,starts)) or
        any(j-i<360 for i,j in zip(indices,indices[1:]))):return
    # Avoid training on observations whose outcome enters the current fingerprint.
    query=fingerprint(rows,len(rows))
    pool=[]
    for i in indices:
        if i+360>len(rows)-120:continue
        fp=fingerprint(rows,i)
        if fp and query:pool.append((distance(query,fp),i))
    if len(pool)<20:return
    pool.sort()
    threshold=pool[11][0]
    selected=[i for dist,i in pool if dist<=threshold+1e-12]
    baseline=[i for _,i in pool]
    # Membership is fixed before reading any future path.
    draw={i:{} for i in selected}
    labels={i:paths(rows[i:i+360],rows[i-1][4],draw.get(i)) for i in baseline}
    # Include misses through expiry. Do not assume order in the hit minute.
    mae={h:{s:[round(median(draw[i][h][s][j] for i in selected),4) for j in (0,1)]
            for s in SIDES} for h in TIMES}
    def counts(group):
        return {h:{s:dict(Counter(labels[i][h][s] for i in group)) for s in SIDES} for h in TIMES}
    return dict(rev=REV,n=len(selected),total=len(pool),nearest=round(pool[0][0],6),
                cutoff=round(threshold,6),mae=mae,matches=counts(selected),base=counts(baseline))

def actual(block,side):
    other='short' if side=='long' else 'long'
    if side not in block or other not in block:return
    if not block[side]['hit']:return 'opposite' if block[other]['hit'] else 'neither'
    if block[other]['hit']:
        if block.get('first')==other:return 'reversal'
        if block.get('first')!=side:return 'unclear'
    return {'target':'direct','pullback':'dip','unknown':'unclear'}.get(block[side]['order'])

def audit(records):
    cells=defaultdict(Counter);last={}
    for asset,t,p,y in sorted(records,key=lambda r:r[1]):
        d=p.get('trajectory524') or {}
        if d.get('rev')!=REV:continue
        for h,minutes in TIMES.items():
            block=y.get('horizons',{}).get(h.removesuffix('h'),{})
            for side in SIDES:
                key=asset,h,side
                if t-last.get(key,-10**15)<minutes*M:continue
                truth=actual(block,side)
                if not truth:continue
                last[key]=t
                c=cells[key];c[truth]+=1
                if truth=='unclear':continue
                for name in ('base','matches'):
                    counts=d[name][h][side]
                    n=sum(counts.values())-counts.get('unclear',0)
                    if not n:break
                else:
                    c['n']+=1
                    for name in ('base','matches'):
                        counts=d[name][h][side]
                        n=sum(counts.values())-counts.get('unclear',0)
                        prob=counts.get('direct',0)/n
                        c[name]+=(prob-int(truth=='direct'))**2
    if not cells:return []
    out=['5.24 · spaced · direct/dip/reversal/opposite only/neither/unclear · direct Brier pool vs motif']
    for (asset,h,side),c in cells.items():
        n=c['n']
        score=f"{c['base']/n:.4f} vs {c['matches']/n:.4f} n={n}" if n else '—'
        out.append(f"{asset} {h} {side} "+'/'.join(str(c[k]) for k in OUTCOMES)+' · '+score)
    return out

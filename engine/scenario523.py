"""Frozen diagnostics. No prediction overrides or execution records."""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from levels55 import ms
from market_context import targets
from flow510 import M, imbalance

REV='523a'
SIDES=('long','short')
HORIZONS={'15m':15,'1':60,'2':120,'4':240,'6':360}

def entry_bound(edge,side,move):
    """Conservative cent boundary for a target no farther than the near edge."""
    if side not in SIDES or not 0<move<100 or edge<=0:raise ValueError('invalid boundary')
    rate=Decimal(str(move))/100
    value=Decimal(str(edge))/(1+rate if side=='long' else 1-rate)
    return float(value.quantize(Decimal('.01'),rounding=ROUND_FLOOR if side=='long' else ROUND_CEILING))

def obstacles(r,cut):
    for z in r['market_context'].get('zones',[]):
        if z.get('confirmed') and ms(z['confirmed'])<=cut:
            yield z['low'],z['high'],'1H pivot'
    for z in (r.get('author_levels') or {}).get('levels',[]):
        if z.get('review_status')!='approved' or not z.get('points'):continue
        if not z.get('available_from') or ms(z['available_from'])>cut:continue
        v=z['points'][-1]
        if v.get('time') and ms(v['time'])>cut:continue
        yield v['low'],v['high'],'Author reference' if z.get('reference_only') else 'Author'

def space(price,levels,move=1.09):
    """Inside a zone, never silently jump to the next obstacle."""
    out={}
    for side in SIDES:
        sign=1 if side=='long' else -1
        found=[]
        for lo,hi,source in levels:
            if not 0<lo<=hi:continue
            edge=lo if sign==1 else hi
            if lo<=price<=hi or sign*(edge-price)>0:
                found.append((max(0,sign*(edge-price)),edge,source,lo<=price<=hi))
        if not found:continue
        _,edge,source,inside=min(found)
        bound=entry_bound(edge,side,move)
        out[side]=dict(edge=edge,source=source,bound=bound,inside=inside,
                       fits=not inside and sign*(bound-price)>=0)
    return out

def flow_tags(obs):
    flow=obs.get('flow')
    if not flow:return []
    blocks=flow['blocks']
    tags=[]
    for side,k in [('long',1),('short',-1)]:
        if all(k*s<0 and k*p<0 and k*ret>0 for s,p,ret in blocks):
            tags.append(('absorption',side))
        if all(k*s>0 and k*p<0 and k*ret>=0 for s,p,ret in blocks):
            tags.append(('accumulation' if k==1 else 'distribution',side))
    return tags

def unwind(data,cut):
    # Compare base-quantity OI and price on the same completed 1h interval.
    rows,_,oi=data
    end=(cut//M*M-1)//(60*M)*(60*M)
    start=end-60*M
    if not oi or not rows or end not in oi or start not in oi:return
    i=(start-rows[0][0])//M
    if i<0:return
    bars=rows[i:i+60]
    if len(bars)!=60 or any(b[0]!=start+j*M for j,b in enumerate(bars)):return
    if not 0<oi[end]<oi[start]:return
    try:delta=imbalance([(b[6],b[7]) for b in bars])[1]
    except ValueError:return
    move=100*(bars[-1][4]/bars[0][1]-1)
    if delta*move<=0:return
    return dict(end=end,move=move,flow=delta,oi=100*(oi[end]/oi[start]-1),
                side='long' if move>0 else 'short')

def build(r,data):
    f=r['perspective']
    cut=f['cut']
    if f.get('delayed') or f.get('minute_proxy') or not 0<=cut-f['stamp']<=15000:return
    move=targets(f['price'],10.9,10)['move_pct']
    result=dict(rev=REV,room=space(f['price'],list(obstacles(r,cut)),move),tags=[])
    obs=r.get('behavior515') or {}
    result['flow_ready']=(obs.get('flow') or {}).get('end')==cut//(5*M)*5*M
    if result['flow_ready']:
        result['tags'].extend(flow_tags(obs))
    for tf,group in (r.get('reaction513') or {}).items():
        for e in group['events']:
            if e['kind'] in ('Sweep','Failed breakout') and e['holds'] and e['at']<=cut:
                result['tags'].append((tf+' '+e['kind'],e['side']))
    rows,_,oi=data
    t=(cut//M*M-1)//(60*M)*(60*M)
    result['oi_ready']=bool(oi and t in oi and t-60*M in oi)
    u=unwind(data,cut)
    if u:
        result['unwind']=u
        result['tags'].append(('short covering' if u['side']=='long' else 'long unwind',u['side']))
    result['tags']=sorted(set(result['tags']))
    return result

def summary(s):
    tags=', '.join(name+' '+side[0].upper() for name,side in s['tags']) or 'no candidate'
    room=' '.join(k[0].upper()+' '+('inside' if d['inside'] else 'fits' if d['fits'] else 'blocked')
                  for k,d in s['room'].items())
    missing=[key for key in ('flow','oi') if not s.get(key+'_ready')]
    return '5.23 study · '+tags+' · '+(room or 'no boundary')+(' · missing '+','.join(missing) if missing else '')

def audit(records):
    cells=defaultdict(Counter)
    last={}
    for asset,t,p,y in sorted(records,key=lambda x:x[1]):
        s=p.get('scenario523') or {}
        if s.get('rev')!=REV:continue
        labels=list(s['tags'])
        for side,d in s['room'].items():
            labels.append(('inside' if d['inside'] else 'fits' if d['fits'] else 'blocked',side))
        for label,side in labels:
            key=(asset,label,side)
            for h,n in HORIZONS.items():
                v=y.get('horizons',{}).get(h,{}).get(side,{})
                if v.get('order') not in ('target','pullback','neither','unknown'):continue
                if t-last.get((key,h),-10**15)<n*M:continue
                last[key,h]=t
                c=cells[key]
                c[h]+=1
                c[h+'hit']+=int(v['hit'])
                c[h+v['order']]+=1
    if not cells:return []
    lines=['5.23 candidates · hit / before 0.5% / unclear / n · 15m 1h 2h 4h 6h · spaced per group']
    for (asset,label,side),c in sorted(cells.items()):
        counts=' '.join(f"{c[h+'hit']}/{c[h+'target']}/{c[h+'unknown']}/{c[h]}" for h in HORIZONS)
        lines.append(f'{asset} {label} {side} · {counts}')
    return lines

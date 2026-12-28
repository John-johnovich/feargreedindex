"""Pre-outcome tags and a paired audit. Never a trading instruction."""
from collections import Counter,defaultdict
from audit5102 import leader,directions
from trajectory524 import actual

def classify(p):
    lead=leader(p)
    if not lead:return {}
    alt='short' if lead=='long' else 'long'
    scenario=p.get('scenario523') or {}
    room=scenario.get('room',{}).get(alt)
    tags=[k for k,s in scenario.get('tags',[]) if s==alt]
    fast=directions(p)[:2]
    alignment='missing' if any(x not in ('long','short') for x in fast) else (
        'counter' if fast==[alt,alt] else 'aligned' if fast==[lead,lead] else 'mixed')
    # Predeclared hypothesis. Missing modules cannot confirm a counter move.
    reclaim=any(k.endswith(('Sweep','Failed breakout')) for k in tags)
    flow=any(k in ('accumulation','distribution','absorption','short covering','long unwind') for k in tags)
    obs=p.get('behavior515') or {}
    gap=(obs.get('positioning') or {}).get('gap')
    top='missing' if gap is None else 'higher' if gap>0 else 'lower' if gap<0 else 'equal'
    room_ok=room.get('fits') if room else None
    return dict(rev='525a',lead=lead,alt=alt,fast=alignment,room=room_ok,top=top,
                reclaim=reclaim,flow=flow,candidate=bool(room_ok and (reclaim or flow) and alignment=='counter'))

def audit(records):
    cells=defaultdict(Counter)
    until={}
    for asset,t,p,y in sorted(records,key=lambda x:x[1]):
        d=p.get('behavior525') or classify(p)
        if not d:continue
        a,b=d['lead'],d['alt']
        block=(y.get('horizons') or {}).get('6') or {}
        first=y.get('first') or block.get('first')
        groups=['all']
        if t>=until.get(asset,0):
            until[asset]=t+21600000
            groups+=['spaced','fast '+d['fast'],'top '+d['top']]
            if d.get('rev')=='525a' and p.get('behavior525'):
                groups+=['forward candidate' if d['candidate'] else 'forward other']
                if d['reclaim']:groups.append('forward reclaim')
                if d['flow']:groups.append('forward flow')
                if d['room'] is not None:groups.append('forward room' if d['room'] else 'forward blocked')
        for g in groups:
            c=cells[asset,a,g];c['n']+=1
            c['lead' if first==a else 'opp' if first==b else 'none' if first=='neither' else 'unknown']+=1
            if all((block.get(s) or {}).get('order') for s in (a,b)):
                x,z=actual(block,a),actual(block,b)
                if x and z and 'unclear' not in (x,z):
                    c['paired']+=1;c['direct']+=x=='direct';c['inverse']+=z=='direct'
    if not cells:return []
    lines=['5.25 · 6h · first lead/opposite/neither/unknown · before 0.50% lead/opposite of paired · groups overlap']
    for (asset,side,g),c in sorted(cells.items()):
        lines.append(f"{asset} {side} {g} n={c['n']} · {c['lead']}/{c['opp']}/{c['none']}/{c['unknown']} · {c['direct']}/{c['inverse']} of {c['paired']}")
    return lines

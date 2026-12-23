"""Request-time diagnostics, deliberately separate from 5.7 matching and grades."""
from math import isfinite
from statistics import median

M = 60000


def sign(x):
    return 'long' if x > 0 else 'short' if x < 0 else 'flat'


def imbalance(pairs):
    if any(not 0 <= b <= q < 1e20 for q, b in pairs):
        return None
    q = sum(q for q, b in pairs)
    return 100 * (2 * sum(b for q, b in pairs) / q - 1) if q else None


def synced(minutes, spot, end):
    # Compare quote-volume imbalance over exactly the same closed 15 minutes.
    vals = [spot.get(end-i*5*M) for i in range(3)]
    bars = [minutes.get(end-i*M) for i in range(1,16)]
    if None in vals or None in bars:
        return None
    s = imbalance(vals)
    f = imbalance([(row[6], row[7]) for row in bars])
    return None if s is None or f is None else (s, f)


def flows(minutes, spot, cut):
    end = cut // (5*M) * (5*M)
    current = synced(minutes, spot, end)
    if not current:
        return None
    s, f = current
    out = dict(end=end, spot=s, perp=f, state='limited')
    prior = [pair for i in range(1,97)
             if (pair := synced(minutes, spot, end-i*15*M)) is not None]
    out['count'] = len(prior)
    if len(prior) >= 72:
        thresholds = [median(abs(z[i]) for z in prior) for i in (0,1)]
        out['thresholds'] = thresholds
        if not s or not f or abs(s)<thresholds[0] or abs(f)<thresholds[1]:
            out['state'] = 'weak'
        else:
            out['state'] = sign(s) if sign(s)==sign(f) else 'split'
    return out


def inspect(r, data):
    f = r.get('perspective') or {}
    votes = (r.get('assessment') or {}).get('votes')
    if not votes or not data or not f.get('samples'):
        return None
    rows, spot, _ = data
    cut = f['cut']
    boundary = cut//M*M
    if not rows or rows[-1][0]+M != boundary or f['stamp']>cut:
        return None
    minutes = {b[0]: b for b in rows}
    current = [f['move15'], f['move60']]
    if not all(isfinite(x) for x in current):
        return None
    directions = [sign(x) for x in current]
    matches = []
    hits = dict(long=0, short=0)
    from market_context import targets
    for t in f.get('starts', []):
        if t+360*M>boundary or any(t-k*M not in minutes for k in (1,15,60)):
            continue
        last = minutes[t-M][4]
        if [sign(last-minutes[t-k*M][1]) for k in (15,60)] != directions:
            matches.append(False)
            continue
        bars = [minutes.get(t+i*M) for i in range(360)]
        if None in bars:
            continue
        matches.append(True)
        goal = targets(last, 10.9, 10)
        hits['long'] += int(max(b[2] for b in bars) >= float(goal['long']))
        hits['short'] += int(min(b[3] for b in bars) <= float(goal['short']))
    live = not (f.get('minute_proxy') or f.get('delayed') or cut-f['stamp']>15000)
    lead = votes['hits']
    state = 'unavailable'
    if live and lead in ('long','short') and votes['gaps']['hits']>1 and 'flat' not in directions:
        state = ('mixed' if directions[0]!=directions[1] else
                 'aligned' if directions[0]==lead else 'opposed')
    return dict(state=state, lead=lead, moves=current, same=sum(matches), hits=hits, checked=len(matches),
                live=live, flow=flows(minutes, spot or {}, cut))


def tally(report, asset, ctx, actual):
    if not ctx or ctx['state']=='unavailable':
        return
    group = report.setdefault('momentum58',{}).setdefault(asset,{})
    bucket = group.setdefault(ctx['state'],dict(n=0,hit=0,first=0,unknown=0,close=0))
    side = ctx['lead']
    bucket['n'] += 1
    bucket['hit'] += int(bool(actual[side+'_minute']))
    bucket['first'] += int(actual['first']==side)
    bucket['unknown'] += int(actual['first']=='ambiguous')
    bucket['close'] += int(actual['direction']==side)

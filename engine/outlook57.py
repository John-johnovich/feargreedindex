"""Descriptive entry checks. Never change the historical sample or its frequencies."""
from math import isfinite

SIDES = ('long', 'short')


def historical(r):
    price = r['perspective']['price']
    nearest = {}
    for level in (r.get('author_levels') or {}).get('levels', []):
        if not level.get('points') or level.get('review_status') != 'approved':
            continue
        point = level['points'][-1]
        lo, hi = sorted((float(point['low']), float(point['high'])))
        if not (0 < lo <= hi and isfinite(hi)):
            continue
        role = 'resistance' if lo > price else 'support' if hi < price else 'zone'
        edge = min(max(price, lo), hi)
        distance = abs(edge-price)*100/price
        if role not in nearest or distance < nearest[role]['distance']:
            nearest[role] = dict(price=edge, distance=distance, low=lo, high=hi,
                                 reference_only=bool(level.get('reference_only')))
    return nearest


def evaluate(r):
    f = r.get('perspective') or {}
    a = r.get('assessment') or {}
    votes = a.get('votes')
    n = f.get('samples', 0)
    if not votes or n < 20:
        return None
    history = historical(r)
    direction = votes['direction']
    stale = f.get('minute_proxy') or f.get('delayed')
    incomplete = r.get('partial_snapshot') or (r.get('requested_sections') or 0) and (
        r.get('available_sections', 0) < .30*r['requested_sections'])
    sides = {}
    for side in SIDES:
        paths = (a.get('paths') or {}).get(side)
        obstacle = next((z for z in a.get('routes', {}).get(side, [])
                         if z['label'] != 'unverified level'), None)
        weak = votes['gaps']['direction'] <= 1
        risks, positives = [], []
        if weak:
            risks.append('No clear lead in 6h closes.')
        elif direction != side:
            risks.append('Most non-flat closes favor the other side.')
        else:
            positives.append('More 6h closes favor this side.')
        if votes['first_order_uncertain'] or votes['gaps']['first'] <= 1:
            risks.append('First target has no clear lead.')
        elif votes['first'] == side:
            positives.append('This target was reached first more often.')
        else:
            risks.append('The opposite target was reached first more often.')
        if votes['hits'] not in (side, 'tie'):
            risks.append('The opposite target was touched more often.')
        if obstacle:
            label = obstacle['label'].capitalize()
            risks.insert(0, label + (' at entry.' if obstacle['inside'] else
                        f" {obstacle['distance']:.2f}% away, before target."))
        valid = paths and sum(paths[k] for k in ('target','pullback','unknown','neither')) == n
        if not valid or stale or incomplete:
            entry, risk = 'Unavailable', 'Unknown'
            risks.insert(0, 'Reference price delayed.' if stale else 'Insufficient entry data.')
        else:
            # Unknown intraminute order can never improve a grade.
            adverse = paths['pullback'] > paths['target'] + paths['unknown']
            favorable = paths['target'] > paths['pullback'] + paths['unknown']
            if adverse:
                risks.append('A 0.50% pullback came first more often.')
            elif favorable:
                positives.append('Target preceded a 0.50% pullback more often.')
            else:
                risks.append('Pullback comparison is inconclusive.')
            if 2*paths['target'] <= n:
                risks.append('Target before pullback was not confirmed in a majority of cases.')
            close_barrier = obstacle and obstacle['distance'] <= .50
            if close_barrier or adverse or (not weak and direction != side):
                entry, risk = 'Poor', 'High'
            elif risks or votes['gaps']['hits'] <= 1:
                entry, risk = 'Moderate', 'Elevated'
            else:
                entry, risk = 'Favorable', 'Standard'
        sides[side] = dict(entry=entry, risk=risk, obstacle=obstacle, positives=positives,
                           risks=risks)
    return dict(direction=direction, weak=votes['gaps']['direction'] <= 1,
                history=history, sides=sides, version='5.7')

"""Frozen, private touch probabilities. Only applies after the fitting cutoff."""
from math import exp, isfinite
from validation526 import REV as AUDIT, SIDES, TIMES

REV = '527a'
CUTOFF = 1785542400000  # 2026-08-01 UTC
TRENDS = ('Range', 'Rising', 'Falling')
VOLS = ('low', 'typical', 'high')


def valid(x):
    return type(x) in (float, int) and isfinite(x) and 0 <= x <= 1


def vector(p, h, j):
    w = p['validation526']['windows'][h]
    if w['source'] != ('fast519' if h == '15m' else 'windows512'):
        return
    side = SIDES[j]
    values = [w['events'][side], w['background'][j]]
    if h != '15m':
        parts = p['adaptive516']['scores'][h][side]
        values.extend((parts[1], parts[3]))
    if all(map(valid, values)):
        return values


def calibrated(values, model):
    weights, offset, _ = model
    if len(weights) != len(values) or not all(map(valid, weights)) or abs(sum(weights)-1)>1e-8:
        raise ValueError('invalid mixture')
    q = min(1., max(0., sum(a*b for a,b in zip(values, weights))))
    result = q / (q + (1-q)*exp(-offset))
    if not valid(result):
        raise ValueError('invalid correction')
    return result


def predict(asset, cut, p):
    from weights527 import MODELS
    audit = p.get('validation526') or {}
    stats = p.get('stats') or {}
    if (asset not in MODELS or cut < CUTOFF or audit.get('rev') != AUDIT
            or stats.get('minute_proxy') or stats.get('delayed')
            or (p.get('targets') or {}).get('move_pct', 1.09) != 1.09):
        return
    context = p.get('adaptive516') or {}
    trend, vol = context.get('regime'), context.get('volatility')
    scores = {}
    for h in TIMES:
        if h not in audit['windows']:
            continue
        try:
            pair = {}
            for j, side in enumerate(SIDES):
                values = vector(p,h,j)
                if not values:
                    break
                models = MODELS[asset][h][side]
                key = trend if trend in models else 'global'
                if key + '/' + str(vol) in models:
                    key += '/' + str(vol)
                pair[side] = [calibrated(values,models['global']),calibrated(values,models[key])]
            if len(pair) == 2:
                scores[h] = dict(group=key, **pair)
        except (KeyError, TypeError, IndexError, ValueError, OverflowError):
            continue
    if scores:
        return dict(rev=REV, scores=scores)


def tags(p, side):
    """Features already frozen at forecast time. No label inferred from absence."""
    studies = (p.get('fast519') or {}).get('studies') or {}
    for key in ('fib', 'pattern'):
        if key in studies:
            yield key
    room = ((p.get('scenario523') or {}).get('room') or {}).get(side) or {}
    if room.get('source') == 'Author' and type(room.get('fits')) is bool:
        yield 'author fits' if room['fits'] else 'author blocks'
    stats = p.get('stats') or {}
    move = stats.get('move60')
    if type(move) in (float, int) and isfinite(move) and move:
        yield 'continuation' if (move > 0) == (side == 'long') else 'reversal'


def segment_scores(rows):
    """Uses the already spaced cohort. Tags may overlap; never sum counts."""
    from collections import defaultdict
    from statistics import mean
    cells = defaultdict(list)
    for d, observed, payload, _ in rows:
        shadow = payload.get('calibration527') or {}
        if not isinstance(shadow,dict) or shadow.get('rev') != REV:
            continue
        scores = shadow.get('scores') or {}
        pair = scores.get('6h') if isinstance(scores,dict) else None
        if not isinstance(pair,dict):
            continue
        for s in SIDES:
            v = pair.get(s)
            if s not in observed or not isinstance(v,list) or len(v)!=2 or not valid(v[1]):
                continue
            for tag in tags(payload, s):
                x, y = d['events'][s], observed[s]
                cells[tag,s].append((v[1]-y)**2-(x-y)**2)
    return {tag: {s: (len(values),mean(values)) for (name,s),values in cells.items() if name==tag}
            for tag in sorted({name for name,s in cells})}

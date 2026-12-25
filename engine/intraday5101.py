"""Independent 2h study. Only completed historical outcomes can enter the match pool."""
from math import isfinite
from statistics import median
from collections import Counter, defaultdict
from flow510 import imbalance, M
from perspective55 import path, extras

H = 120
N = 40
REV = 1
MODELS = ('history','structure','joint')
EVENTS = ('up','long','short','dip_recovery','bounce_fade')


def structure(rows, i, price):
    w = rows[i-H:i]
    return (100*(price/w[0][1]-1), 100*(max(r[2] for r in w)/price-1),
            100*(min(r[3] for r in w)/price-1))


def impulse(rows, i, price):
    return tuple(100*(price/rows[i-h][1]-1) for h in (30,15))


def flows(rows, spot, i):
    end = rows[i-1][0]+M
    aligned = end//(5*M)*(5*M)
    j = i-(end-aligned)//M
    if j<H:
        raise ValueError('short history')
    values = [spot[aligned-k*5*M] for k in range(24)]
    def period(a,b):
        return (imbalance(values[b//5:a//5])[1],
                imbalance([(r[6],r[7]) for r in rows[j-a:j-b]])[1])
    before = period(120,30)
    now = period(30,0)
    return now + tuple(x-y for x,y in zip(now,before))


def vector(rows, spot, oi, i, price):
    groups = {'structure':structure(rows,i,price),'impulse':impulse(rows,i,price)}
    if spot:
        try:
            groups['flows'] = flows(rows,spot,i)
        except (KeyError,ValueError,TypeError,ArithmeticError):
            pass
    if oi:
        try:
            value = extras(rows[i-1][0]+M,{},oi)[1]
            if value is not None and isfinite(value):
                groups['oi'] = (value,)
        except (ValueError,TypeError,ArithmeticError):
            pass
    return groups


def distance(query, pool, group):
    result = dict.fromkeys(pool,0.)
    valid = 0
    for k,x in enumerate(query[group]):
        vals = [g[group][k] for g in pool.values()]
        center = median(vals)
        scale = median(abs(y-center) for y in vals)
        if scale<=1e-10:
            continue
        valid += 1
        for i,y in zip(pool,vals):
            result[i] += min(5,abs(y-x)/scale)
    return {i:y/valid for i,y in result.items()} if valid else {}


def choose(ranked, limit):
    hits = []
    for i in ranked:
        if all(abs(i-j)>=H for j in hits):
            hits.append(i)
            if len(hits)==limit:
                break
    return hits


def signs(early, close):
    return {'up':None if close=='flat' else int(close=='long'),
            'dip_recovery':int(early=='short' and close=='long'),
            'bounce_fade':int(early=='long' and close=='short')}


def outcome(bars,ref):
    x = path(bars,ref)
    early = 'long' if bars[14][4]>ref else 'short' if bars[14][4]<ref else 'flat'
    return dict(signs(early,x['direction']),first=x['first'],early=early,
                long=int(bool(x['long_minute'])),short=int(bool(x['short_minute'])))


def summarize(cases):
    out = {}
    for key in EVENTS:
        vals = [case[key] for case in cases if case[key] is not None]
        out[key] = sum(vals)/len(vals) if vals else None
    return out


def predict(data, f, trace=None):
    from audit5102 import skip,invalid
    if not f or f.get('delayed') or f.get('minute_proxy') or not 0<=f['cut']-f['stamp']<=15000:
        return skip(trace,'2h',invalid(f))
    rows,spot,oi = data
    n = len(rows)
    if n<(N+1)*H or not 0<f['price']<1e10 or rows[-1][0]+M!=f['cut']//M*M:
        return skip(trace,'2h','short or stale history')
    if any(r[0]!=rows[0][0]+i*M for i,r in enumerate(rows)):
        return skip(trace,'2h','history gap')
    q = vector(rows,spot,oi,n,f['price'])
    pool = {}
    for i in range(n-H,H+3,-15):
        g = vector(rows,spot,oi,i,rows[i-1][4])
        if q.keys()<=g.keys():
            pool[i] = g
    if len(pool)<N:
        return skip(trace,'2h','insufficient aligned data')
    blocks = {name:d for name in q if (d:=distance(q,pool,name))}
    if not {'structure','impulse'}<=blocks.keys():
        return skip(trace,'2h','no price variation')
    sets = {'history':choose(pool,len(pool))}
    for key,parts in [('structure',['structure']),('joint',list(blocks))]:
        ranked = sorted(pool,key=lambda i:(sum(blocks[k][i] for k in parts),-i))
        sets[key] = choose(ranked,N)
    if min(map(len,sets.values()))<N:
        return skip(trace,'2h','fewer than 40 independent matches')
    cache = {}
    def at(i):
        if i not in cache:
            cache[i] = outcome(rows[i:i+H],rows[i-1][4])
        return cache[i]
    scores = {k:summarize([at(i) for i in ids]) for k,ids in sets.items()}
    cases = [at(i) for i in sets['joint']]
    from reaction511 import candidate
    try:
        extra=candidate(rows,f['price'],pool,blocks,at,choose,distance,summarize,N)
        if not extra:skip(trace,'reaction','no aligned flows or range matches')
    except Exception:
        extra=None
        skip(trace,'reaction','calculation error')
    return dict(reaction=extra,rev=REV,cut=f['cut'],ref=f['price'],inputs=list(blocks),values=q,
                flow_end=f['cut']//(5*M)*(5*M),n=N,history_n=len(sets['history']),
                scores=scores,starts=[rows[i][0] for i in sets['joint']],
                first=dict(Counter(c['first'] for c in cases)),
                early=dict(Counter(c['early'] for c in cases)))


def display(model):
    return dict(n=model['n'],first=model['first'],early=model['early'],
                inputs=model['inputs'],scores=model['scores']['joint'])


def compare(records):
    cells = defaultdict(list)
    last = {}
    for asset,t,v,actual in sorted(records,key=lambda r:r[1]):
        if v.get('rev')!=REV or t-last.get(asset,-10**15)<H*M:
            continue
        h = actual.get('horizons',{})
        if not h.get('15m') or not h.get('2'):
            continue
        end = h['2']
        truth = signs(h['15m']['direction'],end['direction'])
        truth.update({s:int(end[s]['hit']) for s in ('long','short')})
        last[asset] = t
        for event,y in truth.items():
            preds = [v['scores'][k][event] for k in MODELS]
            if y is not None and None not in preds:
                cells[asset+' '+event].append([(x-y)**2 for x in preds])
    return {k:[len(v),*[sum(a)/len(a) for a in zip(*v)]] for k,v in cells.items()}


def lines(report):
    if not report.get('latest5101') and not report.get('scores5101'):
        return []
    out = ['\n5.10.1 · 2h research · Brier, lower is better']
    for asset,m in report.get('latest5101',{}).items():
        out.append(asset+' · '+(', '.join(m['inputs']) if m else 'unavailable'))
    out.append('History / structure / joint · checked with 6h journal')
    for label,(n,*values) in report.get('scores5101',{}).items():
        out.append(f'{label} · {n} · '+' / '.join(f'{x:.4f}' for x in values))
    return out

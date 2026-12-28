"""Owner-only paired experiment. No network, training or changes to live cards."""
from math import exp, isfinite
from statistics import median
from collections import defaultdict

M = 60000
LABELS = ('15m up', '1h up', '6h up', '6h LONG touch', '6h SHORT touch')
WINDOWS = (15, 60, 360, 360, 360)


def imbalance(pairs):
    if not pairs or any(not (0 <= buy <= total and isfinite(total)) for total,buy in pairs):
        raise ValueError('invalid volume')
    q = sum(x for x,_ in pairs)
    if q <= 0:
        raise ValueError('empty interval')
    delta = sum(2*y-x for x,y in pairs)
    return delta, 100*delta/q


def snapshot(rows, spot, i):
    end = rows[i-1][0]+M
    aligned = end//(5*M)*(5*M)
    j = i-(end-aligned)//M
    if j < 180:
        raise ValueError('history')
    values = [spot[aligned-k*5*M] for k in range(36)]
    out = dict(end=aligned)
    for minutes in (15,60,90,180):
        for key,pairs in [('spot',values[:minutes//5]),
                          ('perp',[(r[6],r[7]) for r in rows[j-minutes:j]])]:
            delta, pct = imbalance(pairs)
            out[key+str(minutes)] = pct
            out[key+str(minutes)+'_usd'] = delta
    out['hours'] = [imbalance(values[k:k+12])[1] for k in (24,12,0)]
    change = out['change90'] = 100*(rows[j-1][4]/rows[j-90][1]-1)
    a,b = out['spot90'],out['perp90']
    out['pressure'] = ('sell' if max(a,b)<0 and change>=0 else
                       'buy' if min(a,b)>0 and change<=0 else 'none')
    return out


def extend_history(asset,data,f,get=None):
    """Backfill only an uncovered prefix of the selected analogs. No imputation."""
    rows,spot,oi=data
    if (not f or f.get('samples')!=40 or f.get('minute_proxy') or f.get('delayed')
            or not f.get('starts') or not spot or len(spot)!=6000):return data
    step=5*M
    first=min(f['starts'])//step*step-35*step
    oldest=min(spot)
    count=(oldest-first)//step
    if not 1<=count<=12:return data
    if get is None:
        from market_data import BinanceSpot
        get=BinanceSpot(timeout=2)._get
    batch=get('/api/v3/klines',dict(symbol=asset+'USDT',interval='5m',limit=count,endTime=oldest-step-1))
    extra={}
    for bar in batch:
        t=bar[0]+step
        q,b=float(bar[7]),float(bar[10])
        if (t not in range(first,oldest,step) or t in extra or bar[6]!=t-1 or
                not 0<=b<=q<1e20):return data
        extra[t]=(q,b)
    if len(extra)!=count:return data
    return rows,{**extra,**spot},oi


def predict(data, f, trace=None):
    from audit5102 import skip,invalid
    from perspective55 import path
    if not f or f.get('samples')!=40 or f.get('minute_proxy') or f.get('delayed'):
        return skip(trace,'flow',invalid(f))
    rows,spot,_ = data
    if not rows or not spot or not 0<=f['cut']-f['stamp']<=15000:
        return skip(trace,'flow','missing spot or quote timing')
    first = rows[0][0]
    if (rows[-1][0]+M!=f['cut']//M*M or
            any(row[0]!=first+k*M for k,row in enumerate(rows))):
        return skip(trace,'flow','history gap or stale boundary')
    indices = sorted((t-first)//M for t in f['starts'])
    if (len(indices)!=40 or indices[0]<360 or indices[-1]+360>len(rows)
            or any((t-first)%M for t in f['starts'])
            or any(b-a<360 for a,b in zip(indices,indices[1:]))):
        return skip(trace,'flow','invalid analog windows')
    try:
        cur = snapshot(rows,spot,len(rows))
        past = [snapshot(rows,spot,i) for i in indices]
    except KeyError as exc:
        t=exc.args[0]
        reason='historical spot gap' if isinstance(t,int) and t<rows[-1][0]-180*M else 'recent spot gap'
        return skip(trace,'flow',reason)
    except (ValueError,TypeError,ArithmeticError):
        return skip(trace,'flow','invalid flow interval')
    # Each block contributes one distance. Clip the effect of any single outlier.
    distances = [0.0]*40
    blocks = [('spot60','spot180'), ('perp60','perp180'), ('spot90','perp90','change90')]
    for keys in blocks:
        for key in keys:
            center = median(v[key] for v in past)
            scale = median(abs(v[key]-center) for v in past)
            if scale <= 1e-9:
                continue
            for k,v in enumerate(past):
                distances[k] += min(3,abs(cur[key]-v[key])/scale)/len(keys)
    weights = [exp(-d/4) for d in distances]  # fourth block = pressure mismatch
    for k,v in enumerate(past):
        if v['pressure']!=cur['pressure']:
            weights[k] *= exp(-.25)
    outcomes = []
    for i in indices:
        ref = rows[i-1][4]
        bars = rows[i:i+360]
        r = path(bars,ref)
        outcomes.append([None if bars[h-1][4]==ref else int(bars[h-1][4]>ref)
                         for h in (15,60,360)]+[int(bool(r[s+'_minute'])) for s in ('long','short')])
    pairs = []
    for col in zip(*outcomes):
        valid = [(x,w) for x,w in zip(col,weights) if x is not None]
        if len(valid)<20:
            pairs.append(None)
            continue
        base = sum(x for x,w in valid)/len(valid)
        weighted = sum(x*w for x,w in valid)/sum(w for x,w in valid)
        pairs.append([base,weighted])
    if any(abs(pairs[k][0]*100-f[s]['pct'])>1e-7 for k,s in [(3,'long'),(4,'short')]):
        return skip(trace,'flow','baseline mismatch')
    return dict(revision=1,flow=cur,pairs=pairs,ess=sum(weights)**2/sum(w*w for w in weights))


def compare(records):
    last, cells = {}, defaultdict(list)
    for asset,t,model,actual in sorted(records,key=lambda x:x[1]):
        if model.get('revision')!=1:
            continue
        h = actual.get('horizons',{})
        truth = [h.get(k,{}).get('direction') for k in ('15m','1','6')]
        truth = [dict(long=1,short=0).get(x) for x in truth]+[
            int(bool(actual[s+'_minute'])) if s+'_minute' in actual else None for s in ('long','short')]
        for k,(pair,y) in enumerate(zip(model['pairs'],truth)):
            key = (asset,k)
            if not pair or y is None or t-last.get(key,-10**15)<WINDOWS[k]*M:
                continue
            last[key] = t
            cells[key].append([(p-y)**2 for p in pair])
    return {asset+' '+LABELS[k]:[len(vals),*[sum(col)/len(vals) for col in zip(*vals)]]
            for (asset,k),vals in sorted(cells.items())}


def lines(report):
    if not report.get('latest510') and not report.get('scores510'):
        return []
    out = ['\n5.10 · Shadow only · closed 5m flows']
    for asset,v in report.get('latest510',{}).items():
        if not v:
            out.append(asset+' · no comparable sample')
            continue
        flow = v['flow']
        out.append(asset+' · spot 3 hourly balances % · '+' / '.join(f'{x:+.1f}' for x in flow['hours'])
                   +' · 90m absorption candidate: '+dict(sell='sales',buy='buys',none='none')[flow['pressure']])
        out.append('Up 15m / 1h / 6h · LONG / SHORT touches 6h · shadow %')
        out.append(' / '.join(f'{p[1]*100:.1f}' if p else '—' for p in v['pairs']))
    out.append('Paired Brier · base vs flow · lower is better · non-overlapping per horizon')
    for label,(n,a,b) in report.get('scores510',{}).items():
        out.append(f'{label} · n={n} · {a:.4f} vs {b:.4f}')
    if not report.get('scores510'):
        out.append('Awaiting eligible 6h checks')
    return out

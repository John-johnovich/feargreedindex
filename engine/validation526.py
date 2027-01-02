"""Private audit of displayed forecasts. Never mutates an estimate or an outcome."""
from collections import Counter, defaultdict
from math import sqrt, isfinite
from statistics import mean
from research512 import TIMES, M

SIDES = ('long','short')
REV = '526a'


def background(rows):
    """Unmatched disjoint blocks, anchored at the last fully closed minute."""
    from perspective55 import path
    out = {}
    for h, length in TIMES.items():
        counts = Counter()
        for i in range(len(rows)-length, 0, -length):
            block = path(rows[i:i+length], rows[i-1][4])
            counts['n'] += 1
            for side in SIDES:
                counts[side] += int(block[side+'_minute'] is not None)
        if counts:
            out[h] = [counts[s]/counts['n'] for s in SIDES]
    return out


def interval(k, n):
    # Descriptive Wilson band for observed counts, not a guarantee of independence.
    z = 1.95996398454
    d = n + z*z
    center = (k + z*z/2)/d
    half = z*sqrt(k*(n-k)/n + z*z/4)/d
    return [max(0.,center-half),min(1.,center+half)]


def fast_order(rows, indices):
    from perspective55 import path,pullback_case
    counts=Counter()
    for i in indices:
        bars=rows[i:i+15]
        ref=rows[i-1][4]
        counts[path(bars,ref)['first']]+=1
        for s in SIDES:
            counts[s+'_'+pullback_case(bars,ref,s)]+=1
    return dict(counts)


def build(payload, bg=None, order=None):
    stats = payload.get('stats') or {}
    if stats.get('minute_proxy') or stats.get('delayed'):
        return {}
    result = {}
    for h,w in (payload.get('windows512') or {}).items():
        if h not in TIMES or not w or not w.get('n'):
            continue
        fast = payload.get('fast519') if h=='15m' else None
        n = fast['n'] if fast else w['n']
        hits = fast['hits'] if fast else [w[s] for s in SIDES]
        rates = fast['estimate'] if fast else [k/n for k in hits]
        base = fast['background'] if fast else (bg or {}).get(h)
        if base is None and h=='6h' and all('baseline_pct' in stats.get(s,{}) for s in SIDES):
            base = [stats[s]['baseline_pct']/100 for s in SIDES]
        up,down = (fast['up'],fast['down']) if fast else (w['long_close'],w['short_close'])
        neither = fast['neither'] if fast else w['first'].get('neither',0)
        both = sum(hits)+neither-n
        if (not 0 <= both <= min(hits) or up+down>n or
            any(not 0<=x<=n for x in [*hits,up,down,neither]) or
            any(not isfinite(x) or not 0<=x<=1 for x in [*rates,*(base or [])])):
            raise ValueError('inconsistent audit sample')
        bands = [interval(k,n) for k in hits]
        events = dict(long=rates[0],short=rates[1],up=up/n,down=down/n,
                      flat=(n-up-down)/n,neither=neither/n,both=both/n)
        if fast and order:
            for s in SIDES:
                events[s+'_first']=order.get(s,0)/n
                known=n-order.get(s+'_unknown',0)
                if known:
                    events[s+'_clean']=order.get(s+'_target',0)/known
        if not fast:
            for s in SIDES:
                events[s+'_first'] = w['first'].get(s,0)/n
                if s+'_clean' in w:
                    known = n-w.get(s+'_unclear',0)
                    if known:
                        events[s+'_clean'] = w[s+'_clean']/known
        result[h] = dict(source='fast519' if fast else 'windows512',n=n,hits=hits,
                         events=events,bands=bands,background=base,
                         delta_pp=[100*(x-y) for x,y in zip(rates,base)] if base else None,
                         overlap=max(b[0] for b in bands)<=min(b[1] for b in bands))
    return result


def truth(block):
    out = {}
    for s in SIDES:
        a = block.get(s) or {}
        if isinstance(a.get('hit'),bool):
            out[s] = int(a['hit'])
        if a.get('order') in ('target','pullback','neither'):
            out[s+'_clean'] = int(a['order']=='target')
        if block.get('first') in ('long','short','neither'):
            out[s+'_first'] = int(block['first']==s)
    if all(s in out for s in SIDES):
        out.update(both=out['long']*out['short'],neither=int(not any([out[s] for s in SIDES])))
    if block.get('direction') in ('long','short','flat'):
        for k,s in zip(('up','down','flat'),('long','short','flat')):
            out[k] = int(block['direction']==s)
    return out


def evaluate(records):
    """Select by forecast time BEFORE looking at outcomes. Separate model vintages."""
    groups = defaultdict(list)
    until = {}
    for asset,t,p,y in sorted(records,key=lambda x:x[1]):
        audit = p.get('validation526') or {}
        if audit.get('rev') != REV:
            continue
        for h,d in audit['windows'].items():
            key = asset,p.get('version','unknown'),h
            if t < until.get(key,-1):
                continue
            until[key] = t+TIMES[h]*M
            block = (y.get('horizons') or {}).get(h.removesuffix('h'),{})
            obs = truth(block)
            groups[key].append((d,obs,p,block))
    out = {}
    for (asset,version,h),rows in groups.items():
        result = dict(n=len(rows),sources=dict(Counter(d['source'] for d,*_ in rows)),
                      events={},paired={},mae={})
        for event in sorted({k for d,*_ in rows for k in d['events']}):
            pairs = [(d['events'][event],o[event]) for d,o,_,_ in rows if event in o and event in d['events']]
            if pairs:
                result['events'][event] = dict(n=len(pairs),observed=sum(y for x,y in pairs),
                    expected=mean(x for x,y in pairs),brier=mean((x-y)**2 for x,y in pairs))
        for j,s in enumerate(SIDES):
            bounds = [b[s] for _,_,_,b in rows if all(k in b.get(s,{}) for k in ('mae_min','mae_max'))]
            if bounds:
                result['mae'][s] = [mean(a[k] for a in bounds) for k in ('mae_min','mae_max')]
            comp = defaultdict(list)
            for d,o,p,_ in rows:
                if s not in o:
                    continue
                candidates = {}
                if d.get('background') is not None:
                    candidates['background'] = d['background'][j]
                for model,names in [('adaptive516',['base','history','equal','adaptive']),
                                    ('turn517',['direct','mirror'])]:
                    scores = (p.get(model) or {}).get('scores',{}).get(h,{}).get(s) or []
                    candidates.update(zip(names,scores))
                shadow = p.get('calibration527')
                if isinstance(shadow,dict) and shadow.get('rev')=='527a':
                    scores = shadow.get('scores')
                    cell = scores.get(h) if isinstance(scores,dict) else None
                    values = cell.get(s) if isinstance(cell,dict) else None
                    if (isinstance(values,list) and len(values)==2 and
                            all(type(v) in (float,int) and 0<=v<=1 for v in values)):
                        candidates.update(zip(('global527','regime527'),values))
                for name,v in candidates.items():
                    if v is not None and 0<=v<=1:
                        comp[name].append(((d['events'][s]-o[s])**2,(v-o[s])**2))
            result['paired'][s] = {name:dict(n=len(a),card=mean(x for x,y in a),
                other=mean(y for x,y in a)) for name,a in comp.items()}
        # Split only after the common time grid is frozen. Never pick a second
        # overlapping observation just because its regime was different.
        result['by_regime']={}
        for label in ('Rising','Range','Falling','unknown'):
            cohort=[(d,o) for d,o,p,_ in rows if
                    ((p.get('adaptive516') or {}).get('regime') or 'unknown')==label]
            if not cohort:
                continue
            cell={}
            for side in SIDES:
                values=[(d['events'][side],o[side]) for d,o in cohort if side in o]
                if values:
                    cell[side]=dict(n=len(values),bias_pp=100*mean(x-y for x,y in values))
            if cell:
                result['by_regime'][label]=cell
        if h=='6h' and any(p.get('calibration527') for _,_,p,_ in rows):
            from calibration527 import segment_scores
            result['segments527']=segment_scores(rows)
        latest=rows[-1][0]
        previous=[d for d,*_ in rows[:-1] if d['source']==latest['source']]
        result['latest']={'source':latest['source'],'prior_n':len(previous)}
        for side in SIDES:
            x=latest['events'][side]
            prior=[d['events'][side] for d in previous]
            result['latest'][side]=dict(p=x,delta_pp=100*(x-prior[-1]) if prior else None,
                percentile=100*mean((v<x)+.5*(v==x) for v in prior) if prior else None)
        out[' '.join((asset,version,h))] = result
    return out


def report(records):
    lines = []
    for key,r in evaluate(records).items():
        def show(s):
            p = r['paired'][s].get('background')
            return f"{p['card']:.5f}/{p['other']:.5f} ({p['n']})" if p else '—'
        line=f"{key} · L {show('long')} · S {show('short')}"
        def calibration(side):
            e=r['events'].get(side)
            return f"{e['expected']:.1%}→{e['observed']/e['n']:.1%} ({e['n']})" if e else '—'
        line+=f" · forecast→hit L {calibration('long')} S {calibration('short')}"
        last=r['latest']
        if last['prior_n']:
            line+=' · Δ pp L/S '+ '/'.join(f"{last[s]['delta_pp']:+.2f}" for s in SIDES)
            line+=' · rank '+ '/'.join(f"{last[s]['percentile']:.0f}" for s in SIDES)+f" ({last['prior_n']})"
        if key.endswith((' 2h',' 4h',' 6h')):
            cells=[]
            for name,c in r['by_regime'].items():
                x=c.get('short')
                if x:
                    cells.append(f"{name} {x['bias_pp']:+.1f} ({x['n']})")
            if cells:
                line+=' · S forecast minus hit pp '+', '.join(cells)
        lines.append(line)
        paired = []
        for side in SIDES:
            models = r['paired'][side]
            if 'regime527' in models:
                a,b = models['global527'],models['regime527']
                paired.append(f"{side[0].upper()} {a['card']:.5f}/{a['other']:.5f}/{b['other']:.5f} ({a['n']})")
        if paired:
            lines.append('5.27 shadow · Brier card/global/regime · '+' · '.join(paired))
        for tag,values in r.get('segments527',{}).items():
            cell=' · '.join(f'{s[0].upper()} {delta:+.5f} ({n})' for s,(n,delta) in values.items())
            lines.append(f'6h {tag} · Brier shadow minus card · {cell}')
    return ['5.26 · Brier card/background (paired n) · spaced by horizon',*lines] if lines else []

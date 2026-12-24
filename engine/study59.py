"""Paired shadow forecasts. No changes to the production sample, grades or UI."""
from statistics import median
from math import isfinite

M = 60000
SPAN = 360*M
GROUPS = {'momentum':(0,1,2,3,4), 'range':(5,6,7), 'perp':(8,9),
          'spot':(10,), 'OI':(11,)}
NAMES = ('5m','15m','60m','240m','hour','range1h','high6h','low6h',
         'perp15','perp60','spot15','oi1h')


def sample(ranked):
    selected = []
    for _, neg in sorted(ranked):
        i = -neg
        if all(abs(i-k)>=360 for k in selected):
            selected.append(i)
        if len(selected)==40:
            break
    return selected


def predict(data, f, trace=None):
    from audit5102 import skip,invalid
    from perspective55 import features, extras, path, pullback_case
    if not f or not f.get('samples') or f.get('minute_proxy') or f.get('delayed'):
        return skip(trace,'study',invalid(f))
    rows, spot, oi = data
    n=len(rows)
    cut=f['cut']
    if not 0<=cut-f['stamp']<=15000 or not rows or rows[-1][0]+M!=cut//M*M:
        return skip(trace,'study','invalid quote or history boundary')
    if any(b[0]-a[0]!=M for a,b in zip(rows,rows[1:])):
        return skip(trace,'study','history gap')
    def vector(i,price):
        return features(rows,i,price)+extras(rows[i-1][0]+M,spot or {},oi or {})
    x=vector(n,f['price'])
    pool=[(i,vector(i,rows[i-1][4])) for i in range(n-360,359,-60)]
    scales={}
    for j,v in enumerate(x):
        if v is None:continue
        values=[z[j] for _,z in pool if z[j] is not None]
        if len(values)<max(20,.9*len(pool)):continue
        med=median(values)
        mad=median(abs(a-med) for a in values)
        if mad>1e-9:scales[j]=mad
    if len(scales)<5:
        return skip(trace,'study','fewer than 5 usable features')
    # Freeze the eligible pool even when removing one group.
    distances={i:{j:abs(z[j]-x[j])/scales[j] for j in scales}
               for i,z in pool if all(z[j] is not None for j in scales)}
    def select(cols):
        return sample((sum(d[j] for j in cols)/len(cols),-i) for i,d in distances.items())
    original=select(scales)
    if [rows[i][0] for i in original]!=f['starts']:
        raise ValueError('Production sample mismatch')
    groups={name:[j for j in js if j in scales] for name,js in GROUPS.items() if any(j in scales for j in js)}
    runs={'base':original,'history':list(range(n-360,359,-360))}
    for name,js in groups.items():
        keep=[j for j in scales if j not in js]
        if keep:runs['no '+name]=select(keep)
    # Equal weight per available group. Align perp15 with closed 5m spot bars.
    # Recompute the scale for the aligned feature from past windows only.
    def sync(i):
        end=rows[i-1][0]+M
        k=i-(end//M)%5
        w=rows[k-15:k]
        q=sum(b[6] for b in w)
        return 100*(2*sum(b[7] for b in w)/q-1) if q else None
    aligned='spot' in groups and 8 in scales
    merged={i:d.copy() for i,d in distances.items()}
    if aligned:
        vals={i:sync(i) for i in merged}
        now=sync(n)
        if now is None or None in vals.values():
            merged={}
        else:
            med=median(vals.values())
            mad=median(abs(v-med) for v in vals.values())
            if mad<=1e-9:merged={}
            else:
                for i,d in merged.items():d[8]=abs(vals[i]-now)/mad
    runs['combined']=sample((sum(sum(d[j] for j in js)/len(js) for js in groups.values())/len(groups),-i)
                            for i,d in merged.items())
    outcomes={}
    def outcome(i):
        if i not in outcomes:
            bars=rows[i:i+360]
            price=rows[i-1][4]
            v=path(bars,price)
            codes=[pullback_case(bars,price,s) for s in ('long','short')]
            outcomes[i]=[int(bool(v['long_minute'])),int(bool(v['short_minute'])),
                         None if v['direction']=='flat' else int(v['direction']=='long'),
                         *[None if c=='unknown' else int(c=='target') for c in codes]]
        return outcomes[i]
    predictions={}
    for name,indices in runs.items():
        if len(indices)<20:continue
        scores=[]
        for col in zip(*(outcome(i) for i in indices)):
            valid=[k for k in col if k is not None]
            scores.append(sum(valid)/len(valid) if len(valid)>=20 else None)
        predictions[name]=dict(n=len(indices),scores=scores)
    for k,side in enumerate(('long','short')):
        if abs(predictions['base']['scores'][k]*100-f[side]['pct'])>1e-8:
            raise ValueError('Production frequency mismatch')
    return dict(inputs=[NAMES[j] for j in scales],aligned=aligned,models=predictions)


def outcome6(actual):
    codes=actual.get('horizons',{}).get('6',{})
    result=[int(bool(actual['long_minute'])),int(bool(actual['short_minute'])),
            None if actual['direction']=='flat' else int(actual['direction']=='long')]
    for side in ('long','short'):
        order=codes.get(side,{}).get('order')
        result.append(None if order in (None,'unknown') else int(order=='target'))
    return result


def score(records):
    # Earliest eligible request per asset, then at least six hours apart.
    out={}
    until={}
    for asset,t,study,actual in sorted(records,key=lambda v:(v[0],v[1])):
        if t<until.get(asset,0):continue
        models=study['models']
        truth=outcome6(actual)
        for name,row in models.items():
            group=out.setdefault(asset,{}).setdefault(name,[[0,0.,0.] for _ in truth])
            for cell,y,p,q in zip(group,truth,row['scores'],models['base']['scores']):
                if y is None or p is None or q is None:continue
                if not all(isfinite(x) and 0<=x<=1 for x in (p,q)):raise ValueError('Invalid frequency')
                cell[0]+=1
                cell[1]+=(p-y)**2
                cell[2]+=(q-y)**2
        until[asset]=t+SPAN
    return out


def lines(report):
    for asset,groups in sorted(report.items()):
        yield asset+' 5.9 · non-overlapping 6h windows'
        yield 'Brier · LONG / SHORT / up close / LONG first* / SHORT first*'
        yield '* Target before 0.50% pullback. Unclear order excluded.'
        for name,cells in groups.items():
            def fmt(cell):
                n,total,base=cell
                if not n:return '–'
                return (f'{total/n:.3f}' if name=='base' else f'{(total-base)/n:+.3f}')+f'({n})'
            yield name+' · '+' / '.join(map(fmt,cells))
        yield 'Base = 5.8. Other rows show changes vs base on matched cases (n). Negative is better.'

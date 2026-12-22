"""Six-hour directional disagreements. No weight changes or access to test labels."""
import json
import math
from collections import Counter
from flow_study import BASE, F, S, O, FIT_SHARE, features, history, compare, save

P = 'log_return_6_pct'
Q = 'quote_imbalance_6'
TRIALS_49 = {
    'price_perp': (BASE+F, ('against_perp',)),
    'price_flows': (BASE+F+S, ('against_perp','against_spot','cross_market')),
    'divergence_with_oi': (BASE+F+S+O, ('against_perp','against_spot','cross_market',
                                         'spot_gap_oi','perp_gap_oi')),
}


def sign(x):
    if x is None or not math.isfinite(x):
        return None
    return int(x>0)-int(x<0)


def classify(price, spot, perp, oi):
    p,s,f,o = map(sign, (price,spot,perp,oi))
    state = 'unavailable'
    if p and s and f:
        state = ('aligned' if p==s==f else 'both_against' if s==f else
                 'spot_against' if p!=s else 'perp_against')
    elif None not in (p,s,f):
        state = 'zero_component'
    return dict(price=p,spot=s,perp=f,oi=o,state=state,scoring_allowed=False)


def enrich(x):
    r = classify(x[P],x.get('spot'),x[Q],x.get('oi'))
    p,s,f,o = (r[k] for k in ('price','spot','perp','oi'))
    for name,d in [('perp',f),('spot',s)]:
        if p and d:
            x['against_'+name] = int(p!=d)
            if o is not None:
                x[name+'_gap_oi'] = o*int(p!=d)
    if s and f:
        x['cross_market'] = int(s!=f)


def groups(rows, spot, oi):
    counts = {}
    observations = []
    for r in rows:
        x = features(r,spot,oi)
        c = classify(x[P],x.get('spot'),x[Q],x.get('oi'))
        name = {1:'up',-1:'down',0:'flat',None:'unknown'}
        prefix = name[c['price']]+'/'+c['state']
        keys = ['all',prefix,prefix+'/oi_'+name[c['oi']]]
        outcome = ('neither','short_only','long_only','both')[2*int(r.hits[0])+int(r.hits[1])]
        for k in keys:
            counts.setdefault(k,Counter())[outcome]+=1
        observations.append(dict(decision_ms=r.decision,price_log_pct=x[P],
            spot_imbalance=x.get('spot'),perp_imbalance=x[Q],oi_log=x.get('oi'),
            group=keys[-1],outcome=outcome))
    result = {}
    for k,values in counts.items():
        n=sum(values.values())
        result[k] = dict(n=n,joint={v:values[v] for v in ('long_only','short_only','both','neither')},
                         long_hits=values['long_only']+values['both'],
                         short_hits=values['short_only']+values['both'])
    return result,observations


def run(root,rows,report,download=False,*,on_report=None):
    symbol=report['symbol']
    if [r.decision for r in rows]!=report['decision_times_ms'] or len(rows)!=report['windows']:
        raise ValueError('Schedule mismatch')
    warnings=[]
    spot,oi,issues=history(root/'flow_archives',symbol,report['decision_times_ms'],download,warnings)
    baseline=compare(rows,spot,oi)
    trials=compare(rows,spot,oi,trials=TRIALS_49,enrich=enrich)
    split=int(len(rows)*FIT_SHARE)
    groups_fit,first=groups(rows[:split],spot,oi)
    groups_eval,last=groups(rows[split:],spot,oi)
    out={k:report[k] for k in ('symbol','windows','target_price_pct','horizon_hours',
                                'dataset_sha256','reserved_test_rows','decision_times_ms')}
    out.update(version='4.9',scoring_allowed=False,split_index=split,oi_lag_minutes=5,
        outcome='target_hit_by_horizon',archive_issues=issues,oi_row_warnings=warnings,
        comparisons=baseline,divergences=trials,fit_groups=groups_fit,evaluation_groups=groups_eval,
        observations=first+last,missing_oi_ms=[v['decision_ms'] for v in first+last if v['oi_log'] is None],
        missing_spot_ms=[v['decision_ms'] for v in first+last if v['spot_imbalance'] is None])
    file=root/(symbol[:-4].lower()+'_divergence_49.json')
    save(file,json.dumps(out,indent=2,allow_nan=False).encode())
    print(f"{symbol} · 4.9 · {file.name} · пропуски Spot {len(out['missing_spot_ms'])}, OI {len(out['missing_oi_ms'])} · отклонено строк OI {len(warnings)}",flush=True)
    for name,t in trials.items():
        def describe(side):
            item=t[side]
            if item['status']!='computed':
                return 'мало данных'
            lo,hi=item['bootstrap_95_pct']
            return f"{item['mean_improvement']:+.4f} [{lo:+.4f}, {hi:+.4f}]"
        print(f"{name} · {t['fit']}/{t['evaluation']} · ΔBrier LONG {describe('long')} SHORT {describe('short')}",flush=True)
    if on_report:
        on_report(out)
    return dict(flow_study=baseline,divergences=trials)

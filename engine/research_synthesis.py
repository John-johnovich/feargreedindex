"""Validation evidence. Separate cohorts and outcomes, no live score changes."""
import json
import re
from quality_413 import audit, require, close, SIDES
from flow_study import save

CORE=('speed_412','sessions_411','quality_413')
EXTRA=('divergence_49','level_flow_410')


def check_parts(q):
    s=q['stability']
    phases=s['phases']
    halves=s['halves']
    require(sorted(x['offset_utc'] for x in phases)==list(range(12))
            and len(halves)==2 and s['full_phase_coverage'] and s['scoring_allowed'] is False,'parts')
    for parts in (phases,halves):
        require(all(type(x['n']) is int and x['n']>0 for x in parts)
                and sum(x['n'] for x in parts)==q['checks']['windows'],'sizes')
        for h,r in q['rates'].items():
            for side in SIDES:
                hits=0
                rates=[p['rates'][h][side] for p in parts]
                for rate,p in zip(rates,parts):
                    raw=rate*p['n']/100
                    require(0<=rate<=100 and close(raw,round(raw)),'fractional hits')
                    hits+=round(raw)
                require(hits==r[side]['hits'],'hit totals')
                v=s['variation'][h][side]
                expected=({'min_phase_pct':min(rates),'max_phase_pct':max(rates),
                           'phase_span_pp':max(rates)-min(rates)} if parts is phases
                          else {'second_minus_first_pp':rates[1]-rates[0]})
                require(all(close(v[k],x) for k,x in expected.items()),'variation')


def comparison(m,main=False):
    base,plus,delta,interval=(('brier_train_frequency','brier_model','improvement','weekly_interval_95')
                              if main else ('brier_base','brier_plus','mean_improvement','bootstrap_95_pct'))
    require(all(0<=m[k]<=1 for k in (base,plus)) and close(m[base]-m[plus],m[delta]),'Brier')
    lo,hi=m[interval]
    require(-1<=lo<=hi<=1,'interval')
    if main:
        halves=m['half_improvements']
        require(len(halves)==2 and all(-1<=x<=1 for x in halves),'half scores')
        other=min(halves)>0 and not m['sparse']
    else:
        require(0<=m['brier_constant_fit']<=1,'constant')
        other=m[plus]<m['brier_constant_fit']
    return dict(delta=m[delta],base=m[base],model=m[plus],relative_error_reduction_pct=(100*m[delta]/m[base] if m[base] else None),interval_95=[lo,hi],positive_checks=bool(lo>0 and m[delta]>0 and other))


def extras(d):
    trials={}
    for group in ('comparisons','divergences'):
        for name,t in d.get(group,{}).items():
            row=dict(n=t['evaluation'],added=t['added'],controls=t['controls'])
            for side in SIDES:
                m=t[side]
                if m['status']=='computed':
                    require(0<=m['eval_hits']<=row['n']<=d['windows'],'trial size')
                    row[side]=comparison(m)
            trials[name]=row
    require(bool(trials),'empty trials')
    return dict(windows=d['windows'],coverage=d.get('coverage'),trials=trials)


def build(asset,docs):
    speed,sessions,q=(docs[k] for k in CORE)
    sha=speed['dataset_sha256']
    require(asset in ('BTC','ETH') and re.fullmatch('[a-f0-9]{64}',sha),'dataset')
    def verify(d):
        require(d['symbol']==asset+'USDT' and d['dataset_sha256']==sha and
                d['scoring_allowed'] is False,'identity')
        if d is not q:
            require(close(float(d['target_price_pct']),1.09) and d['horizon_hours']==
                    ([2,4,6,12] if d is speed else 6),'target')
    for key in CORE:
        verify(docs[key])
    checks=audit(speed,sessions)
    require(q['previous_reports']==dict(sessions_411='consistent',speed_412='consistent') and checks['full_clock'] and q['status']=='checked' and not q['issues']
            and q['rates']==speed['overall']['horizons'] and q['excluded']==speed['excluded_validation']
            and q['checks']['windows']==checks['windows'] and not sessions['skipped_ms']
            and sessions['model']=='fixed_train_50_analogs' and sessions['status']=='computed'
            and close(speed['leverage'],10),'coverage')
    check_parts(q)
    all_rows=sessions['overall']
    sides={}
    for side in SIDES:
        m=all_rows[side]
        require(m['hits']==all_rows['joint']['both']+all_rows['joint'][side+'_only']
                and close(m['frequency_pct'],100*m['hits']/all_rows['windows']),'session totals')
        sides[side]=dict(model=comparison(m,True),halves=m['half_improvements'],
                         halves_frequency_pct=[p['rates']['6'][side] for p in q['stability']['halves']],
                         timing={h:x[side] for h,x in q['rates'].items()},
                         stability_6h=q['stability']['variation']['6'][side])
    result=dict(version='4.14',status='checked',symbol=asset+'USDT',dataset_sha256=sha,
                scoring_allowed=False,checks=checks,model_windows=all_rows['windows'],
                timing_windows=checks['windows'],target_price_pct=1.09,horizon_hours=6,
                sides=sides,context={},issues=[],joint_6h=all_rows['joint'],
                limitations=['overlapping_windows','fixed_train_baseline','exploratory_multiple_tests',
                             'no_combination_of_scores','no_execution_costs'])
    for key in EXTRA:
        try:
            d=docs[key]
            verify(d)
            result['context'][key]=extras(d)
        except (ValueError,KeyError,TypeError,AttributeError,ArithmeticError,IndexError):
            result['issues'].append(key+'_unverified')
            result['status']='partial'
    return result


def run(root,asset):
    docs={}
    for key in CORE+EXTRA:
        try:
            docs[key]=json.loads((root/f'{asset.lower()}_{key}.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            continue
    try:
        result=build(asset,docs)
    except (ValueError,KeyError,TypeError,AttributeError,ArithmeticError,IndexError) as e:
        result=dict(version='4.14',status='review',symbol=asset+'USDT',scoring_allowed=False,issues=[str(e)])
    file=root/f'{asset.lower()}_synthesis_414.json'
    save(file,json.dumps(result,indent=2,allow_nan=False).encode())
    print(asset,'·',result['status'],'·',file.name,*result['issues'],flush=True)
    return result


def snapshot(result,study):
    a=result['research']
    if not study or a.get('status')!='computed':
        return None
    target=a['target']
    if (study['symbol']!=result['asset']+'USDT' or study['status'] not in ('checked','partial')
            or study['scoring_allowed'] is not False or target['horizon_bars']!=6
            or target.get('stop_price_pct') is not None or not close(target['target_price_pct'],1.09)):
        return None
    n=a['analog_count']
    speed=(result.get('target_speed') or {}).get('analogs')
    risk=result.get('path_risk')
    out=dict(n=n,scoring_allowed=False,sides={},validation_windows=study['timing_windows'])
    for side in SIDES:
        x=a['sides'][side]
        row=dict(hits=x['hits'],baseline_pct=x['baseline_pct'],
                 validation_halves_pct=study['sides'][side]['halves_frequency_pct'])
        if speed:
            require(speed['windows']==n and speed['horizons']['6'][side]['hits']==x['hits'],'speed')
            row['by_2h']=speed['horizons']['2'][side]['hits']
        if risk:
            require(risk['analog_count']==n and close(risk['threshold_price_pct'],1.09),'paths')
            b=risk['sides'][side]['target_before_adverse']
            require(0<=b['lower_count']<=b['upper_count']<=x['hits'],'bounds')
            row['first_range']=[b['lower_count'],b['upper_count']]
        out['sides'][side]=row
    return out

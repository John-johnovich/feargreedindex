"""4.15. Validation replay only. Neither the dashboard nor stored labels are modified."""
from bisect import bisect_right
from datetime import datetime,timezone
from statistics import fmean
from pathlib import Path
import json
import math
from session_research import Replay,interval,H,SIDES,read_dataset,identity,digest
from historical_outcomes import OutcomeConfig
from flow_study import save

DAYS=(7,30,90,180)
VERSION='4.15.0'


def diagnostic(s):
    """Best constant fitted AFTER validation, intentionally unavailable for forecasting."""
    n=s['model_windows']
    j=s['joint_6h']
    if n<=0 or sum(j.values())!=n or any(type(v)!=int or v<0 for v in j.values()):
        raise ValueError('Bad outcome counts')
    result={}
    for side in SIDES:
        p=(j[side+'_only']+j['both'])/n
        err=p*(1-p)
        m=s['sides'][side]['model']
        if not 0<=m['model']<=1 or not math.isclose(m['base']-m['model'],m['delta'],abs_tol=1e-10):
            raise ValueError('Bad Brier scores')
        result[side]=dict(frequency_pct=100*p,brier_posthoc=err,brier_fixed=m['model'],
                          relative_reduction_pct=100*(1-m['model']/err) if err else None)
    return result


class History:
    """Prefix sums over validation forecasts, queried by outcome availability."""
    def __init__(self):
        self.times=[]
        self.totals=[(0,0,0.,0.)]

    def add(self,t,hits,p):
        if self.times and t<=self.times[-1]:
            raise ValueError('Out of order')
        if len(hits)!=2 or len(p)!=2 or any(type(y)!=bool for y in hits) or not all(0<=v<=1 for v in p):
            raise ValueError('Invalid outcomes or predictions')
        self.times.append(t)
        self.totals.append(tuple(a+b for a,b in zip(self.totals[-1],(*hits,*p))))

    def predict(self,t,p,days):
        # The rightmost eligible row closed by t. All other labels remain invisible.
        end=bisect_right(self.times,t)
        start=bisect_right(self.times,t-days*24*H)
        n=end-start
        if n!=days*24:
            return None
        avg=[(a-b)/n for a,b in zip(self.totals[end],self.totals[start])]
        correction=tuple(max(0.,min(1.,p[i]+avg[i]-avg[2+i])) for i in range(2))
        return tuple(avg[:2]),correction


def paired(records,base,challenger,side):
    differences=[]
    left=[]
    right=[]
    phases=[[] for _ in range(6)]
    mid=(records[0][0]+records[-1][0])//2
    halves=[[],[]]
    for t,week,hits,models in records:
        y=hits[side]
        a=(models[base][side]-y)**2
        b=(models[challenger][side]-y)**2
        left.append(a)
        right.append(b)
        differences.append((week,a-b))
        phases[(t//H)%6].append(a-b)
        halves[int(t>=mid)].append(a-b)
    avg=lambda v:fmean(v) if v else None
    old,new=fmean(left),fmean(right)
    return dict(reference=base,candidate=challenger,brier_reference=old,brier_candidate=new,
                delta=old-new,relative_reduction_pct=100*(1-new/old) if old else None,
                weekly_interval_95=interval(differences),half_deltas=list(map(avg,halves)),
                nonoverlap_deltas_by_utc_offset=list(map(avg,phases)))


def evaluate(rows):
    # rows are (decision_ms, maturity_ms, hits, fixed forecast, train frequency)
    h=History()
    common=[]
    full=[]
    counts={d:0 for d in DAYS}
    for t,m,hits,p,base in rows:
        if t%H or m!=t+6*H:
            raise ValueError('Wrong clock')
        models={'fixed':p,'train':base}
        for d in DAYS:
            variants=h.predict(t,p,d)
            if variants is not None:
                counts[d]+=1
                models[f'rate_{d}'],models[f'adjusted_{d}']=variants
        record=(t,datetime.fromtimestamp(t/1000,timezone.utc).strftime('%G-W%V'),hits,models)
        full.append(record)
        if len(models)==2+2*len(DAYS):
            common.append(record)
        h.add(m,hits,p)
    if not full:
        raise ValueError('No usable validation rows')
    result=dict(available_by_days=counts,validation_predictions=len(full),matched=len(common),
                excluded_warmup_or_gap=len(full)-len(common),sides={},
                status='computed' if common else 'insufficient_history')
    if common:
        result.update(first_ms=common[0][0],last_ms=common[-1][0],
                      weeks=len({x[1] for x in common}))
    for i,side in enumerate(SIDES):
        def compare(data,a,b):
            return paired(data,a,b,i)
        report=dict(full_validation=compare(full,'train','fixed'))
        result['sides'][side]=report
        if not common:
            continue
        report['matched_fixed']=compare(common,'train','fixed')
        report['windows']={}
        for d in DAYS:
            rate,adj=f'rate_{d}',f'adjusted_{d}'
            report['windows'][str(d)]=dict(rate_vs_fixed=compare(common,'fixed',rate),
                adjusted_vs_fixed=compare(common,'fixed',adj),adjusted_vs_rate=compare(common,rate,adj))
    return result


def study(path,asset,sha,progress=None):
    (key,cfg),train,valid,reserved=read_dataset(path)
    if key!=identity(asset,'1h') or cfg!=OutcomeConfig(6):
        raise ValueError('Expected BTC or ETH perpetual, 1H, 6H horizon, 10.9% at 10x, no stop')
    engine=Replay(train)
    eligible=[r for r in valid if r.start>=engine.idx.last_maturity]
    def rows():
        for j,r in enumerate(eligible,1):
            forecast=engine.forecast(r)
            if progress and (j%1000==0 or j==len(eligible)):
                progress(j,len(eligible))
            if forecast is not None:
                p,base,_=forecast
                yield r.decision,r.maturity,r.hits,p,base
    result=evaluate(rows())
    if digest(path)!=sha:
        raise ValueError('Dataset changed during evaluation')
    result.update(version=VERSION,symbol=key[2],dataset_sha256=sha,scoring_allowed=False,
                  target_price_pct=1.09,horizon_hours=6,train_rows=len(train),reserved_test_rows=reserved,
                  validation_rows=len(valid),embargo=len(valid)-len(eligible),
                  skipped=len(eligible)-result['validation_predictions'],
                  method='frozen_analogs_plus_trailing_mean_error_clipped_0_1',
                  limitations=['validation_only','overlapping_hourly_outcomes','multiple_comparisons',
                               'no_costs_or_stops','no_live_weight_changes'])
    return result


def crosscheck(root,asset,result):
    file=root/f'{asset.lower()}_synthesis_414.json'
    if not file.exists():
        return 'missing_414'
    s=json.loads(file.read_text(encoding='utf-8'))
    if (s.get('dataset_sha256')!=result['dataset_sha256'] or s.get('symbol')!=result['symbol']
        or s.get('status') not in ('checked','partial') or s.get('scoring_allowed') is not False
        or s.get('model_windows')!=result['validation_predictions']):
        return 'different_414'
    diag=diagnostic(s)
    for side in SIDES:
        m=result['sides'][side]['full_validation']
        old=s['sides'][side]['model']
        for a,b in [('base','brier_reference'),('model','brier_candidate')]:
            if not math.isclose(old[a],m[b],abs_tol=1e-10):
                return 'replay_mismatch'
    result['posthoc_diagnostic_only']=diag
    return 'consistent'


def run(root,asset,path,rebuild=False):
    output=root/f'{asset.lower()}_adaptive_415.json'
    sha=digest(path)
    try:
        data=json.loads(output.read_text(encoding='utf-8'))
        if (rebuild or data['version']!=VERSION or data['dataset_sha256']!=sha
            or data['symbol']!=asset+'USDT' or data['status']!='computed'
            or data['scoring_allowed'] is not False):
            data=None
    except (ValueError,OSError,KeyError,TypeError):
        data=None
    if data is None:
        data=study(path,asset,sha,lambda n,total:print(f'{asset} · {n}/{total}',flush=True))
    data.pop('posthoc_diagnostic_only',None)
    try:
        data['check_414']=crosscheck(root,asset,data)
    except (KeyError,TypeError,ValueError,ArithmeticError,OSError,AttributeError):
        data['check_414']='invalid_414'
    if data['check_414'] not in ('consistent','missing_414'):
        data['status']='review'
    save(output,json.dumps(data,indent=2,allow_nan=False).encode())
    print(asset,data['status'],data['check_414'],data['matched'],output.name,flush=True)
    if data['status']=='computed':
        for side in SIDES:
            print(asset,side.upper(),'· ΔBrier vs fixed ·',*(f"{k}d {v['adjusted_vs_fixed']['delta']:+.5f}"
                for k,v in data['sides'][side]['windows'].items()),flush=True)
    return data

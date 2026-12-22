"""Train-only regime boundaries, frozen historical analogs, validation only."""
import json
import math
from datetime import datetime, timezone
from statistics import quantiles, fmean
from behavioral_features import FEATURE_NAMES
from adaptive_research import Replay, read_dataset, digest, identity, OutcomeConfig, SIDES, interval, save

KEYS=('log_return_24_pct','return_std_24_pct','log_return_6_pct')
INDEX=tuple(FEATURE_NAMES.index(k) for k in KEYS)


def features(row):
    return dict(zip(KEYS,(row.values[i] for i in INDEX)))


def fit(train):
    if any(r.split!='train' for r in train):
        raise ValueError('Only train allowed')
    limits=[]
    for idx,q in zip(INDEX,(33,80,90)):
        values=[abs(r.values[idx]) for r in train if r.values[idx] is not None]
        if len(values)<100:
            raise ValueError('Insufficient train')
        limits.append(quantiles(values,n=100,method='inclusive')[q-1])
    return limits


def classify(f,limits):
    if not limits or not f or not all(type(f.get(k)) in (float,int) and math.isfinite(f[k]) for k in KEYS):
        return []
    r,v,j=(f[k] for k in KEYS)
    labels=['range' if abs(r)<=limits[0] else 'up' if r>0 else 'down']
    if v>limits[1]:
        labels.append('high_volatility')
    if abs(j)>limits[2]:
        labels.append('impulse_up' if j>0 else 'impulse_down')
    return labels


def study(path,asset,progress=None):
    sha=digest(path)
    (key,cfg),train,valid,test=read_dataset(path)
    if key!=identity(asset,'1h') or cfg!=OutcomeConfig(6):
        raise ValueError('Unexpected dataset or target')
    limits=fit(train)
    groups={k:[] for k in ('all','up','down','range','high_volatility','impulse_up','impulse_down','unknown')}
    refs={k:[] for k in groups}
    for row in train:
        for k in ['all']+(classify(features(row),limits) or ['unknown']):
            refs[k].append(row.hits)
    engine=Replay(train)
    skipped=0
    for i,r in enumerate(valid):
        if r.start<engine.idx.last_maturity:
            continue
        est=engine.forecast(r)
        if progress and i%1000==0:
            progress(i,len(valid))
        if est is None:
            skipped+=1
            continue
        p,b,_=est
        week=datetime.fromtimestamp(r.decision/1000,timezone.utc).strftime('%G-W%V')
        for k in ['all']+(classify(features(r),limits) or ['unknown']):
            groups[k].append((week,r.hits,p,b))
    if not groups['all'] or digest(path)!=sha:
        raise ValueError('No predictions or file changed')
    out={}
    for k,rows in groups.items():
        d=out[k]=dict(n=len(rows),train_n=len(refs[k]),weeks=len({r[0] for r in rows}))
        if not rows or not refs[k]:
            continue
        for i,side in enumerate(SIDES):
            prior=fmean(y[i] for y in refs[k])
            losses=[(w,(p[i]-y[i])**2,(prior-y[i])**2,(base[i]-y[i])**2)
                    for w,y,p,base in rows]
            model=fmean(x[1] for x in losses)
            hits=sum(r[1][i] for r in rows)
            sparse=min(hits,len(rows)-hits)<5 or d['weeks']<12
            d[side]=dict(hits=hits,frequency_pct=100*hits/len(rows),model_brier=model,
                    fixed_train_brier=fmean(x[3] for x in losses),regime_train_rate=prior,
                    delta_vs_regime=fmean(x[2] for x in losses)-model,sparse=sparse,
                    weekly_interval_95=None if sparse else interval([(w,b-a) for w,a,b,_ in losses]))
    return dict(version='4.16',symbol=key[2],dataset_sha256=sha,thresholds=limits,
                groups=out,reserved_test_rows=test,skipped=skipped,scoring_allowed=False,
                warnings=['overlapping_hours_and_flags','exploratory_multiple_tests','target_touch_not_close_direction'])


def run(root,path,asset):
    result=study(path,asset,lambda i,n:print(asset,i,'/',n,flush=True))
    prev=root/f'{asset.lower()}_adaptive_415.json'
    if prev.exists():
        old=json.loads(prev.read_text(encoding='utf-8'))
        g=result['groups']['all']
        if (old['dataset_sha256']!=result['dataset_sha256'] or old['symbol']!=result['symbol']
            or old['validation_predictions']!=g['n'] or old['status']!='computed'
            or any(not math.isclose(g[k]['model_brier'],old['sides'][k]['full_validation']['brier_candidate'],
                                    abs_tol=1e-10) for k in SIDES)):
            raise ValueError('Mismatch with 4.15')
    result['check_415']='consistent' if prev.exists() else 'missing'
    output=root/f'{asset.lower()}_regimes_416.json'
    save(output,json.dumps(result,indent=2,allow_nan=False).encode())
    print(asset,output.name,result['check_415'],flush=True)

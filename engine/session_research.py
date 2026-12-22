"""4.11. Hourly replay of the frozen 50-analog model, validation only."""
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from functools import lru_cache
from heapq import nsmallest
import json
import math
from pathlib import Path
from random import Random
from statistics import fmean
from zoneinfo import ZoneInfo

from analog_calibration import digest
from flow_study import save
from historical_analogs import AnalogIndex, read_dataset, nonoverlap
from historical_data import identity

VERSION='4.11.0'
H=3600000
DAYS=('Mon','Tue','Wed','Thu','Fri','Sat','Sun')
CENTRES={'Tokyo':(9,17),'London':(8,16),'New_York':(9,17)}
SIDES=('long','short')


@lru_cache(maxsize=3)
def zone(city):
    if city not in CENTRES:
        raise ValueError('Unknown centre')
    with (Path(__file__).parent/'fg_timezones'/city).open('rb') as f:
        return ZoneInfo.from_file(f,key=city)


def tags(t):
    if t.tzinfo is None:
        raise ValueError('Expected UTC instant')
    t=t.astimezone(timezone.utc)
    active=[]
    for city,(begin,end) in CENTRES.items():
        local=t.astimezone(zone(city))
        if local.weekday()<5 and begin<=local.hour<end:
            active.append(city)
    return {'hour_utc':f'{t.hour:02d}', 'weekday_utc':DAYS[t.weekday()],
            'week_part':'weekend' if t.weekday()>=5 else 'weekday',
            'session':'+'.join(active) or 'outside'}


class Replay:
    """Same distances, ordering and greedy disjoint selection as AnalogIndex."""
    def __init__(self,train):
        self.idx=AnalogIndex(train)
        self.priors={}

    def forecast(self,row):
        if row.split!='validation' or row.start<self.idx.last_maturity:
            raise ValueError('Outside validation or overlap with train')
        mask=tuple(i for i in self.idx.scaler if row.values[i] is not None)
        if len(mask)<12:
            return None
        coeff,ref=self.idx.vectors(mask)
        if len(ref)<20:
            return None
        if mask not in self.priors:
            self.priors[mask]=tuple(fmean(r.hits[i] for r,_ in ref) for i in range(2))
        q=tuple((row.values[i]-mean)*scale for i,mean,scale in coeff)
        # Reference is in strict decision order, so positions break distance ties.
        dist=[math.dist(q,v) for _,v in ref]
        size=min(160,len(ref))
        while True:
            top=nsmallest(size,range(len(ref)),key=dist.__getitem__)
            chosen=nonoverlap(((dist[j],ref[j][0]) for j in top),50)
            if len(chosen)==50 or size==len(ref):
                break
            size=min(len(ref),size*2)
        if len(chosen)<20:
            return None
        return (tuple(fmean(r.hits[i] for _,r in chosen) for i in range(2)),
                self.priors[mask],len(chosen))


def interval(pairs):
    # Resample whole UTC weeks. Results are exploratory, not independent hourly trials.
    buckets=defaultdict(list)
    for week,delta in pairs:
        buckets[week].append(delta)
    if len(buckets)<12:
        return None
    totals=[(sum(v),len(v)) for v in buckets.values()]
    rng=Random(411)
    estimates=[]
    for _ in range(1000):
        sample=rng.choices(totals,k=len(totals))
        estimates.append(sum(s for s,n in sample)/sum(n for s,n in sample))
    estimates.sort()
    return [estimates[24],estimates[974]]


def stats(rows,mid):
    out={'windows':len(rows),'weeks':len({r['week'] for r in rows}),
         'joint':dict(Counter(r['joint'] for r in rows))}
    for i,key in enumerate(SIDES):
        data=[]
        for r in rows:
            y=r['hits'][i]
            a=(r['prediction'][i]-y)**2
            b=(r['baseline'][i]-y)**2
            data.append((r['week'],b-a,a,b,y,r['decision_ms']))
        hits=sum(v[4] for v in data)
        halves=[[v[1] for v in data if (v[5]<mid)==early] for early in (True,False)]
        enough=out['weeks']>=12 and min(hits,len(rows)-hits)>=5
        out[key]=dict(hits=hits,frequency_pct=100*hits/len(rows),
            brier_model=fmean(v[2] for v in data),brier_train_frequency=fmean(v[3] for v in data),
            improvement=fmean(v[1] for v in data),
            weekly_interval_95=interval([(v[0],v[1]) for v in data]) if enough else None,
            half_improvements=[fmean(h) if h else None for h in halves],
            sparse=not enough)
    return out


def aggregate(rows,mid):
    if not rows:
        return {}
    groups=defaultdict(lambda:defaultdict(list))
    for r in rows:
        for dimension,value in r['tags'].items():
            groups[dimension][value].append(r)
    return {'overall':stats(rows,mid),'groups':{
        dim:{k:stats(v,mid) for k,v in sorted(parts.items())}
        for dim,parts in groups.items()}}


def study(path,asset,progress=None):
    sha=digest(path)
    (key,cfg),train,valid,reserved=read_dataset(path)
    if key!=identity(asset,'1h'):
        raise ValueError('Instrument mismatch')
    engine=Replay(train)
    eligible=[r for r in valid if r.start>=engine.idx.last_maturity]
    if not eligible:
        raise ValueError('No validation after train embargo')
    mid=(eligible[0].decision+eligible[-1].decision)//2
    evidence=[]
    skipped=[]
    for j,row in enumerate(eligible,1):
        estimate=engine.forecast(row)
        if progress and (j%500==0 or j==len(eligible)):
            progress(j,len(eligible))
        if estimate is None:
            skipped.append(row.decision)
            continue
        p,b,n=estimate
        t=datetime.fromtimestamp(row.decision/1000,timezone.utc)
        evidence.append(dict(decision_ms=row.decision,week=(t.date()-timedelta(days=t.weekday())).isoformat(),
            tags=tags(t),hits=row.hits,prediction=p,baseline=b,neighbors=n,
            joint=('neither','short_only','long_only','both')[2*int(row.hits[0])+int(row.hits[1])]))
    out=aggregate(evidence,mid)
    if digest(path)!=sha:
        raise ValueError('Dataset changed during replay')
    out.update(version=VERSION,symbol=key[2],dataset_sha256=sha,scoring_allowed=False,
        status='computed' if evidence else 'no_usable_predictions',
        model='fixed_train_50_analogs',target_price_pct=float(cfg.target_price_pct),
        horizon_hours=cfg.horizon_bars,train_rows=len(train),reserved_test_rows=reserved,
        validation_rows=len(valid),embargo_excluded=len(valid)-len(eligible),
        skipped_ms=skipped,first_ms=eligible[0].decision,last_ms=eligible[-1].decision,mid_ms=mid,
        all_hours_covered=len(out.get('groups',{}).get('hour_utc',{}))==24,
        all_weekdays_covered=len(out.get('groups',{}).get('weekday_utc',{}))==7,
        sessions_local_hours={city:list(hours) for city,hours in CENTRES.items()},timezone_data='2026c',
        warnings=['overlapping_windows','weekday_activity_proxies_no_holidays',
                  'exploratory_multiple_comparisons','not_calibrated_probabilities'])
    return out


def run(path,asset,root,force=False):
    file=root/(asset.lower()+'_sessions_411.json')
    if file.is_file() and not force:
        try:
            d=json.loads(file.read_text(encoding='utf8'))
            if (d['version']==VERSION and d['symbol']==asset+'USDT' and
                    d['dataset_sha256']==digest(path) and d['status']=='computed' and
                    d['scoring_allowed'] is False and d['groups'] and d['overall']['windows']):
                return d
        except (ValueError,KeyError,TypeError,OSError):
            pass
    out=study(path,asset,lambda n,total:print(f'{asset} · 4.11 · {n}/{total}',flush=True))
    save(file,json.dumps(out,allow_nan=False,indent=2).encode())
    return out


def display(report,decision):
    if not report or report.get('status')!='computed' or not decision:
        return None
    t=datetime.fromisoformat(decision) if isinstance(decision,str) else decision
    return {dim:dict(label=label,stats=report['groups'].get(dim,{}).get(label))
            for dim,label in tags(t).items() if dim!='week_part'}

"""Matched first-passage study. No future candles from the reserved test period."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3

from analog_calibration import digest
from flow_study import save
from historical_analogs import read_dataset, timestamp
from historical_data import identity, ms, read_range
from historical_outcomes import validate_series
from session_research import H, SIDES, tags

HOURS=(2,4,6,12)
MAX=HOURS[-1]


def touches(bars,move):
    if len(bars)!=MAX or not 0<move<100:
        raise ValueError('Expected twelve complete candles and a valid move')
    anchor=bars[0].open
    delta=anchor*Decimal(str(move))/100
    upper,lower=anchor+delta,anchor-delta
    long=short=None
    for h,c in enumerate(bars,1):
        if long is None and c.high>=upper:
            long=h
        if short is None and c.low<=lower:
            short=h
        if long and short:
            break
    return long,short


def curve(pairs):
    n=len(pairs)
    if not n:
        return None
    out={'windows':n,'horizons':{},'first_hour_counts':{}}
    for i,side in enumerate(SIDES):
        counts=Counter(p[i] for p in pairs)
        out['first_hour_counts'][side]={**{str(h):counts[h] for h in range(1,MAX+1)},
                                       'not_by_12h':counts[None]}
    prev=[0,0]
    for h in HOURS:
        joint=Counter()
        for a,b in pairs:
            u=a is not None and a<=h
            d=b is not None and b<=h
            joint[('neither','short_only','long_only','both')[2*u+d]]+=1
        item={'joint':{k:joint[k] for k in ('long_only','short_only','both','neither')}}
        for i,side in enumerate(SIDES):
            hits=joint[side+'_only']+joint['both']
            item[side]=dict(hits=hits,frequency_pct=100*hits/n,new_hits=hits-prev[i],
                            additional_pct_of_pending=(100*(hits-prev[i])/(n-prev[i]) if n>prev[i] else None))
            prev[i]=hits
        out['horizons'][str(h)]=item
    return out


def collect(rows,prices,end,move,entry):
    observed={}
    excluded=Counter()
    for r in rows:
        t=r.decision
        if t+MAX*H>end:
            excluded['split_boundary']+=1
            continue
        bars=[prices.get(t+i*H) for i in range(MAX)]
        if any(c is None for c in bars):
            excluded['gap']+=1
            continue
        if bars[0].open!=entry[t]:
            raise ValueError('Entry mismatch at '+str(t))
        pair=touches(bars,move)
        if tuple(h is not None and h<=6 for h in pair)!=r.hits:
            raise ValueError('6H label mismatch at '+str(t))
        observed[t]=pair
    return observed,dict(excluded)


def study(path,db,asset,*,on_validation=None):
    fingerprint=digest(path)
    (key,cfg),train,validation,reserved=read_dataset(path)
    if key!=identity(asset,'1h') or cfg.horizon_bars!=6:
        raise ValueError('Expected 6H outcomes on hourly perpetual candles')
    entry={}
    with path.open(encoding='utf-8') as src:
        for line in src:
            r=json.loads(line)
            if r['split']=='test':
                break
            entry[timestamp(r['entry_open_utc'])]=Decimal(str(r['entry_price']))
    cutoff=max(r.maturity for r in train)
    last=max(r.maturity for r in validation)
    eligible=[r for r in validation if r.start>=cutoff]
    if not eligible:
        raise ValueError('No validation after train embargo')
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        candles=read_range(conn,key,train[0].decision,last)
    validate_series(candles,datetime.now(timezone.utc))
    if any((c.source,c.market,c.symbol,c.interval)!=key or ms(c.open_time)%H or
           ms(c.close_time)>=last for c in candles):
        raise ValueError('Wrong instrument or misaligned archive')
    prices={ms(c.open_time):c for c in candles}
    ref,ex_ref=collect(train,prices,cutoff,cfg.target_price_pct,entry)
    val,ex_val=collect(eligible,prices,last,cfg.target_price_pct,entry)
    if not val or digest(path)!=fingerprint:
        raise ValueError('No matched validation windows or dataset changed')
    groups={}
    for t,pair in val.items():
        stamp=datetime.fromtimestamp(t/1000,timezone.utc)
        for dim,name in tags(stamp).items():
            groups.setdefault(dim,{}).setdefault(name,[]).append(pair)
    # Fixed phase sensitivity sample: same decisions across horizons, no shared outcome bars.
    sparse=[]
    next_t=0
    for t,pair in val.items():
        if t>=next_t:
            sparse.append(pair)
            next_t=t+MAX*H
    report=dict(version='4.12',symbol=key[2],dataset_sha256=fingerprint,scoring_allowed=False,
        target_price_pct=float(cfg.target_price_pct),target_roi_pct=float(cfg.target_roi_pct),
        leverage=float(cfg.leverage),horizon_hours=HOURS,eligible_6h_windows=len(eligible),
        excluded_validation=ex_val,excluded_train=ex_ref,matched_train=len(ref),
        reserved_test_rows=reserved,first_ms=min(val),last_ms=max(val),
        overall=curve(list(val.values())),nonoverlap_check=curve(sparse),
        groups={dim:{k:curve(v) for k,v in sorted(parts.items())} for dim,parts in groups.items()},
        warnings=['overlapping_hourly_windows','first_touch_bar_not_exact_time','no_stop_or_costs',
                  'nonoverlap_check_fixed_phase','descriptive_not_forecast'])
    if on_validation is not None:
        on_validation(val,report)
    return report,ref


def run(path,asset,root):
    report,ref=study(path,root/'market_history.sqlite3',asset)
    out=root/(asset.lower()+'_speed_412.json')
    save(out,json.dumps(report,indent=2,allow_nan=False).encode())
    print(f"{asset} · {report['overall']['windows']} окон · {out.name}",flush=True)
    for h,x in report['overall']['horizons'].items():
        print(f"  {h}h · LONG {x['long']['frequency_pct']:.2f}% · SHORT {x['short']['frequency_pct']:.2f}%",flush=True)
    return report,ref


def snapshot(bundle,report):
    study,reference=bundle
    raw=report['research']['behavioral_analogs']
    target=raw['target']
    if (raw['status']!='computed' or float(target['target_price_pct'])!=study['target_price_pct']
            or target['horizon_bars']!=6):
        return None
    times=[timestamp(r['decision_utc']) for r in raw['neighbors']]
    if len(set(times))!=len(times) or len(times)!=raw['analog_count']:
        return None
    pairs=[reference[t] for t in times if t in reference]
    for row,t in zip(raw['neighbors'],times):
        if t in reference and tuple(h is not None and h<=6 for h in reference[t])!=(row['long'],row['short']):
            return None
    # The dashboard only compares like-for-like cohorts.
    return dict(history=study['overall'],analogs=curve(pairs) if len(pairs)==len(times) else None,
                target=study['target_price_pct'],scoring_allowed=False)

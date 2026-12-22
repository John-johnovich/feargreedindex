"""Join causal OHLCV features and independent LONG/SHORT outcomes offline."""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from behavioral_features import FEATURE_NAMES, WINDOW, build_features, write_jsonl
from historical_data import PERIODS, bounds, date_ms, gaps, identity, ms, read_range
from historical_outcomes import OutcomeConfig, evaluate
from market_data import UTC, json_value, utc_ms

VERSION = '0.1.0'
SPLITS = ('train', 'validation', 'test')


def split_bounds(start, end, step, validation_start=None, test_start=None):
    """Calendar-time split; defaults are experimental 70/15/15 percent."""
    bounds(start, end, step)
    if (validation_start is None) != (test_start is None):
        raise ValueError('Specify both split dates or neither')
    if validation_start is None:
        n = (end-start)//step
        validation_start = start + (70*n//100)*step
        test_start = start + (85*n//100)*step
    if not start < validation_start < test_start < end:
        raise ValueError('Three nonempty chronological periods required')
    for a,b in ((start,validation_start),(validation_start,test_start),(test_start,end)):
        bounds(a,b,step)
    return dict(zip(SPLITS, ((start,validation_start),(validation_start,test_start),(test_start,end))))


def joined_rows(candles, config, *, as_of=None):
    """One archive, one instrument, one cutoff, exact decision-close match.

    Labels remain separate from features. Do not train on entry price, label
    metadata, timestamps or any future outcome fields as if they were features.
    """
    as_of = datetime.now(UTC) if as_of is None else as_of
    if not candles:
        return [], dict(feature_rows=0, outcome_rows=0, unmatched_feature_rows=0,
                        unmatched_outcome_rows=0, warmup_excluded_bars=0, gap_breaks=0,
                        excluded_gap_windows=0, unlabeled_tail_bars=0)
    features, info = build_features(candles, as_of=as_of)
    outcome = evaluate(candles, config, as_of=as_of)
    labels = {r['decision_close_utc']:r for r in outcome['observations']}
    rows = []
    for f in features:
        label = labels.get(f['decision_close_utc'])
        if label is None:
            continue
        if (f['source'],f['market'],f['symbol'],f['interval']) != tuple(outcome[k] for k in ('source','market','symbol','interval')):
            raise ValueError('Feature/outcome identity mismatch')
        if not (f['idealized_available_after_utc'] == label['entry_open_utc'] < label['label_available_after_utc'] <= as_of):
            raise ValueError('Inconsistent feature or outcome availability')
        rows.append({**f, 'dataset_version': VERSION, 'outcome_version': outcome['version'],
                     'outcome_config': outcome['config'], 'entry_rule': outcome['entry_rule'],
                     'entry_open_utc': label['entry_open_utc'], 'entry_price': label['entry_price'],
                     'label_available_after_utc': label['label_available_after_utc'],
                     'outcomes': {side:label[side] for side in ('long','short')}})
    return rows, dict(feature_rows=len(features), outcome_rows=len(labels),
                      unmatched_feature_rows=len(features)-len(rows),
                      unmatched_outcome_rows=len(labels)-len(rows), **info,
                      excluded_gap_windows=outcome['excluded_gap_windows'],
                      unlabeled_tail_bars=outcome['unlabeled_tail_bars'])


def partition(rows, periods):
    """Purge labels crossing the next split boundary, never randomize time."""
    groups = {s:[] for s in SPLITS}
    purged = {s:0 for s in SPLITS}
    for row in rows:
        decision = ms(row['idealized_available_after_utc'])
        available = ms(row['label_available_after_utc'])
        if available <= decision:
            raise ValueError('Label must mature after decision')
        for name,(a,b) in periods.items():
            if a <= decision < b:
                if available > b:
                    purged[name] += 1
                else:
                    groups[name].append({**row,'split':name})
                break
        else:
            raise ValueError('Decision outside split periods')
    return groups,purged


def statistics(rows):
    n = len(rows)
    def pct(k):
        return 100*k/n if n else None
    joint = dict(both=0, neither=0, long_only=0, short_only=0)
    for r in rows:
        l,s = (r['outcomes'][side]['target_reached'] for side in ('long','short'))
        joint['both' if l and s else 'long_only' if l else 'short_only' if s else 'neither'] += 1
    directions = {}
    for side in ('long','short'):
        hits = sum(r['outcomes'][side]['target_reached'] for r in rows)
        d = dict(target_count=hits, target_frequency_pct=pct(hits))
        if rows and rows[0]['outcome_config']['stop_price_pct'] is not None:
            orders = {k:sum(r['outcomes'][side]['barrier_order']==k for r in rows)
                      for k in ('target_first','stop_first','neither_touched','ambiguous_same_bar')}
            d.update(orders=orders, target_before_stop_lower_pct=pct(orders['target_first']),
                     target_before_stop_upper_pct=pct(orders['target_first']+orders['ambiguous_same_bar']))
        directions[side] = d
    return dict(rows=n, statistics=directions, joint_target_counts=joint,
                missing_feature_values={k:sum(r['features'][k] is None for r in rows) for k in FEATURE_NAMES})


def build_dataset(candles, key, start, end, config, *, as_of=None,
                  validation_start=None, test_start=None):
    step = PERIODS[key[3]]*1000
    periods = split_bounds(start,end,step,validation_start,test_start)
    if any((c.source,c.market,c.symbol,c.interval)!=key for c in candles):
        raise ValueError('Archive identity mismatch')
    missing = gaps(candles,start,end,step)
    rows, info = joined_rows(candles,config,as_of=as_of)
    groups,purged = partition(rows,periods)
    output = [r for s in SPLITS for r in groups[s]]
    summaries = {s:dict(start_utc=utc_ms(periods[s][0]),end_exclusive_utc=utc_ms(periods[s][1]),
                        purged_forward_windows=purged[s],**statistics(groups[s])) for s in SPLITS}
    report = dict(version=VERSION, source=key[0], market=key[1], symbol=key[2],interval=key[3],
                  status='computed' if all(groups.values()) else 'insufficient_split_rows',
                  archive_status='complete' if not missing else 'partial' if candles else 'unavailable',
                  input_candles=len(candles),expected_candles=(end-start)//step,
                  missing_candles=sum((b-a)//step for a,b in missing),
                  feature_count=len(FEATURE_NAMES),window_bars=WINDOW,
                  target_roi_pct=config.target_roi_pct,leverage=config.leverage,
                  target_price_pct=config.target_price_pct,stop_price_pct=config.stop_price_pct,
                  horizon_bars=config.horizon_bars, **info, joined_rows=len(rows),
                  dataset_rows=len(output),purged_rows=sum(purged.values()),splits=summaries,
                  warnings=['ohlcv_only_no_other_historical_factors',
                            'idealized_bar_availability_not_original_ingestion',
                            'overlapping_windows_not_independent',
                            'feature_windows_may_share_past_bars_across_splits',
                            'fit_scalers_weights_and_models_on_train_only',
                            'validation_for_tuning_test_for_final_evaluation',
                            'hypothetical_next_open_not_execution_fees_or_liquidation',
                            'historical_frequencies_not_calibrated_probabilities'])
    return report, output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--asset', choices=('BTC','ETH'),required=True)
    p.add_argument('--interval',choices=PERIODS,default='1h')
    p.add_argument('--start',required=True,help='UTC date inclusive')
    p.add_argument('--end',required=True,help='UTC date exclusive')
    p.add_argument('--db',type=Path,default=Path('market_history.sqlite3'))
    p.add_argument('--horizon',type=int,required=True)
    p.add_argument('--target-roi',default='10.9')
    p.add_argument('--leverage',default='10')
    p.add_argument('--stop-pct',help='Optional stop as percent of price')
    p.add_argument('--validation-start',help='Optional UTC date')
    p.add_argument('--test-start',help='Optional UTC date')
    p.add_argument('--output',type=Path,help='Optional atomic JSONL export')
    a = p.parse_args()
    try:
        key = identity(a.asset,a.interval)
        start,end = date_ms(a.start),date_ms(a.end)
        v,t = (date_ms(x) if x else None for x in (a.validation_start,a.test_start))
        config = OutcomeConfig(a.horizon,a.target_roi,a.leverage,a.stop_pct)
        split_bounds(start,end,PERIODS[a.interval]*1000,v,t)
        if not a.db.is_file():
            raise ValueError('Archive missing; run historical_data.py first')
        if a.output and a.output.resolve()==a.db.resolve():
            raise ValueError('Output must not overwrite archive')
        db = sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)
        try:
            candles = read_range(db,key,start,end)
        finally:
            db.close()
        report,rows = build_dataset(candles,key,start,end,config,validation_start=v,test_start=t)
        if a.output and report['status']=='computed':
            write_jsonl(a.output,rows)
            report['output'] = str(a.output)
        elif a.output:
            report['output_not_written'] = 'Insufficient rows in at least one split; existing output unchanged'
        print(json.dumps(report,default=json_value,allow_nan=False,indent=2))
        return 0 if report['status']=='computed' else 1
    except (ValueError,ArithmeticError,OSError,sqlite3.Error,TypeError,KeyError) as exc:
        p.exit(1,f'Research dataset error: {exc}\n')


if __name__=='__main__':
    raise SystemExit(main())

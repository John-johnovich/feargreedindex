"""Fear & Greed: fixed-train historical analog research, validation only."""
from __future__ import annotations

import argparse
from path_risk import extract, summarize, drawdown_curve
import bisect
import json
import math
import statistics as st
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from behavioral_features import FEATURE_NAMES, GROUPS, WINDOW, VERSION as FEATURE_VERSION, write_jsonl
from historical_data import PERIODS, ms
from historical_outcomes import OutcomeConfig, VERSION as OUTCOME_VERSION
from research_dataset import VERSION as DATASET_VERSION
from market_data import utc_ms, json_value

VERSION = '0.1.0'  # Existing research report schema; live query is an additive API.
SIDES = ('long', 'short')


@dataclass(frozen=True, slots=True)
class Row:
    start: int
    decision: int
    maturity: int
    split: str
    values: tuple
    hits: tuple
    orders: tuple
    path_bounds: tuple = (None, None)


@dataclass(frozen=True, slots=True)
class LiveQuery:
    start: int
    decision: int
    values: tuple

    def __post_init__(self):
        if type(self.start) is not int or type(self.decision) is not int or self.start >= self.decision:
            raise ValueError('Invalid live query window')
        if len(self.values) != len(FEATURE_NAMES) or any(
            v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in self.values
        ):
            raise ValueError('Invalid live feature values')


def timestamp(value):
    return ms(datetime.fromisoformat(value))


def read_dataset(path):
    """Read actual research_dataset JSONL. Never use label or price as a feature."""
    train, validation = [], []
    test_count = 0
    metadata = None
    previous = None
    previous_split = -1
    max_maturity = None
    with Path(path).open(encoding='utf-8') as file:
        for number, line in enumerate(file, 1):
            try:
                r = json.loads(line)
                if (r['dataset_version'], r['feature_version'], r['outcome_version']) != (DATASET_VERSION, FEATURE_VERSION, OUTCOME_VERSION):
                    raise ValueError('Unsupported input versions')
                identity = tuple(r[k] for k in ('source', 'market', 'symbol', 'interval'))
                cfg = r['outcome_config']
                config = OutcomeConfig(cfg['horizon_bars'], cfg['target_roi_pct'], cfg['leverage'], cfg['stop_price_pct'])
                if float(cfg['target_price_pct']) != float(config.target_price_pct) or cfg['stride'] != 1 or r['entry_rule'] != 'next_bar_open_hypothetical':
                    raise ValueError('Inconsistent outcome definition')
                key = (identity, config)
                if metadata is None:
                    metadata = key
                if key != metadata:
                    raise ValueError('Mixed instrument, interval or outcome configuration')
                step = PERIODS[identity[3]] * 1000
                split = r['split']
                rank = ('train', 'validation', 'test').index(split)
                start = timestamp(r['window_start_utc'])
                decision = timestamp(r['idealized_available_after_utc'])
                maturity = timestamp(r['label_available_after_utc'])
                if not (decision % step == 0 and decision - start == WINDOW * step and
                        maturity - decision == config.horizon_bars * step and
                        timestamp(r['decision_close_utc']) == decision - 1 and timestamp(r['entry_open_utc']) == decision):
                    raise ValueError('Invalid time alignment')
                if previous is not None and (decision <= previous or rank < previous_split):
                    raise ValueError('Duplicate or unordered observation/split')
                if rank != previous_split and max_maturity is not None and max_maturity > decision:
                    raise ValueError('Forward label crosses split boundary')
                previous, previous_split = decision, rank
                max_maturity = maturity
                if split == 'test':
                    # Count held-out rows only: do not read test feature values or outcomes.
                    test_count += 1
                    continue
                f = r['features']
                if set(f) != set(FEATURE_NAMES):
                    raise ValueError('Feature schema mismatch')
                values = tuple(f[n] for n in FEATURE_NAMES)
                if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in values):
                    raise ValueError('Invalid feature value')
                hits = tuple(r['outcomes'][s]['target_reached'] for s in SIDES)
                orders = tuple(r['outcomes'][s]['barrier_order'] for s in SIDES)
                if any(type(h) is not bool for h in hits):
                    raise ValueError('Invalid target label')
                for hit, order in zip(hits, orders):
                    if config.stop_price_pct is None:
                        if order is not None:
                            raise ValueError('Unexpected stop label')
                    elif order not in ('target_first', 'stop_first', 'neither_touched', 'ambiguous_same_bar') or (order in ('target_first', 'ambiguous_same_bar') and not hit) or (order == 'neither_touched' and hit):
                        raise ValueError('Invalid barrier label')
                paths = tuple(extract(r['outcomes'][side]) for side in SIDES) if split=='train' else (None,None)
                (train if split == 'train' else validation).append(Row(start, decision, maturity, split, values, hits, orders, paths))
            except (ValueError, TypeError, KeyError, ArithmeticError, AttributeError) as exc:
                raise ValueError(f'JSONL line {number}: {exc}') from exc
    if not train or not validation or not test_count:
        raise ValueError('Expected nonempty train, validation and reserved test splits')
    return metadata, train, validation, test_count


def fit_scaler(train):
    """Train only; exclude undefined/constant columns, never impute missing values."""
    if not train or any(r.split != 'train' for r in train):
        raise ValueError('Scaler requires train rows only')
    scaler = {}
    for i in range(len(FEATURE_NAMES)):
        values = [r.values[i] for r in train if r.values[i] is not None]
        if len(values) >= 2:
            sd = st.pstdev(values)
            if sd > 1e-12:
                scaler[i] = (st.fmean(values), sd)
    return scaler


def group_weights(indices):
    """Equal total weight per available feature group, not learned weights."""
    groups = [[i for i in indices if FEATURE_NAMES[i] in names] for names in GROUPS.values()]
    groups = [g for g in groups if g]
    return {i: 1 / (len(groups) * len(g)) for g in groups for i in g}


def nonoverlap(ranked, k):
    """Greedy nearest-first; selected [feature start, label maturity) disjoint."""
    starts, ends, selected = [], [], []
    for distance, row in ranked:
        at = bisect.bisect_left(starts, row.start)
        if (at and ends[at-1] > row.start) or (at < len(starts) and row.maturity > starts[at]):
            continue
        starts.insert(at, row.start)
        ends.insert(at, row.maturity)
        selected.append((distance, row))
        if len(selected) == k:
            break
    return selected


def frequencies(rows, has_stop=False):
    n = len(rows)
    if not n:
        return None
    result = {}
    for i, side in enumerate(SIDES):
        count = sum(r.hits[i] for r in rows)
        d = dict(target_count=count, target_frequency_pct=100 * count / n)
        if has_stop:
            certain = sum(r.orders[i] == 'target_first' for r in rows)
            ambiguous = sum(r.orders[i] == 'ambiguous_same_bar' for r in rows)
            d.update(target_before_stop_lower_pct=100 * certain/n,
                     target_before_stop_upper_pct=100 * (certain+ambiguous)/n)
        result[side] = d
    result['joint_target_counts'] = dict(both=sum(all(r.hits) for r in rows),
        neither=sum(not any(r.hits) for r in rows),
        long_only=sum(r.hits[0] and not r.hits[1] for r in rows),
        short_only=sum(r.hits[1] and not r.hits[0] for r in rows))
    return result


class AnalogIndex:
    def __init__(self, train):
        self.train = tuple(train)
        self.scaler = fit_scaler(self.train)
        self.cache = {}
        self.last_maturity = max(r.maturity for r in self.train)

    def vectors(self, indices):
        if indices not in self.cache:
            weights = group_weights(indices)
            coefficients = [(i, self.scaler[i][0], math.sqrt(weights[i])/self.scaler[i][1]) for i in indices]
            # Limit cache size for datasets with many missing-feature patterns.
            if len(self.cache) >= 4:
                self.cache.clear()
            self.cache[indices] = (coefficients, [(r, tuple((r.values[i]-mean)*scale for i, mean, scale in coefficients))
                for r in self.train if all(r.values[i] is not None for i in indices)])
        return self.cache[indices]

    def query(self, query, *, k=50, min_analogs=20, min_features=12, has_stop=False):
        if not (1 <= min_analogs <= k and 1 <= min_features <= len(FEATURE_NAMES)):
            raise ValueError('Invalid research parameters')
        if query.split != 'validation' or self.last_maturity > query.decision:
            raise ValueError('Query must be validation after all train labels mature')
        return self._query(query, k=k, min_analogs=min_analogs, min_features=min_features, has_stop=has_stop)

    def query_live(self, query, *, risk_threshold=None, k=50, min_analogs=20, min_features=12, has_stop=False):
        """Same frozen train-only algorithm, with an unlabeled current observation."""
        if not isinstance(query, LiveQuery):
            raise ValueError('Expected a LiveQuery without outcome labels')
        if not (1 <= min_analogs <= k and 1 <= min_features <= len(FEATURE_NAMES)):
            raise ValueError('Invalid research parameters')
        if self.last_maturity > query.start:
            raise ValueError('Live window overlaps training or immature train labels')
        return self._query(query, risk_threshold=risk_threshold, k=k, min_analogs=min_analogs, min_features=min_features, has_stop=has_stop)

    def _query(self, query, *, k, min_analogs, min_features, has_stop, risk_threshold=None):
        indices = tuple(i for i in self.scaler if query.values[i] is not None)
        result = dict(decision_utc=utc_ms(query.decision), feature_count=len(indices),
                      used_features=[FEATURE_NAMES[i] for i in indices], status='insufficient_features')
        if len(indices) < min_features:
            return result
        coeff, reference = self.vectors(indices)
        q = tuple((query.values[i]-mean)*scale for i, mean, scale in coeff)
        # Stronger than maturation alone: no reference observation shares even past bars with query.
        ranked = [(math.dist(q, vector), r) for r, vector in reference if r.maturity <= query.start]
        ranked.sort(key=lambda pair: (pair[0], pair[1].decision))
        selected = nonoverlap(ranked, k)
        result.update(status='insufficient_analogs', eligible_reference_count=len(ranked), analog_count=len(selected))
        if len(selected) < min_analogs:
            return result
        analogs = frequencies([r for _, r in selected], has_stop)
        baseline = frequencies([r for _, r in ranked], has_stop)
        result.update(status='computed', analogs=analogs, baseline=baseline,
                      lift_pp={s: analogs[s]['target_frequency_pct']-baseline[s]['target_frequency_pct'] for s in SIDES},
                      distance=dict(nearest=selected[0][0], median=st.median(d for d,_ in selected), farthest=selected[-1][0]),
                      neighbors=[dict(decision_utc=utc_ms(r.decision), distance=d, long=r.hits[0], short=r.hits[1]) for d,r in selected])
        if risk_threshold is not None:
            result['path_risk'] = summarize([r for _,r in selected], risk_threshold)
            result["drawdown_curve"] = drawdown_curve([r for _,r in selected], risk_threshold)
        return result


def validate(index, validation, *, step_ms, stride=72, k=50, min_analogs=20, min_features=12, has_stop=False):
    if stride < 1 or step_ms < 1:
        raise ValueError('Invalid sampling stride')
    results, next_start = [], None
    for row in validation:
        if next_start is not None and row.decision < next_start:
            continue
        # Keep query feature+label windows disjoint even if requested stride is small.
        next_start = max(row.decision + stride*step_ms, row.maturity + WINDOW*step_ms)
        result = index.query(row, k=k, min_analogs=min_analogs, min_features=min_features, has_stop=has_stop)
        result['actual'] = dict(zip(SIDES,row.hits))
        results.append(result)
    valid = [r for r in results if r['status']=='computed']
    metrics = {}
    for side in SIDES:
        if not valid:
            metrics[side] = None
            continue
        a,b = [st.fmean((r[kind][side]['target_frequency_pct']/100 - r['actual'][side])**2 for r in valid) for kind in ('analogs','baseline')]
        metrics[side] = dict(brier_analogs=a, brier_baseline=b, brier_skill=1-a/b if b else None,
                             mean_analog_frequency_pct=st.fmean(r['analogs'][side]['target_frequency_pct'] for r in valid),
                             realized_frequency_pct=100*st.fmean(r['actual'][side] for r in valid))
    return dict(validation_queries=len(results), computed_queries=len(valid), skipped_queries=len(results)-len(valid),
                evaluation_coverage_pct=100*len(valid)/len(results) if results else None, metrics=metrics,
                latest_computed=valid[-1] if valid else None), results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--dataset', type=Path, required=True)
    p.add_argument('--k', type=int, default=50)
    p.add_argument('--min-analogs', type=int, default=20)
    p.add_argument('--min-features', type=int, default=12)
    p.add_argument('--stride', type=int, default=72, help='Minimum validation sampling interval in bars')
    p.add_argument('--output', type=Path, help='Optional per-query validation JSONL')
    args = p.parse_args()
    try:
        if args.output and args.output.resolve()==args.dataset.resolve():
            raise ValueError('Output must not overwrite dataset')
        (identity, config), train, validation, test_count = read_dataset(args.dataset)
        index = AnalogIndex(train)
        report, rows = validate(index, validation, step_ms=PERIODS[identity[3]]*1000,
            stride=args.stride, k=args.k, min_analogs=args.min_analogs, min_features=args.min_features,
            has_stop=config.stop_price_pct is not None)
        latest = report['latest_computed']
        if latest:
            report['latest_computed'] = {k:v for k,v in latest.items() if k not in ('neighbors','used_features')}
        report.update(version=VERSION, status='computed' if report['computed_queries'] else 'insufficient_data',
                      source=identity[0], market=identity[1], symbol=identity[2], interval=identity[3],
                      horizon_bars=config.horizon_bars, target_price_pct=config.target_price_pct,
                      stop_price_pct=config.stop_price_pct, train_rows=len(train), validation_rows=len(validation),
                      reserved_test_rows=test_count, active_train_features=len(index.scaler),
                      parameters=dict(k=args.k,min_analogs=args.min_analogs,min_features=args.min_features,stride=args.stride),
                      warnings=['validation_only_test_not_evaluated','ohlcv_only','experimental_equal_group_weights',
                                'baseline_uses_overlapping_reference_rows','disjoint_windows_do_not_prove_independence',
                                'no_calibration_or_ood_threshold','target_touch_not_trade_profit','not_live_signal'])
        if args.output:
            write_jsonl(args.output, rows)
            report['output'] = str(args.output)
        print(json.dumps(report, default=json_value, allow_nan=False, indent=2))
        return 0 if report['computed_queries'] else 1
    except (OSError, ValueError, TypeError, ArithmeticError, KeyError) as exc:
        p.exit(1, f'Historical analogs error: {exc}\n')


if __name__=='__main__':
    raise SystemExit(main())

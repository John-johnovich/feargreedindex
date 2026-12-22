"""Fear & Greed: causal, scale-relative OHLCV features; no trade signals."""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import tempfile
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from historical_data import PERIODS, bounds, date_ms, gaps, identity, read_range
from historical_outcomes import MS, validate_series
from market_data import UTC, json_value
from normalization import finite

VERSION = '0.1.0'
WINDOW = 49  # 48 close-to-close returns; all windows measured in bars.
GROUPS = {
    'trend': ('log_return_6_pct', 'log_return_24_pct', 'log_return_48_pct',
              'trend_efficiency_24', 'distance_sma_24_pct'),
    'volatility': ('return_std_24_pct', 'volatility_ratio_12_36', 'mean_true_range_14_pct'),
    'range': ('range_width_24_pct', 'range_position_24', 'range_ratio_12_12',
              'drawdown_from_high_24_pct', 'rise_from_low_24_pct'),
    'geometry': ('high_slope_24_log_pct_per_bar', 'low_slope_24_log_pct_per_bar'),
    'flow': ('quote_imbalance_6', 'quote_imbalance_24', 'quote_imbalance_48'),
    'activity': ('quote_volume_ratio_12_36',),
}
FEATURE_NAMES = tuple(name for group in GROUPS.values() for name in group)


def ratio(a, b):
    return a / b if b > 0 else None


def log_change(a, b):
    return 100 * (math.log(b) - math.log(a))


def slope(values):
    """OLS slope of log price against bar number, in log-percent/bar."""
    y = [math.log(v) for v in values]
    center = (len(y) - 1) / 2
    x = [i - center for i in range(len(y))]
    return 100 * math.fsum(a * (b - y[0]) for a, b in zip(x, y)) / math.fsum(a*a for a in x)


def width(high, low):
    return log_change(min(low), max(high))


def numeric_candle(c):
    o, h, l, close, v, q, buy, buy_q = map(finite, (
        c.open, c.high, c.low, c.close, c.base_volume, c.quote_volume,
        c.taker_buy_base_volume, c.taker_buy_quote_volume))
    if not (0 < l <= min(o, close) <= max(o, close) <= h and
            0 <= buy <= v and 0 <= buy_q <= q):
        raise ValueError('Invalid OHLCV or aggressive-buy volume')
    return h, l, close, q, buy_q


def describe_window(window):
    """Exactly 49 validated consecutive closed bars, ending at decision bar."""
    if len(window) != WINDOW:
        raise ValueError('Expected 49 consecutive bars')
    high, low, close, quote, buy = map(list, zip(*window))
    r = [log_change(a, b) for a, b in zip(close, close[1:])]
    current = close[-1]
    hi, lo = max(high[-24:]), min(low[-24:])
    # Population standard deviation per bar, not annualized.
    vol12 = statistics.pstdev(r[-12:])
    vol36 = statistics.pstdev(r[-48:-12])
    tr = [100 * max(high[i]-low[i], abs(high[i]-close[i-1]),
                    abs(low[i]-close[i-1])) / close[i-1]
          for i in range(len(close)-14, len(close))]
    def imbalance(n):
        total = math.fsum(quote[-n:])
        if total == 0:
            return None
        # Bound tiny floating-point roundoff; inputs validated separately.
        return max(-1.0, min(1.0, 2 * math.fsum(buy[-n:]) / total - 1))
    result = {
        'log_return_6_pct': log_change(close[-7], current),
        'log_return_24_pct': log_change(close[-25], current),
        'log_return_48_pct': log_change(close[0], current),
        'trend_efficiency_24': ratio(abs(math.fsum(r[-24:])), math.fsum(map(abs, r[-24:]))),
        'distance_sma_24_pct': 100 * (current / statistics.fmean(close[-24:]) - 1),
        'return_std_24_pct': statistics.pstdev(r[-24:]),
        'volatility_ratio_12_36': ratio(vol12, vol36),
        'mean_true_range_14_pct': statistics.fmean(tr),
        'range_width_24_pct': width(high[-24:], low[-24:]),
        'range_position_24': ratio(current-lo, hi-lo),
        'range_ratio_12_12': ratio(width(high[-12:], low[-12:]), width(high[-24:-12], low[-24:-12])),
        'drawdown_from_high_24_pct': 100 * (1-current/hi),
        'rise_from_low_24_pct': 100 * (current/lo-1),
        'high_slope_24_log_pct_per_bar': slope(high[-24:]),
        'low_slope_24_log_pct_per_bar': slope(low[-24:]),
        'quote_imbalance_6': imbalance(6),
        'quote_imbalance_24': imbalance(24),
        'quote_imbalance_48': imbalance(48),
        'quote_volume_ratio_12_36': ratio(statistics.fmean(quote[-12:]), statistics.fmean(quote[-48:-12])),
    }
    if any(v is not None and not math.isfinite(v) for v in result.values()):
        raise ValueError('Non-finite feature result')
    return result


def build_features(candles, *, as_of=None):
    """No future rows, labels, global normalization or interpolation in features.

    decision_close_utc matches historical_outcomes.evaluate. Availability at
    close+1ms is idealized exchange bar availability, NOT actual ingestion time.
    """
    as_of = datetime.now(UTC) if as_of is None else as_of
    step = validate_series(candles, as_of)
    rolling = deque(maxlen=WINDOW)
    rows, warmup, breaks = [], 0, 0
    previous = None
    for c in candles:
        if previous is not None and c.open_time - previous != step:
            rolling.clear()
            breaks += 1
        previous = c.open_time
        rolling.append((c, numeric_candle(c)))
        if len(rolling) < WINDOW:
            warmup += 1
            continue
        values = describe_window([v for _, v in rolling])
        rows.append({'feature_version': VERSION, 'source': c.source, 'market': c.market,
                     'symbol': c.symbol, 'interval': c.interval,
                     'decision_close_utc': c.close_time,
                     'idealized_available_after_utc': c.close_time + MS,
                     'window_start_utc': rolling[0][0].open_time,
                     'latest_window_received_at_utc': max(a.received_at for a, _ in rolling),
                     'features': values})
    return rows, {'warmup_excluded_bars': warmup, 'gap_breaks': breaks}


def summarize(candles, *, as_of=None):
    rows, diagnostics = build_features(candles, as_of=as_of) if candles else ([], {'warmup_excluded_bars': 0, 'gap_breaks': 0})
    return {'version': VERSION, 'feature_kind': 'causal_ohlcv_descriptors_not_scores',
            'window_bars': WINDOW, 'feature_count': len(FEATURE_NAMES), 'feature_groups': GROUPS,
            'input_candles': len(candles), 'feature_rows': len(rows), **diagnostics,
            'status': 'computed' if rows else 'no_eligible_windows',
            'available_value_counts': {n: sum(r['features'][n] is not None for r in rows) for n in FEATURE_NAMES},
            'latest': rows[-1] if rows else None,
            'warnings': ['historical_ohlcv_only_no_oi_orderbook_news_or_liquidation_history',
                         'idealized_bar_availability_not_original_ingestion_time',
                         'overlapping_feature_windows', 'not_calibrated_probabilities']}, rows


def write_jsonl(path, rows):
    # Atomic replacement: interrupted export does not destroy a prior complete file.
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         delete=False, newline='\n') as f:
            temporary = Path(f.name)
            for row in rows:
                f.write(json.dumps(row, default=json_value, allow_nan=False) + '\n')
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--asset', choices=('BTC', 'ETH'), required=True)
    p.add_argument('--interval', choices=PERIODS, default='1h')
    p.add_argument('--start', required=True, help='UTC date inclusive')
    p.add_argument('--end', required=True, help='UTC date exclusive')
    p.add_argument('--db', type=Path, default=Path('market_history.sqlite3'))
    p.add_argument('--output', type=Path, help='Optional feature rows in JSON Lines format')
    args = p.parse_args()
    try:
        key = identity(args.asset, args.interval)
        start, end = date_ms(args.start), date_ms(args.end)
        step = PERIODS[args.interval] * 1000
        bounds(start, end, step)
        if not args.db.is_file():
            raise ValueError('Archive missing; run historical_data.py first')
        if args.output and args.output.resolve() == args.db.resolve():
            raise ValueError('Output must not overwrite the archive')
        db = sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            candles = read_range(db, key, start, end)
        finally:
            db.close()
        missing = gaps(candles, start, end, step)
        report, rows = summarize(candles)
        report.update(symbol=key[2], interval=key[3], source=key[0], market=key[1],
                      expected_candles=(end-start)//step,
                      missing_candles=sum((b-a)//step for a,b in missing),
                      archive_status='partial' if missing and candles else 'unavailable' if not candles else 'complete')
        if args.output and rows:
            write_jsonl(args.output, rows)
            report['output'] = str(args.output)
        print(json.dumps(report, default=json_value, allow_nan=False, indent=2))
        return 0 if rows else 1
    except (ValueError, ArithmeticError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
        p.exit(1, f'Behavioral features error: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())

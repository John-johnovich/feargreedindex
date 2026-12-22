"""Fear & Greed: descriptive market features, not trading probabilities."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

from market_data import BinanceSpot, MarketDataError, UTC, json_value, number
from futures_data import BinanceFutures

VERSION = "0.1.0"
PERIODS = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
           "4h": 14400, "1d": 86400}


def finite(value) -> float:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a numeric observation")
    result = float(number(value))
    if not math.isfinite(result):
        raise ValueError("Observation is outside finite float range")
    return result


def relative_change(previous, current) -> Decimal:
    """Percentage change for a nonnegative quantity with positive baseline."""
    previous, current = number(previous), number(current)
    if previous <= 0 or current < 0:
        raise ValueError("Invalid change baseline or current quantity")
    return (current / previous - 1) * 100


def log_return(previous, current) -> float:
    previous, current = finite(previous), finite(current)
    if min(previous, current) <= 0:
        raise ValueError("Prices must be positive")
    return math.log(current) - math.log(previous)


def historical_context(current, history) -> dict:
    """Compare with preceding observations only; population SD, midpoint rank."""
    current = finite(current)
    baseline = [finite(x) for x in history]
    n = len(baseline)
    if n < 2:
        return {"reference_count": n, "z_score": None,
                "robust_z_score": None, "percentile": None,
                "warnings": ["insufficient_reference_history"]}
    mean = statistics.fmean(baseline)
    sd = statistics.pstdev(baseline)
    median = statistics.median(baseline)
    mad = statistics.median(abs(x - median) for x in baseline)
    rank = 100 * (sum(x < current for x in baseline) +
                  0.5 * sum(x == current for x in baseline)) / n
    warnings = []
    if sd == 0:
        warnings.append("zero_standard_deviation")
    if mad == 0:
        warnings.append("zero_median_absolute_deviation")
    return {"reference_count": n, "z_score": (current - mean) / sd if sd else None,
            "robust_z_score": 0.6744897501960817 * (current - median) / mad if mad else None,
            "percentile": rank, "warnings": warnings}


def candle_flow(candles, *, expected_count=None) -> dict:
    """Closed, contiguous candles from one market. CVD starts at zero in window."""
    rows = list(candles)
    if not rows:
        raise ValueError("No candles available")
    first = rows[0]
    identity = (first.source, first.market, first.symbol, first.interval)
    if first.interval not in PERIODS:
        raise ValueError("Unsupported feature interval")
    step = timedelta(seconds=PERIODS[first.interval])
    total_base = total_quote = cvd_base = cvd_quote = Decimal(0)
    deltas, returns = [], []
    previous = None
    for c in rows:
        if (c.source, c.market, c.symbol, c.interval) != identity:
            raise ValueError("Mixed candle series")
        if c.close_time != c.open_time + step - timedelta(milliseconds=1):
            raise ValueError("Unexpected candle duration")
        if c.received_at <= c.close_time:
            raise ValueError("Candle is not closed at receipt")
        if previous is not None:
            if c.open_time != previous.open_time + step:
                raise ValueError("Candle gap, duplicate or unordered series")
            returns.append(log_return(previous.close, c.close))
        base, quote, buy, buy_quote = map(number, (c.base_volume, c.quote_volume,
                                                  c.taker_buy_base_volume,
                                                  c.taker_buy_quote_volume))
        if not (0 <= buy <= base and 0 <= buy_quote <= quote):
            raise ValueError("Inconsistent trading volumes")
        delta = 2 * buy - base
        cvd_base += delta
        cvd_quote += 2 * buy_quote - quote
        total_base += base
        total_quote += quote
        deltas.append(delta)
        previous = c
    warnings = []
    if expected_count is not None and len(rows) < expected_count:
        warnings.append("shorter_than_requested_window")
    if total_base == 0 or total_quote == 0:
        warnings.append("zero_trading_volume")
    return {"source": first.source, "market": first.market, "symbol": first.symbol,
            "interval": first.interval, "count": len(rows),
            "window_start": first.open_time, "window_end": rows[-1].close_time,
            "cvd_base": cvd_base, "cvd_quote": cvd_quote,
            "volume_imbalance_base": cvd_base / total_base if total_base else None,
            "volume_imbalance_quote": cvd_quote / total_quote if total_quote else None,
            "last_delta_base": deltas[-1],
            "last_delta_context": historical_context(deltas[-1], deltas[:-1]),
            "last_log_return": returns[-1] if returns else None,
            "last_return_context": historical_context(returns[-1], returns[:-1]) if returns else None,
            "warnings": warnings}


def oi_features(history, period: str, *, expected_count=None) -> dict:
    """OI quantity change uses comparable historical snapshots, not quote notional."""
    rows = list(history)
    if len(rows) < 2 or period not in PERIODS:
        raise ValueError("At least two OI observations and a supported period required")
    first = rows[0]
    step = timedelta(seconds=PERIODS[period])
    identity = (first.source, first.market, first.symbol)
    changes = []
    for a, b in zip(rows, rows[1:]):
        if (b.source, b.market, b.symbol) != identity:
            raise ValueError("Mixed OI series")
        if b.observed_at - a.observed_at != step:
            raise ValueError("OI gap, duplicate or unordered series")
        changes.append(relative_change(a.quantity_base, b.quantity_base))
    return {"source": first.source, "market": first.market, "symbol": first.symbol,
            "period": period, "count": len(rows),
            "observed_at": rows[-1].observed_at,
            "quantity_base": rows[-1].quantity_base,
            "last_change_pct": changes[-1],
            "window_change_pct": relative_change(first.quantity_base, rows[-1].quantity_base),
            "last_change_context": historical_context(changes[-1], changes[:-1]),
            "warnings": ["shorter_than_requested_window"] if expected_count is not None
            and len(rows) < expected_count else []}


def collect_features(asset: str, interval="1h", limit=100, *, spot=None, futures=None):
    """Independent sections; a provider or feature failure does not erase others."""
    if asset not in ("BTC", "ETH") or interval not in PERIODS or not 4 <= limit <= 500:
        raise ValueError("Unsupported asset, interval or limit outside 4..500")
    spot = BinanceSpot() if spot is None else spot
    futures = BinanceFutures() if futures is None else futures
    jobs = {
        "spot_flow": lambda: candle_flow(spot.candles(asset, interval, limit), expected_count=limit),
        "futures_flow": lambda: candle_flow(futures.candles(asset, interval, limit), expected_count=limit),
        "oi": lambda: oi_features(futures.open_interest_history(asset, interval, limit), interval,
                                  expected_count=limit),
    }
    data, errors = {}, {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {name: pool.submit(job) for name, job in jobs.items()}
        for name, task in pending.items():
            try:
                data[name] = task.result()
            except (MarketDataError, OSError, ValueError, ArithmeticError) as exc:
                data[name] = None
                errors[name] = str(exc)
    count = len(jobs) - len(errors)
    return {"version": VERSION, "asset": asset, "interval": interval,
            "status": "complete" if not errors else "partial" if count else "unavailable",
            "available_sections": count, "requested_sections": len(jobs),
            "data": data, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=tuple(PERIODS), default="1h")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    try:
        result = collect_features(args.asset, args.interval, args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, default=json_value, indent=2, allow_nan=False))
    return int(result["status"] == "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())

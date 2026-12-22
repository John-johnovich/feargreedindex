"""Fear & Greed: collect a read-only market snapshot without duplicate requests."""
from __future__ import annotations

import argparse
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
from time import monotonic

from bybit_data import BybitData
from futures_data import BinanceFutures
from market_data import BinanceSpot, MarketDataError, UTC, json_value
from normalization import PERIODS, candle_flow, log_return, oi_features, relative_change

VERSION = "0.1.0"
EXPECTED_ERRORS = (MarketDataError, OSError, ValueError, ArithmeticError)


def _plain(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, list):
        return [_plain(row) for row in value]
    return value


def _status(available, requested):
    return "complete" if available == requested else "partial" if available else "unavailable"


def _compare_last_two(left, right, interval, *, oi=False):
    """Compare changes for the same two observations, never absolute OI sums."""
    if left is None or right is None or min(len(left), len(right)) < 2:
        return {"status": "unavailable", "reason": "missing_or_short_series"}
    a, b = left[-2:], right[-2:]
    times = (lambda row: row.observed_at) if oi else (lambda row: row.open_time)
    ta, tb = [times(row) for row in a], [times(row) for row in b]
    step = timedelta(seconds=PERIODS[interval])
    if ta != tb or ta[1] - ta[0] != step:
        return {"status": "unavailable", "reason": "latest_observations_not_aligned"}
    if oi:
        x = relative_change(a[0].quantity_base, a[1].quantity_base)
        y = relative_change(b[0].quantity_base, b[1].quantity_base)
        start, end = ta
        unit = "percent_change"
    else:
        if any(row.close_time != row.open_time + step - timedelta(milliseconds=1)
               or row.received_at <= row.close_time for row in a + b):
            return {"status": "unavailable", "reason": "invalid_candle_window"}
        x = log_return(a[0].close, a[1].close)
        y = log_return(b[0].close, b[1].close)
        start, end = a[0].close_time, a[1].close_time
        unit = "log_return"
    sign = lambda n: (n > 0) - (n < 0)
    return {"status": "computed", "from": start, "to": end, "unit": unit,
            "binance": x, "bybit": y, "same_direction": sign(x) == sign(y)}


def collect_market(asset="BTC", interval="1h", limit=100, *, timeout=8.0,
                   spot=None, futures=None, bybit=None, progress=None):
    """One on-demand snapshot. progress(done, total, section, success) is optional.

    Timeout applies to each provider's network operation, not to the whole run.
    No persistent storage, retries, probability calculation or background threads
    after return. All successfully fetched raw sections survive feature failures.
    """
    if (asset not in ("BTC", "ETH") or interval not in PERIODS
            or type(limit) is not int or not 4 <= limit <= 200):
        raise ValueError("Supported: BTC/ETH, common intervals, integer limit 4..200")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    spot = BinanceSpot(timeout=timeout) if spot is None else spot
    futures = BinanceFutures(timeout=timeout) if futures is None else futures
    bybit = BybitData(timeout=timeout) if bybit is None else bybit
    started_at, start = datetime.now(UTC), monotonic()
    jobs = {
        "binance.spot_ticker": lambda: spot.ticker(asset),
        "binance.spot_candles": lambda: spot.candles(asset, interval, limit),
        "binance.funding": lambda: futures.funding(asset),
        "binance.open_interest": lambda: futures.open_interest(asset),
        "binance.oi_history": lambda: futures.open_interest_history(asset, interval, limit),
        "binance.futures_candles": lambda: futures.candles(asset, interval, limit),
        "bybit.spot_ticker": lambda: bybit.ticker(asset, "spot"),
        "bybit.futures_ticker": lambda: bybit.ticker(asset, "linear"),
        "bybit.spot_candles": lambda: bybit.candles(asset, interval, limit, "spot"),
        "bybit.futures_candles": lambda: bybit.candles(asset, interval, limit, "linear"),
        "bybit.oi_history": lambda: bybit.open_interest_history(asset, interval, limit),
    }
    raw = dict.fromkeys(jobs)
    errors, timings = {}, {}

    def run(job):
        t = monotonic()
        try:
            value = job()
            if value is None or (isinstance(value, (list, dict)) and not value):
                raise ValueError("Empty section")
            return value, None, monotonic() - t
        except EXPECTED_ERRORS as exc:
            return None, f"{type(exc).__name__}: {exc}", monotonic() - t

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        tasks = {pool.submit(run, job): name for name, job in jobs.items()}
        for done, task in enumerate(as_completed(tasks), 1):
            name = tasks[task]
            value, error, elapsed = task.result()
            raw[name] = value
            timings[name] = round(elapsed * 1000, 1)
            if error is not None:
                errors[name] = error
            if progress is not None:
                progress(done, len(jobs), name, error is None)

    # Derive from the same observations; do not call collect_features/snapshot again.
    feature_jobs = {
        "binance.spot_flow": ("binance.spot_candles", candle_flow),
        "binance.futures_flow": ("binance.futures_candles", candle_flow),
        "binance.oi": ("binance.oi_history", lambda rows, **kw: oi_features(rows, interval, **kw)),
        "bybit.oi": ("bybit.oi_history", lambda rows, **kw: oi_features(rows, interval, **kw)),
    }
    features, feature_errors = {}, {}
    for name, (dependency, calculate) in feature_jobs.items():
        features[name] = None
        if raw[dependency] is None:
            feature_errors[name] = "missing_dependency: " + dependency
            continue
        try:
            features[name] = calculate(raw[dependency], expected_count=limit)
            if name == "bybit.oi":
                features[name]["counting_basis"] = raw[dependency][0].counting_basis
        except EXPECTED_ERRORS as exc:
            feature_errors[name] = f"{type(exc).__name__}: {exc}"

    comparisons = {}
    for name in ("spot_candles", "futures_candles", "oi_history"):
        try:
            comparisons[name] = _compare_last_two(raw["binance." + name], raw["bybit." + name],
                                                  interval, oi=name == "oi_history")
        except EXPECTED_ERRORS as exc:
            comparisons[name] = {"status": "unavailable", "reason": str(exc)}
    warnings = ["bybit_kline_cvd_unavailable", "absolute_cross_exchange_oi_not_aggregated",
                "funding_rates_not_compared_without_matching_intervals"]
    for name, rows in raw.items():
        if isinstance(rows, list):
            if len(rows) < limit:
                warnings.append(name + ":short_window")
            time = (lambda r: r.observed_at) if name.endswith("oi_history") else (lambda r: r.open_time)
            if any(time(b) - time(a) != timedelta(seconds=PERIODS[interval])
                   for a, b in zip(rows, rows[1:])):
                warnings.append(name + ":gap")
    sources = {}
    for source in ("binance", "bybit"):
        sections = [k for k in jobs if k.startswith(source + ".")]
        count = sum(raw[k] is not None for k in sections)
        sources[source] = {"status": _status(count, len(sections)),
                           "available_sections": count, "requested_sections": len(sections)}
    available = sum(v is not None for v in raw.values())
    return {"version": VERSION, "asset": asset, "symbol": asset + "USDT", "interval": interval,
            "limit": limit, "started_at": started_at, "completed_at": datetime.now(UTC),
            "elapsed_ms": round((monotonic() - start) * 1000, 1),
            "status": _status(available, len(jobs)), "available_sections": available,
            "requested_sections": len(jobs), "sources": sources,
            "feature_status": _status(len(features) - len(feature_errors), len(features)),
            "available_features": len(features) - len(feature_errors), "requested_features": len(features),
            "data": {k: _plain(v) for k, v in raw.items()}, "features": features,
            "comparisons": comparisons, "errors": errors, "feature_errors": feature_errors,
            "warnings": warnings, "section_elapsed_ms": timings}


def summarize(result):
    """Remove raw arrays from diagnostic display, without modifying the snapshot."""
    out = {k: v for k, v in result.items() if k not in ("data", "features", "section_elapsed_ms")}
    out["section_status"] = {k: v is not None for k, v in result["data"].items()}
    out["feature_availability"] = {k: v is not None for k, v in result["features"].items()}
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=tuple(PERIODS), default="1h")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--progress", action="store_true", help="Progress on stderr; JSON stays on stdout")
    args = parser.parse_args()

    def report(done, total, section, success):
        print(f"[{done}/{total}] {section}: {'OK' if success else 'unavailable'}", file=sys.stderr, flush=True)

    try:
        result = collect_market(args.asset, args.interval, args.limit, timeout=args.timeout,
                                progress=report if args.progress else None)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summarize(result) if args.summary else result,
                     default=json_value, indent=2, allow_nan=False))
    return int(result["status"] == "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())

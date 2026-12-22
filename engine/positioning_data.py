"""Fear & Greed: historical funding and account positioning, read-only."""
from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal

from market_data import UTC, MarketDataError, number, utc_ms, json_value
from futures_data import BinanceFutures
from bybit_data import BybitData, OI_INTERVALS
from normalization import historical_context, PERIODS

VERSION = "0.1.0"
TOLERANCE = Decimal("0.001")  # Fraction tolerance for rounded account shares.


def _timestamp(value):
    if isinstance(value, bool) or number(value) != int(value) or int(value) <= 0:
        raise ValueError("Invalid timestamp")
    return utc_ms(value)


def _ordered(rows, cutoff):
    if not rows:
        raise ValueError("Empty history")
    rows.sort(key=lambda x: x["observed_at"])
    if any(a["observed_at"] == b["observed_at"] for a, b in zip(rows, rows[1:])):
        raise ValueError("Duplicate timestamps")
    if rows[-1]["observed_at"] > cutoff:
        raise ValueError("Observation after retrieval cutoff")
    return rows


def parse_funding(raw, source, symbol, received_at):
    if not isinstance(raw, list):
        raise ValueError("Invalid funding history")
    rows = []
    for row in raw:
        if row["symbol"] != symbol:
            raise ValueError("Unexpected funding symbol")
        if row.get("rateType", "Regular") != "Regular":
            raise ValueError("Unexpected nonregular funding rate")
        key = "fundingTime" if source == "binance" else "fundingRateTimestamp"
        rows.append({"observed_at": _timestamp(row[key]),
                     "rate_fraction": number(row["fundingRate"])})
    return _ordered(rows, received_at)


def parse_accounts(raw, source, symbol, received_at):
    if not isinstance(raw, list):
        raise ValueError("Invalid account history")
    rows = []
    for row in raw:
        if row["symbol"] != symbol:
            raise ValueError("Unexpected account symbol")
        keys = ("longAccount", "shortAccount") if source == "binance" else ("buyRatio", "sellRatio")
        long, short = (number(row[k]) for k in keys)
        if not (0 <= long <= 1 and 0 <= short <= 1) or abs(long + short - 1) > TOLERANCE:
            raise ValueError("Inconsistent account shares")
        ratio = long / short if short else None
        reported = number(row["longShortRatio"]) if "longShortRatio" in row else None
        if reported is not None and reported < 0:
            raise ValueError("Negative reported ratio")
        # Exchange examples may be inconsistent; keep source ratio and flag discrepancy.
        mismatch = reported is not None and (ratio is None or abs(reported * short - long) > TOLERANCE)
        rows.append({"observed_at": _timestamp(row["timestamp"]),
                     "long_fraction": long, "short_fraction": short,
                     "long_short_ratio": ratio, "reported_ratio": reported,
                     "ratio_mismatch": mismatch,
                     "account_imbalance": (long - short) / (long + short)})
    return _ordered(rows, received_at)


def funding_features(rows, limit):
    rates = [r["rate_fraction"] for r in rows]
    gaps = [(b["observed_at"] - a["observed_at"]).total_seconds() / 3600
            for a, b in zip(rows, rows[1:])]
    warnings = []
    if len(rows) < limit:
        warnings.append("shorter_than_requested_history")
    if len(set(gaps)) > 1:
        warnings.append("varying_observed_gaps_or_missing_settlements")
    if not gaps:
        warnings.append("settlement_spacing_unknown")
    # Do not infer settlement frequency or compare per-event rates across venues.
    return {"latest_rate_pct": rates[-1] * 100,
            "change_percentage_points": (rates[-1] - rates[-2]) * 100 if len(rates) > 1 else None,
            "observed_gap_hours": sorted(set(gaps)),
            "mean_event_rate_pct": sum(rates) / len(rates) * 100,
            "positive_event_share_pct": Decimal(100) * sum(r > 0 for r in rates) / len(rates),
            "historical_context_per_event": historical_context(rates[-1], rates[:-1]),
            "reference_basis": "per_settlement_event_not_time_normalized",
            "warnings": warnings}


def account_features(rows, period, limit):
    last = rows[-1]
    values = [r["account_imbalance"] for r in rows]
    step = PERIODS[period]
    gaps = [(b["observed_at"] - a["observed_at"]).total_seconds() for a, b in zip(rows, rows[1:])]
    warnings = []
    if len(rows) < limit:
        warnings.append("shorter_than_requested_history")
    if any(g != step for g in gaps):
        warnings.append("irregular_or_missing_account_intervals")
    if any(r["ratio_mismatch"] for r in rows):
        warnings.append("reported_ratio_inconsistent_with_shares")
    if last["long_short_ratio"] is None:
        warnings.append("zero_short_share_ratio_undefined")
    return {"long_accounts_pct": last["long_fraction"] * 100,
            "short_accounts_pct": last["short_fraction"] * 100,
            "long_short_ratio": last["long_short_ratio"],
            "account_imbalance": values[-1],
            "long_share_change_pp": (last["long_fraction"] - rows[-2]["long_fraction"]) * 100
            if gaps and gaps[-1] == step else None,
            "historical_context": historical_context(values[-1], values[:-1]),
            "warnings": warnings}


def collect(asset="BTC", period="1h", limit=100, timeout=8, *, binance=None, bybit=None):
    if asset not in ("BTC", "ETH") or period not in OI_INTERVALS:
        raise ValueError("Unsupported asset or period")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Limit must be in 1..200")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid timeout")
    binance = binance if binance is not None else BinanceFutures(timeout=timeout)
    bybit = bybit if bybit is not None else BybitData(timeout=timeout)
    symbol = asset + "USDT"
    common = {"symbol": symbol, "limit": limit}
    linear = {**common, "category": "linear"}
    started = datetime.now(UTC)

    def request(source, kind):
        if source == "binance":
            path = "/fapi/v1/fundingRate" if kind == "funding" else "/futures/data/globalLongShortAccountRatio"
            params = common.copy() if kind == "funding" else {**common, "period": period}
            raw = binance._get(path, params)
            received = datetime.now(UTC)
        else:
            path = "/v5/market/funding/history" if kind == "funding" else "/v5/market/account-ratio"
            params = linear.copy() if kind == "funding" else {**linear, "period": OI_INTERVALS[period]}
            result, server_time, received = bybit._response(path, params)
            if kind == "funding" and result.get("category") != "linear":
                raise ValueError("Unexpected funding category")
            if result.get("category", "linear") != "linear" or result.get("symbol", symbol) != symbol:
                raise ValueError("Unexpected Bybit market or symbol")
            raw = result["list"]
        rows = (parse_funding if kind == "funding" else parse_accounts)(raw, source, symbol, received)
        rows = rows[-limit:]
        features = funding_features(rows, limit) if kind == "funding" else account_features(rows, period, limit)
        return {"source": source, "market": "usdt_perpetual", "symbol": symbol,
                "kind": kind, "received_at": received, "observations": len(rows),
                "latest_observed_at": rows[-1]["observed_at"],
                "latest_age_seconds": (received - rows[-1]["observed_at"]).total_seconds(),
                "period": period if kind == "accounts" else None,
                "features": features, "history": rows}

    data, errors = {}, {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {pool.submit(request, s, k): f"{s}_{k}" for s in ("binance", "bybit") for k in ("funding", "accounts")}
        for task in as_completed(tasks):
            name = tasks[task]
            try:
                data[name] = task.result()
            except (MarketDataError, ValueError, TypeError, KeyError, ArithmeticError, OSError) as exc:
                errors[name] = f"{type(exc).__name__}: {exc}"
    n = len(data)
    return {"version": VERSION, "asset": asset, "account_period": period, "requested_limit": limit,
            "started_at": started, "finished_at": datetime.now(UTC),
            "status": "complete" if n == 4 else "partial" if n else "unavailable",
            "available_sections": n, "requested_sections": 4, "data": data, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=tuple(OI_INTERVALS), default="1h")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=8)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        result = collect(args.asset, args.interval, args.limit, args.timeout)
    except ValueError as exc:
        parser.error(str(exc))
    if args.summary:
        for section in result["data"].values():
            section.pop("history")
    print(json.dumps(result, default=json_value, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

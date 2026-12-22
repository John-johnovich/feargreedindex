"""Fear & Greed: one on-demand observation, not a trained forecast."""
from __future__ import annotations

import argparse
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from time import monotonic

import market_collector
import orderbook_data
import liquidation_data
import positioning_data
import technical_indicators
import macro_data
import news_data
from market_data import BinanceSpot, UTC, json_value
from normalization import PERIODS

VERSION = "0.1.0"
# Counts refer to the existing module contracts, not independent information.
REQUESTED = {"market": 11, "orderbooks": 4, "liquidations": 3,
             "positioning": 4, "macro": 10, "news": 5, "technical": 8}
DEFERRED = {"liquidation_map": "provider_request_failed_deferred",
            "macro_calendar": "not_integrated", "etf_flows": "not_integrated",
            "social_sentiment": "not_integrated", "historical_model": "not_trained"}


class SharedSpotHistory:
    """Fetch one long series; return the shorter requested suffix to the collector."""
    def __init__(self, client, history_limit):
        self.client = client
        self.history_limit = history_limit
        self.history = None

    def ticker(self, asset):
        return self.client.ticker(asset)

    def candles(self, asset, interval, limit):
        self.history = list(self.client.candles(asset, interval, max(limit, self.history_limit)))
        return self.history[-limit:]


def failed(name, reason):
    return {"status": "unavailable", "available_sections": 0,
            "requested_sections": REQUESTED[name], "errors": {name: reason}}


def checked(name, value):
    if not isinstance(value, dict):
        raise ValueError("Invalid module result")
    n, requested = value.get("available_sections"), value.get("requested_sections")
    if (type(n) is not int or type(requested) is not int or requested != REQUESTED[name]
            or not 0 <= n <= requested):
        raise ValueError("Unexpected section counts")
    status = value.get("status")
    if status not in ("complete", "partial", "unavailable") or (status == "complete" and n != requested) or (status == "unavailable" and n != 0) or (status == "partial" and not n):
        raise ValueError("Inconsistent module status")
    # Detect non-serializable or non-finite outputs at module boundary.
    json.dumps(value, default=json_value, allow_nan=False)
    return value


def collect_snapshot(asset="BTC", interval="1h", limit=100, *, technical_limit=400,
                     book_limit=500, macro_days=180, timeout=8.0, news_db=None,
                     progress=None, spot=None, overrides=None):
    """Run existing collectors concurrently, keep partial results and provenance.

    Overrides are zero-argument jobs for offline tests. They do not replace
    or modify any existing module. The per-operation timeout is NOT a deadline.
    """
    if asset not in ("BTC", "ETH") or interval not in PERIODS:
        raise ValueError("Unsupported asset or interval")
    if type(limit) is not int or not 4 <= limit <= 200:
        raise ValueError("limit must be 4..200")
    if type(technical_limit) is not int or not 201 <= technical_limit <= 999:
        raise ValueError("technical_limit must be 201..999")
    if book_limit not in orderbook_data.LIMITS or type(book_limit) is not int:
        raise ValueError("Unsupported book_limit")
    if type(macro_days) is not int or not 30 <= macro_days <= 365:
        raise ValueError("macro_days must be 30..365")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise ValueError("timeout must be positive and at most 60 seconds")
    shared = SharedSpotHistory(spot if spot is not None else BinanceSpot(timeout=timeout), technical_limit)
    jobs = {
        "market": lambda: market_collector.collect_market(asset, interval, limit, timeout=timeout, spot=shared),
        "orderbooks": lambda: orderbook_data.collect_orderbooks(asset, book_limit, timeout=timeout),
        "liquidations": lambda: liquidation_data.collect_liquidations(asset, 24, timeout=timeout),
        "positioning": lambda: positioning_data.collect(asset, interval, limit, timeout),
        "macro": lambda: macro_data.collect(macro_days, timeout),
        "news": lambda: news_data.collect(timeout),
    }
    overrides = overrides or {}
    if set(overrides) - set(jobs):
        raise ValueError("Unknown override")
    jobs.update(overrides)
    started, tick = datetime.now(UTC), monotonic()
    blocks, timings = {}, {}

    def run(name, job):
        start = monotonic()
        try:
            result = checked(name, job())
        except Exception as exc:
            # Do not leak arbitrary exception strings that may contain credentials.
            result = failed(name, type(exc).__name__)
        return result, round(monotonic() - start, 3)

    # Bound outer fan-out; existing adapters have their own inner workers.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(run, name, job): name for name, job in jobs.items()}
        for future in as_completed(futures):
            name = futures[future]
            blocks[name], timings[name] = future.result()
            if progress:
                progress(len(blocks), len(REQUESTED), name, blocks[name]["status"])

    def technical():
        if not shared.history:
            return failed("technical", "missing_binance_spot_history")
        result = technical_indicators.technical_features(shared.history, expected_count=technical_limit)
        return result

    blocks["technical"], timings["technical"] = run("technical", technical)
    # Retain the full series even if the indicator computation fails.
    if shared.history:
        blocks["technical"]["history"] = [asdict(row) for row in shared.history]
    if progress:
        progress(len(blocks), len(REQUESTED), "technical", blocks["technical"]["status"])
    archive = None
    archive_error = None
    if news_db is not None:
        try:
            records = blocks["news"].get("records")
            if records is None:
                raise ValueError("No news records available")
            archive = news_data.archive_records(news_db, records)
        except Exception as exc:
            archive_error = type(exc).__name__
    blocks = {name: blocks[name] for name in REQUESTED}
    raw_names = [name for name in REQUESTED if name != "technical"]
    available = sum(blocks[name]["available_sections"] for name in raw_names)
    requested = sum(REQUESTED[name] for name in raw_names)
    complete = all(b["status"] == "complete" for b in blocks.values())
    market_feature_status = blocks["market"].get("feature_status", "unavailable")
    book_features = blocks["orderbooks"].get("available_features", 0)
    complete = complete and market_feature_status == "complete" and book_features == 4 and archive_error is None
    status = "complete" if complete else "partial" if available else "unavailable"
    warnings = ["section_counts_not_model_coverage", "sources_not_time_synchronized",
                "daily_macro_not_live_prices", "news_tags_not_sentiment",
                "no_global_deadline_or_cache", "no_calibrated_forecast",
                "check_provider_rights_before_commercial_or_ai_use"]
    if archive_error:
        warnings.append("news_archive_failed")
    result = {"version": VERSION, "asset": asset, "interval": interval,
              "started_at": started, "completed_at": datetime.now(UTC),
              "elapsed_seconds": round(monotonic() - tick, 3), "status": status,
              "available_sections": available, "requested_sections": requested,
              "technical_sections": {"available": blocks["technical"]["available_sections"], "requested": REQUESTED["technical"]},
              "market_features": {"status": market_feature_status, "available": blocks["market"].get("available_features", 0)},
              "orderbook_features": {"available": book_features, "requested": 4},
              "analysis": {"status": "not_trained", "scores": None, "coverage_pct": None},
              "deferred": dict(DEFERRED), "warnings": warnings,
              "blocks": blocks, "block_elapsed_seconds": timings}
    if news_db is not None:
        result["news_archive"] = archive
        result["news_archive_error"] = archive_error
    return result


def summarize(result):
    out = {k: v for k, v in result.items() if k != "blocks"}
    out["blocks"] = {name: {k: b[k] for k in ("status", "available_sections", "requested_sections", "errors", "feature_errors", "age_warning_sections", "headline_versions") if k in b}
                     for name, b in result["blocks"].items()}
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    p.add_argument("--interval", choices=tuple(PERIODS), default="1h")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--technical-limit", type=int, default=400)
    p.add_argument("--book-limit", type=int, default=500)
    p.add_argument("--macro-days", type=int, default=180)
    p.add_argument("--timeout", type=float, default=8)
    p.add_argument("--news-db", type=Path)
    p.add_argument("--output", type=Path, help="Write full snapshot to a new JSON file")
    p.add_argument("--summary", action="store_true")
    p.add_argument("--progress", action="store_true")
    args = p.parse_args()
    def report(done, total, name, status):
        print(f"[{done}/{total}] {name}: {status}", file=sys.stderr, flush=True)
    try:
        result = collect_snapshot(args.asset, args.interval, args.limit,
            technical_limit=args.technical_limit, book_limit=args.book_limit,
            macro_days=args.macro_days, timeout=args.timeout, news_db=args.news_db,
            progress=report if args.progress else None)
        if args.output:
            # Exclusive creation prevents overwriting past research observations.
            with args.output.open("x", encoding="utf-8") as f:
                json.dump(result, f, default=json_value, ensure_ascii=False, allow_nan=False, indent=2)
        print(json.dumps(summarize(result) if args.summary else result,
                         default=json_value, ensure_ascii=False, allow_nan=False, indent=2))
    except (ValueError, OSError) as exc:
        p.error(str(exc))
    return 0 if result["available_sections"] else 1


if __name__ == "__main__":
    sys.exit(main())

"""Fear & Greed on-demand evidence pipeline. Research preview, not a trade signal."""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from behavioral_features import FEATURE_NAMES, build_features
from historical_analogs import AnalogIndex, LiveQuery, read_dataset
from historical_data import decode, ms, identity
from market_data import json_value, utc_ms

VERSION = "0.1.0"
HOUR_MS = 3_600_000
MIN_SECTION_PCT = 30.0
SIDES = ("long", "short")
MODULES = ("market", "orderbooks", "liquidations", "positioning", "macro", "news", "technical")


def json_text(value):
    return json.dumps(value, default=json_value, ensure_ascii=False, allow_nan=False)


def utc(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime):
        raise ValueError("Expected UTC timestamp")
    ms(dt)  # validates aware UTC
    return dt


def discover(asset, root=Path(".")):
    matches = []
    for p in sorted(Path(root).glob("*.jsonl")):
        try:
            with p.open(encoding="utf-8") as file:
                row = json.loads(file.readline())
            if isinstance(row, dict) and {"dataset_version", "feature_version", "outcome_version",
                    "outcome_config", "split"} <= set(row) and tuple(row.get(k) for k in
                    ("source", "market", "symbol", "interval")) == identity(asset, "1h"):
                matches.append(p)
        except (OSError, ValueError):
            continue
    if len(matches) != 1:
        raise ValueError("Expected one matching research_dataset JSONL; specify --dataset FILE")
    return matches[0]


def section_summary(snapshot, asset):
    if snapshot.get("asset") != asset or snapshot.get("interval") != "1h":
        raise ValueError("Snapshot asset/interval mismatch")
    started, completed = utc(snapshot["started_at"]), utc(snapshot["completed_at"])
    if completed < started:
        raise ValueError("Snapshot timestamps reversed")
    available, requested = snapshot["available_sections"], snapshot["requested_sections"]
    if (type(available) is not int or type(requested) is not int or
            not 0 <= available <= requested or requested == 0):
        raise ValueError("Invalid snapshot section counts")
    if not isinstance(snapshot.get("blocks"), dict):
        raise ValueError("Missing snapshot blocks")
    pct = 100 * available / requested
    blocks = {}
    for name in MODULES:
        b = snapshot["blocks"].get(name) or {}
        blocks[name] = {k: b[k] for k in ("status", "available_sections", "requested_sections",
                 "errors", "feature_errors", "age_warning_sections", "warnings") if k in b}
        blocks[name].setdefault("status", "unavailable")
    return {"status": snapshot.get("status"), "started_at": started, "completed_at": completed,
            "available_sections": available, "requested_sections": requested,
            "section_availability_pct": pct, "below_section_threshold": pct < MIN_SECTION_PCT,
            "blocks": blocks, "warnings": snapshot.get("warnings", []),
            "deferred": snapshot.get("deferred", {})}



def market_observations(snapshot):
    """Preserve source, units and timestamps of selected observed metrics.
    Values are not classified or assumed to be synchronous or predictive.
    """
    market = snapshot["blocks"].get("market") or {}
    raw = market.get("data") or {}
    features = market.get("features") or {}
    fields = {
        "binance.spot_ticker": ("price", "change_24h_pct", "window_close_time", "received_at"),
        "binance.funding": ("last_funding_rate", "mark_price", "index_price", "observed_at", "received_at", "next_funding_time"),
        "binance.open_interest": ("quantity_base", "notional_quote", "observed_at", "received_at"),
        "binance.spot_flow": ("cvd_base", "cvd_quote", "window_start", "window_end", "count", "warnings"),
        "binance.futures_flow": ("cvd_base", "cvd_quote", "window_start", "window_end", "count", "warnings"),
        "binance.oi": ("last_change_pct", "window_change_pct", "observed_at", "count", "warnings"),
        "bybit.oi": ("last_change_pct", "window_change_pct", "observed_at", "count", "warnings"),
    }
    result = {}
    for name, keys in fields.items():
        observation = raw.get(name) if name in raw else features.get(name)
        if isinstance(observation, dict):
            result[name] = {k: observation[k] for k in ("source", "market", "symbol", *keys) if k in observation}
        else:
            result[name] = None
    return result

def current_query(snapshot, asset, as_of):
    """Reuse raw Binance perpetual candles; no additional API requests."""
    rows = ((snapshot["blocks"].get("market") or {}).get("data") or {}).get("binance.futures_candles")
    result = {"status": "missing_candles", "feature_count": 0, "requested_features": len(FEATURE_NAMES)}
    if not rows:
        return result, None
    if not isinstance(rows, list):
        raise ValueError("Invalid candle list")
    candles = [decode(json_text(row)) for row in rows]
    key = identity(asset, "1h")
    for c in candles:
        if (c.source, c.market, c.symbol, c.interval) != key:
            raise ValueError("Candle instrument mismatch")
        opened, closed, received = ms(c.open_time), ms(c.close_time), ms(c.received_at)
        if opened % HOUR_MS or not closed < received <= ms(as_of):
            raise ValueError("Misaligned, unclosed or not yet received candle")
    features, diag = build_features(candles, as_of=as_of)
    decision = ms(candles[-1].close_time) + 1
    result.update(last_candle_close_utc=candles[-1].close_time.isoformat(),
                  bars=len(candles), diagnostics=diag,
                  age_seconds=(ms(as_of)-decision)/1000,
                  expected_decision_utc=utc_ms((ms(as_of)//HOUR_MS)*HOUR_MS).isoformat())
    if decision != (ms(as_of)//HOUR_MS)*HOUR_MS:
        result["status"] = "stale_candles"
        return result, None
    if not features or ms(features[-1]["idealized_available_after_utc"]) != decision:
        result["status"] = "insufficient_contiguous_history"
        return result, None
    row = features[-1]
    values = tuple(row["features"][n] for n in FEATURE_NAMES)
    result.update(status="computed", feature_count=sum(v is not None for v in values),
                  decision_utc=row["idealized_available_after_utc"],
                  window_start_utc=row["window_start_utc"], features=row["features"])
    return result, LiveQuery(ms(row["window_start_utc"]), decision, values)


def analog_evidence(query, asset, dataset=None, *, root=Path(".")):
    base = {"status": "unavailable", "semantics": "historical_target_frequency_not_calibrated_probability",
            "scoring_allowed": False}
    if query is None:
        return dict(base, status="no_current_feature_window")
    try:
        path = Path(dataset) if dataset is not None else discover(asset, root)
        metadata, train, validation, test_count = read_dataset(path)
        key, config = metadata
        if key != identity(asset, "1h"):
            raise ValueError("Dataset instrument mismatch")
        # Never fit a scaler to rows that mature in/after the live feature window.
        if max(r.maturity for r in train) > query.start:
            raise ValueError("Train history overlaps current feature window")
        # read_dataset parses validation for schema validation, but fits only train.
        index = AnalogIndex(train)
        threshold = config.stop_price_pct or config.target_price_pct
        estimate = index.query_live(query, has_stop=config.stop_price_pct is not None,
                                    risk_threshold=threshold if 0 < threshold < 100 else None)
        if "path_risk" in estimate:
            estimate["path_risk"]["threshold_basis"] = ("configured_stop" if config.stop_price_pct is not None
                                                        else "symmetric_target_reference")
        base.update(dataset=path.name, train_rows=len(train), validation_rows=len(validation),
                    reserved_test_rows=test_count, train_last_maturity_utc=utc_ms(index.last_maturity).isoformat(),
                    target={"horizon_bars": config.horizon_bars, "interval": "1h",
                            "target_roi_pct": config.target_roi_pct, "leverage": config.leverage,
                            "target_price_pct": config.target_price_pct, "stop_price_pct": config.stop_price_pct,
                            "entry_rule": "next_bar_open_hypothetical"},
                    algorithm={"k": 50, "min_analogs": 20, "min_features": 12, "train_only": True})
        base.update(estimate)
        return base
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        # Dataset errors remain local diagnostics; no missing module becomes zero.
        return dict(base, status="dataset_or_analog_error", reason=str(exc))


def analyze(snapshot, asset, *, dataset=None, root=Path("."), replay=False):
    market = section_summary(snapshot, asset)
    try:
        features, query = current_query(snapshot, asset, market["completed_at"])
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        features, query = {"status": "invalid_candles", "feature_count": 0,
                           "requested_features": len(FEATURE_NAMES), "reason": str(exc)}, None
    analogs = analog_evidence(query, asset, dataset, root=root)
    # These are evidence modules; no arbitrary fixed weights or fake calibrated outputs.
    research = {"behavioral_analogs": analogs,
                "author_knowledge": {"status": "research_only_not_connected_to_scoring"},
                "line_interactions": {"status": "research_only_pending_validation_reports"},
                "cross_market": {"status": "research_only_pending_validated_model"},
                "patterns": {"status": "research_only_pending_validated_model"}}
    warnings = ["section_availability_is_not_model_coverage",
                "unvalidated_evidence_not_aggregated", "no_calibrated_probability",
                "fees_funding_slippage_and_execution_not_modeled"]
    if market["below_section_threshold"]:
        warnings.append("low_market_section_availability")
    if features["status"] != "computed":
        warnings.append("current_behavioral_window_unavailable")
    if replay:
        warnings.append("replayed_snapshot_not_live")
    return {"version": VERSION, "asset": asset, "interval": "1h",
            "mode": "snapshot_replay" if replay else "on_demand",
            "status": "research_preview" if analogs["status"] == "computed" else "partial_evidence",
            "market": market, "market_observations": market_observations(snapshot),
            "features": features, "research": research,
            "analysis": {"status": "not_calibrated", "long": None, "short": None,
                         "coverage_pct": None, "scoring_allowed": False},
            "warnings": warnings, "snapshot": snapshot}


def summary(report):
    result = {k: v for k, v in report.items() if k != "snapshot"}
    result["features"] = {k: v for k, v in report["features"].items() if k != "features"}
    result["research"] = dict(report["research"])
    result["research"]["behavioral_analogs"] = {
        k: v for k, v in report["research"]["behavioral_analogs"].items()
        if k not in ("neighbors", "used_features")}
    return result


def save(path, report, replace=False):
    path = Path(path)
    payload = json.dumps(report, default=json_value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if not replace:
        with path.open("x", encoding="utf-8") as file:
            file.write(payload)
        return
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".fg-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(payload)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--dataset", type=Path)
    parser.add_argument("--snapshot", type=Path, help="Full JSON snapshot, not --summary")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--timeout", type=float, default=8.0)
    args = parser.parse_args()
    try:
        if args.output is not None and args.output.exists() and not args.replace:
            raise ValueError("Output already exists; select another name or pass --replace")
        if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60:
            raise ValueError("timeout must be in (0, 60] seconds per request")
        if args.snapshot:
            snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
            # Accept a previously saved full report, or raw market_snapshot JSON.
            if isinstance(snapshot, dict) and "snapshot" in snapshot:
                snapshot = snapshot["snapshot"]
        else:
            from market_snapshot import collect_snapshot
            def progress(done, total, name, status):
                print(f"[{done}/{total}] {name}: {status}", file=sys.stderr, flush=True)
            snapshot = collect_snapshot(args.asset, "1h", 100, timeout=args.timeout, progress=progress)
        report = analyze(snapshot, args.asset, dataset=args.dataset, replay=bool(args.snapshot))
        if args.output:
            save(args.output, report, args.replace)
        print(json.dumps(summary(report), default=json_value, indent=2, ensure_ascii=False, allow_nan=False))
        return 0
    except (OSError, ImportError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        print(f"Live analysis: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

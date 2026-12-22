"""Fear & Greed: reported liquidation history, not a predicted liquidation map."""
from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from market_data import MarketDataError, json_value

VERSION = "0.1.0"
UTC = timezone.utc
BASE_URL = "https://api.blockmetric.io/v1"
WINDOWS = (1, 3, 6, 12, 24)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward authentication headers to a different URL.


def amount(value):
    if isinstance(value, bool):
        raise ValueError("Invalid liquidation amount")
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError("Invalid liquidation amount")
    return n


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Expected ISO timestamp")
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Timestamp must include time zone")
    return t.astimezone(UTC)


def split_amounts(long_usd, short_usd):
    """Positive imbalance = more reported LONG liquidations, not a LONG signal."""
    long_usd, short_usd = amount(long_usd), amount(short_usd)
    total = long_usd + short_usd
    return {"long_usd": long_usd, "short_usd": short_usd, "total_usd": total,
            "long_share_pct": 100 * long_usd / total if total else None,
            "imbalance": (long_usd - short_usd) / total if total else None}


class BlockmetricLiquidations:
    def __init__(self, *, api_key=None, timeout=8.0, transport=None):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Timeout must be positive and finite")
        self.key = (os.getenv("BLOCKMETRIC_API_KEY", "") if api_key is None else api_key).strip()
        self.timeout = timeout
        self._get = transport or self._request

    def _request(self, path, params):
        headers = {"Accept": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        else:
            headers["X-Blockmetric-Access"] = "public"
        request = Request(BASE_URL + path + "?" + urlencode(params), headers=headers)
        try:
            with build_opener(NoRedirect()).open(request, timeout=self.timeout) as response:
                return json.load(response, parse_float=Decimal)
        except HTTPError as exc:
            # Do not log response bodies, request headers or credentials.
            raise MarketDataError(f"Blockmetric HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise MarketDataError("Blockmetric request failed") from exc

    def summary(self, asset, hours):
        return self._get("/liquidations/summary", {"coin": asset, "hours": hours})


def parse_totals(data):
    total = split_amounts(data["longUsd"], data["shortUsd"])
    reported = amount(data["totalUsd"])
    # Provider may round each aggregate independently to cents.
    if abs(reported - total["total_usd"]) > Decimal("0.02"):
        raise ValueError("Inconsistent reported total")
    total["reported_total_usd"] = reported
    count = data["count"]
    if type(count) is not int or count < 0:
        raise ValueError("Invalid liquidation count")
    total["reported_count"] = count
    return total


def parse_venues(data):
    venues = data["byVenue"]
    if not isinstance(venues, list):
        raise ValueError("Invalid venues")
    result = {}
    for row in venues:
        name = row["venue"]
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("Invalid or duplicate venue")
        result[name] = split_amounts(row["longUsd"], row["shortUsd"])
    return result


def parse_series(rows):
    if not isinstance(rows, list):
        raise ValueError("Invalid hourly series")
    result = {}
    for row in rows:
        t = timestamp(row["t"])
        if t != t.replace(minute=0, second=0, microsecond=0) or t in result:
            raise ValueError("Unaligned or duplicate hour")
        l, s = row["longUsd"], row["shortUsd"]
        if l is None or s is None or row.get("partial") is not None:
            # Partial venue coverage is not equivalent to an all-venue observation.
            result[t] = None
        else:
            result[t] = split_amounts(l, s)
    return result


def closed_windows(series, as_of, hours, *, covered_since=None):
    """Trailing complete UTC hours only; no zero-filling or partial-hour sums."""
    end = as_of.replace(minute=0, second=0, microsecond=0)
    # The rolling request may start partway through its earliest UTC hour.
    start = as_of - timedelta(hours=hours)
    if covered_since is not None:
        start = max(start, covered_since)
    result = {}
    for n in WINDOWS:
        if n >= hours:  # conservatively reserve one hour for the rolling boundary
            continue
        expected = [end - timedelta(hours=i) for i in range(n, 0, -1)]
        usable = [series[t] for t in expected if t >= start and series.get(t) is not None]
        record = {"expected_hours": n, "covered_hours": len(usable),
                  "start_at": expected[0], "end_at_exclusive": end,
                  "coverage_pct": 100 * len(usable) / n,
                  "status": "complete" if len(usable) == n else "partial" if usable else "unavailable",
                  "metrics": None}
        if len(usable) == n:
            record["metrics"] = split_amounts(sum(x["long_usd"] for x in usable),
                                              sum(x["short_usd"] for x in usable))
        result[f"{n}h"] = record
    return result


def collect_liquidations(asset="BTC", hours=24, *, client=None, clock=None, timeout=8.0):
    asset = asset.upper()
    if asset not in ("BTC", "ETH") or type(hours) is not int or not 2 <= hours <= 720:
        raise ValueError("Use BTC or ETH and hours in 2..720")
    client = client or BlockmetricLiquidations(timeout=timeout)
    if hours > 24 and not client.key:
        raise ValueError("More than 24 hours requires a Blockmetric API key")
    clock = clock or (lambda: datetime.now(UTC))
    start = clock()
    tick = monotonic()
    sections = {"totals": None, "venues": None, "hourly_series": None}
    errors = {}
    warnings = ["reported_liquidations_not_market_total", "not_a_forecast_or_liquidation_map",
                "binance_stream_may_undercount", "check_provider_license_before_commercial_use"]
    metadata = {}
    windows = {}
    partial_rows = []
    actual_hours = None
    try:
        payload = client.summary(asset, hours)
        data, meta = payload["data"], payload["meta"]
        if not isinstance(data, dict) or not isinstance(meta, dict):
            raise ValueError("Invalid response envelope")
        actual_hours = data["hours"]
        if type(actual_hours) is not int or not 1 <= actual_hours <= hours:
            raise ValueError("Invalid returned lookback")
        if actual_hours != hours:
            warnings.append("provider_shortened_window")
        metadata = {k: meta[k] for k in ("sources", "restricted", "plan", "commercial",
                    "license", "attribution", "warnings", "delayMinutes", "updatedAt") if k in meta}
        metadata["coveredSince"] = data.get("coveredSince")
        metadata["latest_reported_event_at"] = data.get("updatedAt")
        # The most recent liquidation timestamp is not a provider heartbeat.
        for name, parser in (("totals", lambda: parse_totals(data)),
                             ("venues", lambda: parse_venues(data)),
                             ("hourly_series", lambda: parse_series(data["series"]))):
            try:
                sections[name] = parser()
            except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
                errors[name] = "Invalid or missing provider section"
        if sections["hourly_series"] is not None:
            try:
                covered = timestamp(data["coveredSince"]) if data.get("coveredSince") else None
                windows = closed_windows(sections["hourly_series"], start, actual_hours,
                                         covered_since=covered)
                if any(w["status"] != "complete" for w in windows.values()):
                    warnings.append("incomplete_hourly_coverage")
            except (ValueError, TypeError, OverflowError):
                errors["windows"] = "Invalid coverage metadata"
            # Retain original partial observations for research, never as full-venue totals.
            partial_rows = [row for row in data["series"] if row.get("partial") is not None]
            sections["hourly_series"] = [{"hour_start": t, "metrics": v}
                                          for t, v in sorted(sections["hourly_series"].items())]
    except (MarketDataError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
        errors["provider"] = str(exc) if isinstance(exc, MarketDataError) else "Invalid provider response"
    available = sum(v is not None for v in sections.values())
    return {"version": VERSION, "source": "blockmetric", "asset": asset, "unit": "USD",
            "scope": "provider_reported_coin_all_venues_not_pair_specific",
            "status": "complete" if available == 3 else "partial" if available else "unavailable",
            "available_sections": available, "requested_sections": 3,
            "requested_hours": hours, "reported_hours": actual_hours, "started_at": start,
            "received_at": clock(), "elapsed_ms": round((monotonic() - tick) * 1000, 1),
            "data": sections, "partial_hourly_observations": partial_rows,
            "closed_windows": windows, "metadata": metadata,
            "warnings": warnings, "errors": errors}


def summarize(result):
    out = {k: v for k, v in result.items() if k not in ("data", "metadata", "partial_hourly_observations")}
    out["totals"] = result["data"]["totals"]
    out["available_venues"] = sorted(result["data"]["venues"] or {})
    out["hourly_rows"] = len(result["data"]["hourly_series"] or [])
    out["partial_hourly_rows"] = len(result["partial_hourly_observations"])
    out["metadata"] = result["metadata"]
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        result = collect_liquidations(args.asset, args.hours, timeout=args.timeout)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summarize(result) if args.summary else result,
                     default=json_value, indent=2, allow_nan=False))
    return int(result["status"] == "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())

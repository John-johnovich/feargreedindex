"""Fear & Greed: daily macro observations, not executable quotes or trading signals.
Direct ECB, US Treasury, NY Fed, and XAUS data; rights review before reuse.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import statistics
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

VERSION = "0.1.0"


@dataclass(frozen=True)
class Series:
    provider: str
    symbol: str
    unit: str
    kind: str = "price"
    max_age_days: int = 4  # provisional observation-age warning, not release SLA


SERIES = {
    "dxy": Series("xaus", "dxy", "index"),
    "usdjpy": Series("ecb", "EXR.D.USD+JPY.EUR.SP00.A", "JPY/USD"),
    "sp500": Series("xaus", "sp500", "index"),
    "nasdaq": Series("xaus", "nasdaq", "index"),
    "oil": Series("xaus", "oil", "USD/barrel"),
    "gold": Series("xaus", "xau", "USD/troy_oz"),
    "silver": Series("xaus", "silver", "USD/troy_oz"),
    "fed_effective": Series("nyfed", "EFFR", "percent", "rate"),
    "us2y": Series("treasury", "BC_2YEAR", "percent", "rate"),
    "us10y": Series("treasury", "BC_10YEAR", "percent", "rate"),
}


def number(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a numeric observation")
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("non-finite observation")
    return n


def fetch(url: str, timeout: float) -> bytes:
    req = Request(url, headers={"User-Agent": "FearGreedPersonalResearch/0.1", "Accept": "application/json,text/csv,application/xml,text/xml"})
    try:
        with urlopen(req, timeout=timeout) as response:
            body = response.read(2_000_001)
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"network: {type(exc).__name__}: {exc}") from exc
    if len(body) > 2_000_000:
        raise ValueError("response too large")
    return body


def ecb_url(start, end):
    return "https://data-api.ecb.europa.eu/service/data/EXR/D.USD+JPY.EUR.SP00.A?" + urlencode({
        "startPeriod": start.isoformat(), "endPeriod": end.isoformat(), "format": "csvdata"})


def parse_ecb(body, start, end):
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")))
    if not {"CURRENCY", "TIME_PERIOD", "OBS_VALUE"}.issubset(reader.fieldnames or []):
        raise ValueError("unexpected ECB CSV header")
    pairs = {"USD": {}, "JPY": {}}
    for row in reader:
        c, d = row["CURRENCY"], date.fromisoformat(row["TIME_PERIOD"])
        if c not in pairs or not start <= d <= end:
            continue
        if row.get("CURRENCY_DENOM", "EUR") != "EUR":
            raise ValueError("unexpected ECB denominator")
        if d in pairs[c]:
            raise ValueError("duplicate ECB observation")
        raw = (row["OBS_VALUE"] or "").strip()
        value = number(raw) if raw else None
        if value is not None and value <= 0:
            raise ValueError("non-positive FX rate")
        pairs[c][d] = value
    rows, missing = [], []
    for d in sorted(pairs["USD"].keys() | pairs["JPY"].keys()):
        usd, jpy = pairs["USD"].get(d), pairs["JPY"].get(d)
        if usd is None or jpy is None:
            missing.append(d.isoformat())
        else:
            rows.append((d, jpy / usd))
    return rows, missing


def parse_effr(body, start, end):
    rows, missing, seen = [], [], set()
    for record in json.loads(body)["refRates"]:
        if record.get("type", "EFFR") != "EFFR":
            raise ValueError("unexpected NY Fed rate type")
        d = date.fromisoformat(record["effectiveDate"])
        if not start <= d <= end:
            continue
        if d in seen:
            raise ValueError("duplicate EFFR date")
        seen.add(d)
        if record.get("percentRate") is None:
            missing.append(d.isoformat())
        else:
            rows.append((d, number(record["percentRate"])))
    return sorted(rows), sorted(missing)


def parse_treasury(body, start, end):
    root = ET.fromstring(body)
    result = {"BC_2YEAR": ([], []), "BC_10YEAR": ([], [])}
    seen = set()
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "properties":
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child.text for child in node}
        d = date.fromisoformat(fields["NEW_DATE"][:10])
        if not start <= d <= end:
            continue
        if d in seen:
            raise ValueError("duplicate Treasury date")
        seen.add(d)
        for symbol, (rows, missing) in result.items():
            raw = fields.get(symbol)
            if raw is None or raw.strip() in ("", "N/A"):
                missing.append(d.isoformat())
            else:
                rows.append((d, number(raw)))
    return {k: (sorted(v[0]), sorted(v[1])) for k, v in result.items()}


def parse_chart(body: bytes, symbol: str, start: date, now: datetime):
    payload = json.loads(body)
    if payload.get("symbol") != symbol or payload.get("interval") != "1d":
        raise ValueError("unexpected XAUS symbol or interval")
    if payload.get("currency") != "USD":
        raise ValueError("unexpected XAUS quote currency")
    state = payload.get("data_state")
    if not isinstance(state, dict) or state.get("status") not in ("fresh", "stale"):
        raise ValueError("XAUS data unavailable or state unknown")
    rows, missing, seen = [], [], set()
    # Conservative: exclude today's bars and bars whose opening timestamp is <24h old.
    # Provider UTC date is a label, not a certified session close/publication time.
    for point in payload["points"]:
        stamp = datetime.fromtimestamp(number(point["t"]), timezone.utc)
        d = stamp.date()
        if d < start or d >= now.date() or stamp > now - timedelta(hours=24):
            continue
        if d in seen:
            raise ValueError("duplicate chart observation date")
        seen.add(d)
        if point.get("c") is None:
            missing.append(d.isoformat())
            continue
        n = number(point["c"])
        if n <= 0:
            raise ValueError("non-positive chart close")
        rows.append((d, n))
    return sorted(rows), sorted(missing), {
        "provider_state": state, "provider_updated_at": payload.get("updated_at"),
        "provider_label": payload.get("label"), "actual_range": payload.get("range"),
        "indicative_chart_not_certified_spot_benchmark": True,
    }


def chart_body(symbol: str, timeout: float, get=fetch):
    """Short local cache for XAUS fair-use; no credentials or project-file changes."""
    folder = Path(tempfile.gettempdir()) / "fear_greed_macro_cache_v1"
    path = folder / f"{symbol}_1y.json"
    try:
        age = time.time() - path.stat().st_mtime
        if 0 <= age < 60:
            return path.read_bytes(), True
    except OSError:
        pass
    url = "https://xaus.com/api/v1/chart?" + urlencode({"symbol": symbol, "range": "1y", "interval": "1d"})
    body = get(url, timeout)
    # Cache only a structurally valid provider response, not an outage response.
    try:
        payload = json.loads(body)
        if (payload.get("symbol") == symbol and payload.get("interval") == "1d"
                and payload.get("data_state", {}).get("status") in ("fresh", "stale")
                and payload.get("points")):
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
                temp.write(body)
                name = temp.name
            try:
                Path(name).replace(path)
            finally:
                Path(name).unlink(missing_ok=True)
    except (OSError, ValueError, AttributeError):
        pass
    return body, False


def features(rows, series: Series, now: datetime):
    if not rows:
        raise ValueError("no observations in requested period")
    d, x = rows[-1]
    history = [v for _, v in rows[:-1]][-60:]
    sigma = statistics.pstdev(history) if len(history) >= 20 else 0.0
    out = {"latest_date": d.isoformat(), "latest_value": x,
           "observation_age_days": (now.date() - d).days,
           "observations": len(rows), "first_date": rows[0][0].isoformat(),
           "zscore_prior_60_observations": (x - statistics.mean(history)) / sigma if sigma else None,
           "zscore_sample_size": len(history), "changes": {}}
    for n in (1, 5, 20):
        if len(rows) <= n:
            out["changes"][str(n)] = None
            continue
        old_date, old = rows[-n-1]
        change = (x - old) * 100 if series.kind == "rate" else (
            100 * (x / old - 1) if old > 0 and x > 0 else None)
        out["changes"][str(n)] = {
            "value": change, "unit": "basis_points" if series.kind == "rate" else "percent",
            "from_date": old_date.isoformat(), "calendar_days": (d - old_date).days,
        }
    # Observation age is not data publication latency; no intraday claim.
    out["age_warning"] = out["observation_age_days"] > series.max_age_days
    out["age_warning_threshold_days"] = series.max_age_days
    return out


def collect(days=180, timeout=8.0, *, get=fetch, now=None, chart_get=None):
    if not 30 <= days <= 365 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("days must be 30..365; timeout must be positive and finite")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("timezone-aware now required")
    now = now.astimezone(timezone.utc)
    start, end = now.date() - timedelta(days=days), now.date() - timedelta(days=1)
    started = time.monotonic()

    def make_section(series, rows, missing, extra):
        f = features(rows, series, now)
        if extra.get("provider_state", {}).get("status") == "stale":
            f["age_warning"] = True
        return {"provider": series.provider, "provider_symbol": series.symbol,
                "unit": series.unit, "frequency": "daily", "features": f,
                "missing_reported_dates": missing,
                "history": [{"date": d.isoformat(), "value": v} for d, v in rows], **extra}

    def one(series):
        extra = {}
        if series.provider == "ecb":
            rows, missing = parse_ecb(get(ecb_url(start, end), timeout), start, end)
            extra["method"] = "same_date_JPY_per_EUR_divided_by_USD_per_EUR"
        elif series.provider == "nyfed":
            url = "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?" + urlencode({
                "startDate": start.isoformat(), "endDate": end.isoformat()})
            rows, missing = parse_effr(get(url, timeout), start, end)
        else:
            body, cached = (chart_get or chart_body)(series.symbol, timeout, get)
            rows, missing, extra = parse_chart(body, series.symbol, start, now)
            extra["local_cache_hit"] = cached
        return make_section(series, rows, missing, extra)

    def treasury():
        # Fetch each calendar year once for both maturities; keep good years on failure.
        combined = {"BC_2YEAR": ([], []), "BC_10YEAR": ([], [])}
        year_errors = {}
        for year in range(start.year, end.year+1):
            url = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?" + urlencode({
                "data": "daily_treasury_yield_curve", "field_tdr_date_value": year})
            try:
                parsed = parse_treasury(get(url, timeout), max(start, date(year, 1, 1)), min(end, date(year, 12, 31)))
                if not any(rows or missing for rows, missing in parsed.values()):
                    raise ValueError("no Treasury observations in requested year window")
                for symbol, (rows, missing) in parsed.items():
                    combined[symbol][0].extend(rows)
                    combined[symbol][1].extend(missing)
            except Exception as exc:
                year_errors[str(year)] = f"{type(exc).__name__}: {str(exc)[:160]}"
        data, errors = {}, {}
        for key in ("us2y", "us10y"):
            series = SERIES[key]
            rows, missing = combined[series.symbol]
            try:
                data[key] = make_section(series, sorted(rows), sorted(missing), {"year_errors": year_errors})
            except Exception as exc:
                errors[key] = f"{exc}; year_errors={year_errors}"
        return data, errors

    data, errors = {}, {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = {pool.submit(one, s): key for key, s in SERIES.items() if s.provider != "treasury"}
        pending[pool.submit(treasury)] = "treasury_group"
        for future in as_completed(pending):
            key = pending[future]
            try:
                result = future.result()
                if key == "treasury_group":
                    data.update(result[0]); errors.update(result[1])
                else:
                    data[key] = result
            except Exception as exc:
                for k in (("us2y", "us10y") if key == "treasury_group" else (key,)):
                    errors[k] = f"{type(exc).__name__}: {str(exc)[:240]}"
    data = {k: data[k] for k in SERIES if k in data}
    return {"version": VERSION, "status": "complete" if len(data) == len(SERIES) and not any(v.get("year_errors") for v in data.values()) else "partial" if data else "unavailable",
            "available_sections": len(data), "requested_sections": len(SERIES),
            "as_of_utc": now.isoformat(), "requested_calendar_days": days,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "age_warning_sections": [k for k, v in data.items() if v["features"]["age_warning"]],
            "warnings": ["daily_observations_not_live_quotes", "observation_counts_not_calendar_days",
                         "no_historical_release_vintages_not_backtest_ready", "check_source_licenses_before_model_or_public_use", "xaus_symbols_and_upstream_labels_preserved",
                         "ecb_usdjpy_is_reference_cross_rate", "same_day_observations_excluded", "observation_age_is_not_publication_lag"],
            "data": data, "errors": errors}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days", type=int, default=180)
    p.add_argument("--timeout", type=float, default=8)
    p.add_argument("--summary", action="store_true")
    args = p.parse_args()
    try:
        result = collect(args.days, args.timeout)
    except ValueError as exc:
        p.error(str(exc))
    if args.summary:
        for section in result["data"].values():
            section.pop("history", None)
            section["missing_reported_count"] = len(section.pop("missing_reported_dates"))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["available_sections"] else 1


if __name__ == "__main__":
    sys.exit(main())

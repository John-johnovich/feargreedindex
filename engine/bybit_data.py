"""Fear & Greed: read-only Bybit V5 spot and USDT perpetual data."""
from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_data import MarketDataError, UTC, json_value, number, utc_ms
from normalization import PERIODS, oi_features

VERSION = "0.1.0"
BASE_URL = "https://api.bybit.com"
INTERVALS = {"5m": "5", "15m": "15", "30m": "30", "1h": "60", "4h": "240", "1d": "D"}
OI_INTERVALS = {"5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1d"}
MARKETS = {"spot": "spot", "linear": "usdt_perpetual"}


@dataclass(frozen=True)
class OHLCVCandle:
    source: str
    market: str
    symbol: str
    interval: str
    open_time: datetime
    close_time: datetime
    received_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal
    # Bybit REST klines do not supply taker buy volumes or trade counts.
    taker_buy_base_volume: None = None
    taker_buy_quote_volume: None = None
    trade_count: None = None


@dataclass(frozen=True)
class BybitOI:
    source: str
    market: str
    symbol: str
    quantity_base: Decimal
    observed_at: datetime
    received_at: datetime
    counting_basis: str = "both_sides"


class BybitData:
    def __init__(self, transport=None, timeout=8):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.timeout = timeout
        self._get = transport or self._request

    def _request(self, path, params):
        request = Request(BASE_URL + path + ("?" + urlencode(params) if params else ""),
                          headers={"Accept": "application/json", "User-Agent": "FearAndGreed/0.1"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            raise MarketDataError(f"Bybit HTTP {exc.code}") from exc
        except (URLError, OSError, ValueError) as exc:
            raise MarketDataError(f"Bybit request failed: {exc}") from exc

    @staticmethod
    def _symbol(asset):
        if asset not in ("BTC", "ETH"):
            raise ValueError("Initially supported assets: BTC, ETH")
        return asset + "USDT"

    def _response(self, path, params):
        raw = self._get(path, params)
        try:
            if raw["retCode"] != 0:
                raise MarketDataError(f"Bybit API {raw['retCode']}: {raw.get('retMsg', '')}")
            result = raw["result"]
            if not isinstance(result, dict):
                raise ValueError("Invalid result")
            return result, utc_ms(raw["time"]), datetime.now(UTC)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise MarketDataError("Invalid Bybit response envelope") from exc

    def _server_time(self):
        result, _, _ = self._response("/v5/market/time", {})
        try:
            return utc_ms(int(result["timeNano"]) // 1_000_000)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise MarketDataError("Invalid Bybit server time") from exc

    @staticmethod
    def _identity(result, category, symbol, *, ticker=False):
        if result["category"] != category or (not ticker and result["symbol"] != symbol):
            raise ValueError("Unexpected market or symbol")
        rows = result["list"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("Empty or invalid data list")
        return rows

    def ticker(self, asset, category="spot"):
        symbol = self._symbol(asset)
        if category not in MARKETS:
            raise ValueError("Unsupported category")
        result, observed, received = self._response("/v5/market/tickers", {"category": category, "symbol": symbol})
        try:
            rows = self._identity(result, category, symbol, ticker=True)
            if len(rows) != 1 or rows[0]["symbol"] != symbol:
                raise ValueError("Unexpected ticker symbol")
            row = rows[0]
            price, volume, turnover = map(number, (row["lastPrice"], row["volume24h"], row["turnover24h"]))
            if price <= 0 or min(volume, turnover) < 0:
                raise ValueError("Invalid price or volume")
            out = {"source": "bybit", "market": MARKETS[category], "symbol": symbol,
                   "price": price, "change_24h_pct": number(row["price24hPcnt"]) * 100,
                   "base_volume_24h": volume, "quote_volume_24h": turnover,
                   "response_time": observed, "received_at": received}
            if category == "linear":
                mark, index, oi, oi_value = map(number, (row["markPrice"], row["indexPrice"],
                                                         row["openInterest"], row["openInterestValue"]))
                if min(mark, index) <= 0 or min(oi, oi_value) < 0:
                    raise ValueError("Invalid derivatives data")
                hours = row.get("fundingIntervalHour")
                hours = int(hours) if hours not in (None, "") else None
                if hours is not None and hours <= 0:
                    raise ValueError("Invalid funding interval")
                out.update(mark_price=mark, index_price=index,
                           mark_index_spread_pct=(mark / index - 1) * 100,
                           funding_rate=number(row["fundingRate"]),  # fraction, not percent
                           funding_interval_hours=hours,
                           next_funding_time=utc_ms(row["nextFundingTime"]),
                           open_interest_base=oi, open_interest_quote=oi_value,
                           oi_counting_basis="both_sides")
            return out
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise MarketDataError("Invalid Bybit ticker") from exc

    def candles(self, asset, interval="1h", limit=100, category="spot"):
        symbol = self._symbol(asset)
        if category not in MARKETS or interval not in INTERVALS or not 1 <= limit <= 999:
            raise ValueError("Unsupported category, interval or limit")
        cutoff = self._server_time()
        result, _, received = self._response("/v5/market/kline", {"category": category, "symbol": symbol,
                                          "interval": INTERVALS[interval], "limit": limit + 1})
        step = timedelta(seconds=PERIODS[interval])
        try:
            rows = self._identity(result, category, symbol)
            candles = []
            for row in rows:
                if len(row) != 7:
                    raise ValueError("Unexpected kline schema")
                start = utc_ms(row[0])
                end = start + step - timedelta(milliseconds=1)
                if end >= cutoff:
                    continue
                o, h, low, c, v, q = map(number, row[1:])
                if not (0 < low <= min(o, c) <= max(o, c) <= h and min(v, q) >= 0):
                    raise ValueError("Invalid candle")
                candles.append(OHLCVCandle("bybit", MARKETS[category], symbol, interval,
                                            start, end, received, o, h, low, c, v, q))
            candles.sort(key=lambda c: c.open_time)
            if not candles or any(a.open_time >= b.open_time for a, b in zip(candles, candles[1:])):
                raise ValueError("Empty or duplicate candles")
            return candles[-limit:]
        except (KeyError, TypeError, ValueError, ArithmeticError, IndexError) as exc:
            raise MarketDataError("Invalid Bybit candle response") from exc

    def open_interest_history(self, asset, period="1h", limit=100):
        symbol = self._symbol(asset)
        if period not in OI_INTERVALS or not 2 <= limit <= 200:
            raise ValueError("Unsupported OI interval or limit outside 2..200")
        result, observed, received = self._response("/v5/market/open-interest", {
            "category": "linear", "symbol": symbol, "intervalTime": OI_INTERVALS[period], "limit": limit})
        try:
            rows = self._identity(result, "linear", symbol)
            history = [BybitOI("bybit", MARKETS["linear"], symbol, number(row["openInterest"]),
                               utc_ms(row["timestamp"]), received) for row in rows]
            history.sort(key=lambda r: r.observed_at)
            if any(r.quantity_base < 0 or r.observed_at > observed for r in history) or any(
                    a.observed_at >= b.observed_at for a, b in zip(history, history[1:])):
                raise ValueError("Invalid OI quantity or timestamp")
            return history
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise MarketDataError("Invalid Bybit OI history") from exc

    def oi_summary(self, asset, interval, limit):
        rows = self.open_interest_history(asset, interval, limit)
        result = oi_features(rows, interval, expected_count=limit)
        result["counting_basis"] = "both_sides"
        return {"features": result, "history": [asdict(row) for row in rows]}

    def snapshot(self, asset, interval="1h", limit=100):
        self._symbol(asset)
        if interval not in INTERVALS or not 4 <= limit <= 200:
            raise ValueError("Unsupported interval or limit outside 4..200")
        jobs = {"spot_ticker": lambda: self.ticker(asset, "spot"),
                "futures_ticker": lambda: self.ticker(asset, "linear"),
                "spot_candles": lambda: [asdict(c) for c in self.candles(asset, interval, limit, "spot")],
                "futures_candles": lambda: [asdict(c) for c in self.candles(asset, interval, limit, "linear")],
                "oi": lambda: self.oi_summary(asset, interval, limit)}
        data, errors = {}, {}
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            tasks = {name: pool.submit(job) for name, job in jobs.items()}
            for name, task in tasks.items():
                try:
                    data[name] = task.result()
                except (MarketDataError, OSError, ValueError, ArithmeticError) as exc:
                    data[name] = None
                    errors[name] = str(exc)
        count = len(jobs) - len(errors)
        warnings = ["bybit_kline_cvd_unavailable", "oi_counting_convention_must_be_checked_before_cross_exchange_aggregation"]
        for name in ("spot_candles", "futures_candles"):
            rows = data[name]
            if rows:
                if len(rows) < limit:
                    warnings.append(name + "_short_window")
                step = timedelta(seconds=PERIODS[interval])
                if any(b["open_time"] - a["open_time"] != step for a, b in zip(rows, rows[1:])):
                    warnings.append(name + "_gap")
        return {"version": VERSION, "source": "bybit", "asset": asset, "interval": interval,
                "status": "complete" if not errors else "partial" if count else "unavailable",
                "available_sections": count, "requested_sections": len(jobs),
                "data": data, "errors": errors, "warnings": warnings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=tuple(INTERVALS), default="1h")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        result = BybitData().snapshot(args.asset, args.interval, args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    if args.summary:
        for name in ("spot_candles", "futures_candles"):
            rows = result["data"][name]
            if rows is not None:
                result["data"][name] = {"count": len(rows), "first": rows[0], "last": rows[-1]}
        if result["data"]["oi"] is not None:
            result["data"]["oi"].pop("history")
    print(json.dumps(result, default=json_value, indent=2, allow_nan=False))
    return int(result["status"] == "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())

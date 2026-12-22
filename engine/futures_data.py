"""Fear & Greed: public Binance USDT perpetual futures, read-only."""
from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_data import BinanceSpot, Candle, INTERVALS, MarketDataError, UTC, json_value, number, utc_ms

BASE_URL = "https://fapi.binance.com"
OI_PERIODS = ("5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d")
MARKET = "usdt_perpetual"


@dataclass(frozen=True)
class FundingSnapshot:
    source: str
    market: str
    symbol: str
    mark_price: Decimal
    index_price: Decimal
    last_funding_rate: Decimal  # Exchange fraction, not percent.
    mark_index_spread_pct: Decimal
    next_funding_time: datetime
    observed_at: datetime
    received_at: datetime


@dataclass(frozen=True)
class OpenInterest:
    source: str
    market: str
    symbol: str
    quantity_base: Decimal
    observed_at: datetime
    received_at: datetime
    notional_quote: Decimal | None = None


class BinanceFutures:
    def __init__(self, transport=None, timeout: float = 8):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.timeout = timeout
        self._get = transport or self._request

    def _request(self, path: str, params: dict):
        url = BASE_URL + path + ("?" + urlencode(params) if params else "")
        request = Request(url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            raise MarketDataError(f"Binance Futures HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise MarketDataError(f"Binance Futures request failed: {exc}") from exc

    @staticmethod
    def _symbol(asset: str) -> str:
        asset = asset.upper()
        if asset not in ("BTC", "ETH"):
            raise ValueError("Initially supported assets: BTC, ETH")
        return asset + "USDT"

    def funding(self, asset: str) -> FundingSnapshot:
        symbol = self._symbol(asset)
        row = self._get("/fapi/v1/premiumIndex", {"symbol": symbol})
        received = datetime.now(UTC)
        try:
            mark, index, funding = map(number, (row["markPrice"], row["indexPrice"], row["lastFundingRate"]))
            if row["symbol"] != symbol or min(mark, index) <= 0:
                raise ValueError("Invalid symbol or price")
            return FundingSnapshot("binance", MARKET, symbol, mark, index, funding,
                                   (mark / index - 1) * 100, utc_ms(row["nextFundingTime"]),
                                   utc_ms(row["time"]), received)
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise MarketDataError("Invalid futures funding response") from exc

    def open_interest(self, asset: str) -> OpenInterest:
        symbol = self._symbol(asset)
        row = self._get("/fapi/v1/openInterest", {"symbol": symbol})
        received = datetime.now(UTC)
        try:
            quantity = number(row["openInterest"])
            if row["symbol"] != symbol or quantity < 0:
                raise ValueError("Invalid open interest")
            return OpenInterest("binance", MARKET, symbol, quantity, utc_ms(row["time"]), received)
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise MarketDataError("Invalid current open interest response") from exc

    def open_interest_history(self, asset: str, period: str = "1h", limit: int = 25) -> list[OpenInterest]:
        symbol = self._symbol(asset)
        if period not in OI_PERIODS or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("Unsupported OI period or limit outside 1..500")
        rows = self._get("/futures/data/openInterestHist", {"symbol": symbol, "period": period, "limit": limit})
        received = datetime.now(UTC)
        try:
            if not isinstance(rows, list) or not rows:
                raise ValueError("Empty OI history")
            result = []
            for row in rows:
                quantity, notional = map(number, (row["sumOpenInterest"], row["sumOpenInterestValue"]))
                if row["symbol"] != symbol or min(quantity, notional) < 0:
                    raise ValueError("Invalid historical OI")
                result.append(OpenInterest("binance", MARKET, symbol, quantity,
                                           utc_ms(row["timestamp"]), received, notional))
            if any(a.observed_at >= b.observed_at for a, b in zip(result, result[1:])):
                raise ValueError("Duplicate or unordered OI history")
            return result
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise MarketDataError("Invalid historical OI response") from exc

    def candles(self, asset: str, interval: str = "1h", limit: int = 100) -> list[Candle]:
        # USD-M and Spot standard klines have the same 12-field schema.
        # Reuse the tested spot parser with an explicit futures-only transport.
        routes = {"/api/v3/time": "/fapi/v1/time", "/api/v3/klines": "/fapi/v1/klines"}

        def futures_transport(path, params):
            return self._get(routes[path], params)

        rows = BinanceSpot(futures_transport).candles(asset, interval, limit)
        return [replace(row, market=MARKET) for row in rows]

    def snapshot(self, asset: str, interval: str = "1h", limit: int = 5,
                 oi_period: str = "1h", oi_limit: int = 25) -> dict:
        symbol = self._symbol(asset)
        if interval not in INTERVALS or not 1 <= limit <= 999:
            raise ValueError("Unsupported candle interval or limit")
        if oi_period not in OI_PERIODS or not 1 <= oi_limit <= 500:
            raise ValueError("Unsupported OI period or limit")
        jobs = {
            "funding": lambda: self.funding(asset),
            "open_interest": lambda: self.open_interest(asset),
            "oi_history": lambda: self.open_interest_history(asset, oi_period, oi_limit),
            "candles": lambda: self.candles(asset, interval, limit),
        }
        data, errors = {}, {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {name: pool.submit(job) for name, job in jobs.items()}
            for name, future in futures.items():
                try:
                    value = future.result()
                    data[name] = [asdict(x) for x in value] if isinstance(value, list) else asdict(value)
                except (MarketDataError, TimeoutError, OSError) as exc:
                    data[name] = None
                    errors[name] = str(exc)
        available = len(jobs) - len(errors)
        return {"source": "binance", "market": MARKET, "symbol": symbol,
                "oi_period": oi_period, "status": "complete" if not errors else "partial" if available else "unavailable",
                "available_sections": available, "requested_sections": len(jobs),
                "data": data, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=INTERVALS, default="1h")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--oi-period", choices=OI_PERIODS, default="1h")
    parser.add_argument("--oi-limit", type=int, default=25)
    parser.add_argument("--summary", action="store_true", help="Print compact diagnostic without historical arrays")
    args = parser.parse_args()
    try:
        result = BinanceFutures().snapshot(args.asset, args.interval, args.limit, args.oi_period, args.oi_limit)
    except ValueError as exc:
        parser.error(str(exc))
    if args.summary:
        for key in ("oi_history", "candles"):
            rows = result["data"][key]
            result["data"][key] = None if rows is None else {"count": len(rows), "first": rows[0], "last": rows[-1]}
    print(json.dumps(result, default=json_value, indent=2))
    return 1 if result["status"] == "unavailable" else 0


if __name__ == "__main__":
    raise SystemExit(main())

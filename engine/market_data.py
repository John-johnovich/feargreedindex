"""Fear & Greed: step 1.1 — public spot market data (no trading)."""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

UTC = timezone.utc
BASE_URL = "https://data-api.binance.vision"
INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")


class MarketDataError(RuntimeError):
    """Market data is unavailable or invalid; never substitute zero."""


def utc_ms(value: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(value))


def number(value) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Non-finite market value")
    return result


@dataclass(frozen=True)
class Candle:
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
    trade_count: int
    taker_buy_base_volume: Decimal
    taker_buy_quote_volume: Decimal


@dataclass(frozen=True)
class Ticker:
    source: str
    market: str
    symbol: str
    price: Decimal
    change_24h_pct: Decimal
    base_volume_24h: Decimal
    quote_volume_24h: Decimal
    window_close_time: datetime
    received_at: datetime


class BinanceSpot:
    """Adapter for Binance's public REST API, with injectable HTTP transport."""

    def __init__(self, transport=None, timeout: float = 10):
        self._get = transport or self._request
        self.timeout = timeout

    def _request(self, path: str, params: dict):
        url = BASE_URL + path + ("?" + urlencode(params) if params else "")
        request = Request(url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            retry = exc.headers.get("Retry-After")
            detail = f"; Retry-After: {retry}" if retry else ""
            raise MarketDataError(f"Binance HTTP {exc.code}{detail}") from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise MarketDataError(f"Binance request failed: {exc}") from exc

    @staticmethod
    def _symbol(asset: str) -> str:
        asset = asset.upper()
        if asset not in ("BTC", "ETH"):
            raise ValueError("Initially supported assets: BTC, ETH")
        return asset + "USDT"

    def ticker(self, asset: str) -> Ticker:
        symbol = self._symbol(asset)
        data = self._get("/api/v3/ticker/24hr", {"symbol": symbol})
        received = datetime.now(UTC)
        try:
            if data["symbol"] != symbol:
                raise ValueError("Unexpected symbol")
            result = Ticker("binance", "spot", symbol, number(data["lastPrice"]),
                            number(data["priceChangePercent"]), number(data["volume"]),
                            number(data["quoteVolume"]), utc_ms(data["closeTime"]), received)
            if result.price <= 0 or min(result.base_volume_24h, result.quote_volume_24h) < 0:
                raise ValueError("Invalid price or volume")
            return result
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise MarketDataError("Invalid Binance ticker response") from exc

    def candles(self, asset: str, interval: str = "1h", limit: int = 100) -> list[Candle]:
        symbol = self._symbol(asset)
        if interval not in INTERVALS or not 1 <= limit <= 999:
            raise ValueError("Unsupported interval or limit outside 1..999")
        # Conservative cutoff: a candle must already be closed before the data request.
        try:
            cutoff = utc_ms(self._get("/api/v3/time", {})["serverTime"])
            rows = self._get("/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": limit + 1})
            received = datetime.now(UTC)
            if not isinstance(rows, list):
                raise ValueError("Expected candle list")
            result = []
            for row in rows:
                if len(row) != 12:
                    raise ValueError("Unexpected kline schema")
                start, end = utc_ms(row[0]), utc_ms(row[6])
                if end >= cutoff:
                    continue
                o, h, low, c, v, q, buy, buy_q = map(number, (row[1], row[2], row[3], row[4], row[5], row[7], row[9], row[10]))
                trades = int(row[8])
                if not (start < end and 0 < low <= min(o, c) <= max(o, c) <= h and
                        0 <= buy <= v and 0 <= buy_q <= q and trades >= 0):
                    raise ValueError("Inconsistent candle")
                result.append(Candle("binance", "spot", symbol, interval, start, end, received,
                                     o, h, low, c, v, q, trades, buy, buy_q))
            if not result or any(a.open_time >= b.open_time for a, b in zip(result, result[1:])):
                raise ValueError("Empty, duplicate or unordered candles")
            return result[-limit:]
        except (KeyError, IndexError, TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise MarketDataError("Invalid Binance candle response") from exc


def json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # Exact decimals in JSON, not binary floats.
    raise TypeError(type(value).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=INTERVALS, default="1h")
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    client = BinanceSpot()
    try:
        ticker = client.ticker(args.asset)
        candles = client.candles(args.asset, args.interval, args.limit)
        print(json.dumps({"ticker": asdict(ticker), "candles": [asdict(c) for c in candles]},
                         default=json_value, indent=2))
    except (MarketDataError, ValueError) as exc:
        parser.exit(1, f"Market data error: {exc}\n")


if __name__ == "__main__":
    main()

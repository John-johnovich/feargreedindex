"""Fear & Greed: public order-book snapshots and bounded depth metrics."""
from __future__ import annotations

import argparse
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_data import MarketDataError, UTC, json_value, number, utc_ms

VERSION = "0.1.0"
ROUTES = {
    ("binance", "spot"): ("https://data-api.binance.vision", "/api/v3/depth"),
    ("binance", "usdt_perpetual"): ("https://fapi.binance.com", "/fapi/v1/depth"),
    ("bybit", "spot"): ("https://api.bybit.com", "/v5/market/orderbook"),
    ("bybit", "usdt_perpetual"): ("https://api.bybit.com", "/v5/market/orderbook"),
}
LIMITS = (5, 10, 20, 50, 100, 500, 1000)
BANDS_PCT = tuple(map(Decimal, ("0.1", "0.25", "0.5", "1")))


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity_base: Decimal

    @property
    def notional_quote(self):
        return self.price * self.quantity_base


@dataclass(frozen=True)
class OrderBook:
    source: str
    market: str
    symbol: str
    requested_limit: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    observed_at: datetime | None
    received_at: datetime
    update_id: int


def _levels(rows, limit, *, bids):
    if not isinstance(rows, list) or not 1 <= len(rows) <= limit:
        raise ValueError("Empty or oversized side")
    out = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("Invalid price level")
        price, qty = map(number, row)
        if price <= 0 or qty <= 0:
            raise ValueError("Nonpositive price or quantity")
        out.append(Level(price, qty))
    for a, b in zip(out, out[1:]):
        if (a.price <= b.price if bids else a.price >= b.price):
            raise ValueError("Duplicate or unordered prices")
    return tuple(out)


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Invalid nonnegative integer")
    return value


def _validate_args(asset, limit, timeout):
    if asset not in ("BTC", "ETH") or type(limit) is not int or limit not in LIMITS:
        raise ValueError("Supported: BTC/ETH and common depth limits 5,10,20,50,100,500,1000")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")


class OrderBookData:
    """One public REST request per market; transport injectable for tests."""

    def __init__(self, transport=None, timeout=8.0):
        _validate_args("BTC", 100, timeout)
        self.timeout = timeout
        self._get = transport if transport is not None else self._request

    def _request(self, source, market, path, params):
        base, _ = ROUTES[source, market]
        req = Request(base + path + "?" + urlencode(params),
                      headers={"Accept": "application/json", "User-Agent": "FearAndGreed/0.1"})
        try:
            with urlopen(req, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            raise MarketDataError(f"{source} HTTP {exc.code}") from exc
        except (URLError, OSError, ValueError) as exc:
            raise MarketDataError(f"{source} request failed: {exc}") from exc

    def snapshot(self, source, market, asset="BTC", limit=500):
        _validate_args(asset, limit, self.timeout)
        if (source, market) not in ROUTES:
            raise ValueError("Unsupported source or market")
        symbol = asset + "USDT"
        _, path = ROUTES[source, market]
        params = {"symbol": symbol, "limit": limit}
        if source == "bybit":
            params["category"] = "spot" if market == "spot" else "linear"
        raw = self._get(source, market, path, params)
        received = datetime.now(UTC)
        try:
            if source == "bybit":
                if raw["retCode"] != 0:
                    raise MarketDataError(f"Bybit API {raw['retCode']}: {raw.get('retMsg', '')}")
                row = raw["result"]
                if row["s"] != symbol:
                    raise ValueError("Unexpected symbol")
                bids, asks = row["b"], row["a"]
                observed = utc_ms(_integer(row["cts"] if row.get("cts") is not None else row["ts"]))
                update_id = _integer(row["u"])
            else:
                bids, asks = raw["bids"], raw["asks"]
                update_id = _integer(raw["lastUpdateId"])
                # Spot depth does not publish an exchange timestamp.
                observed = (utc_ms(_integer(raw["T"])) if market != "spot" and "T" in raw
                            else None)
            bids = _levels(bids, limit, bids=True)
            asks = _levels(asks, limit, bids=False)
            if bids[0].price >= asks[0].price:
                raise ValueError("Crossed or locked order book")
            return OrderBook(source, market, symbol, limit, bids, asks, observed, received, update_id)
        except (KeyError, TypeError, ValueError, ArithmeticError, OverflowError) as exc:
            raise MarketDataError(f"Invalid {source} {market} order book: {exc}") from exc


def depth_metrics(book: OrderBook):
    """Depth in symmetric mid-price bands, not arbitrary counts of price levels.

    Observed sums are lower bounds if the requested snapshot does not reach
    the band boundary. Imbalance is only reported when both sides reach it.
    This describes displayed orders, not executed trades or future liquidations.
    """
    bid, ask = book.bids[0].price, book.asks[0].price
    mid = (bid + ask) / 2
    bands = []
    for pct in BANDS_PCT:
        lower, upper = mid * (1 - pct / 100), mid * (1 + pct / 100)
        bids = [level for level in book.bids if level.price >= lower]
        asks = [level for level in book.asks if level.price <= upper]
        buy = sum((x.notional_quote for x in bids), Decimal(0))
        sell = sum((x.notional_quote for x in asks), Decimal(0))
        bid_covered = book.bids[-1].price <= lower
        ask_covered = book.asks[-1].price >= upper
        complete = bid_covered and ask_covered
        bands.append({"band_pct": pct, "bid_notional_usdt_observed": buy,
                      "ask_notional_usdt_observed": sell,
                      "bid_boundary_reached": bid_covered, "ask_boundary_reached": ask_covered,
                      "status": "complete" if complete else "partial",
                      "imbalance": (buy - sell) / (buy + sell) if complete and buy + sell > 0 else None})

    def largest(levels):
        return [{"price": x.price, "quantity_base": x.quantity_base,
                 "notional_usdt": x.notional_quote,
                 "distance_from_mid_pct": (x.price / mid - 1) * 100}
                for x in sorted(levels, key=lambda x: x.notional_quote, reverse=True)[:3]]

    return {"best_bid": bid, "best_ask": ask, "mid_price": mid,
            "spread_bps": (ask - bid) / mid * 10000,
            "bid_levels": len(book.bids), "ask_levels": len(book.asks),
            "bid_reach_pct": (1 - book.bids[-1].price / mid) * 100,
            "ask_reach_pct": (book.asks[-1].price / mid - 1) * 100,
            "bands": bands, "largest_observed_bids": largest(book.bids),
            "largest_observed_asks": largest(book.asks)}


def collect_orderbooks(asset="BTC", limit=500, *, timeout=8.0, client=None, progress=None):
    """Parallel on-demand collection. Per-operation timeout; no global deadline."""
    _validate_args(asset, limit, timeout)
    client = OrderBookData(timeout=timeout) if client is None else client
    started_at, start = datetime.now(UTC), monotonic()
    data, features, errors, feature_errors, timings = {}, {}, {}, {}, {}
    names = {f"{source}.{market}": (source, market) for source, market in ROUTES}
    data = dict.fromkeys(names)
    features = dict.fromkeys(names)

    def run(source, market):
        t = monotonic()
        try:
            return client.snapshot(source, market, asset, limit), None, monotonic() - t
        except (MarketDataError, OSError, ValueError, ArithmeticError) as exc:
            return None, f"{type(exc).__name__}: {exc}", monotonic() - t

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(run, *pair): name for name, pair in names.items()}
        for done, task in enumerate(as_completed(jobs), 1):
            name = jobs[task]
            book, error, seconds = task.result()
            timings[name] = round(seconds * 1000, 1)
            if book is None:
                errors[name] = error
            else:
                data[name] = asdict(book)
                try:
                    features[name] = depth_metrics(book)
                except (ValueError, ArithmeticError) as exc:
                    feature_errors[name] = f"{type(exc).__name__}: {exc}"
            if progress is not None:
                progress(done, len(names), name, book is not None)
    available = sum(v is not None for v in data.values())
    return {"version": VERSION, "asset": asset, "symbol": asset + "USDT", "limit": limit,
            "started_at": started_at, "completed_at": datetime.now(UTC),
            "elapsed_ms": round((monotonic() - start) * 1000, 1),
            "status": "complete" if available == 4 else "partial" if available else "unavailable",
            "available_sections": available, "requested_sections": 4,
            "available_features": sum(v is not None for v in features.values()),
            "data": data, "features": features, "errors": errors, "feature_errors": feature_errors,
            "section_elapsed_ms": timings,
            "warnings": ["displayed_orders_only", "not_liquidation_map", "no_order_history",
                         "snapshots_not_synchronized", "no_cross_exchange_aggregation"]}


def summarize(result):
    out = {k: v for k, v in result.items() if k not in ("data", "features")}
    out["section_status"] = {k: v is not None for k, v in result["data"].items()}
    out["depth_summary"] = {}
    for name, feature in result["features"].items():
        if feature is None:
            continue
        out["depth_summary"][name] = {"spread_bps": feature["spread_bps"],
            "bid_reach_pct": feature["bid_reach_pct"], "ask_reach_pct": feature["ask_reach_pct"],
            "band_status": {str(b["band_pct"]): b["status"] for b in feature["bands"]},
            "imbalance_0_1_pct": feature["bands"][0]["imbalance"]}
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--limit", choices=LIMITS, type=int, default=500)
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args()

    def report(done, total, section, success):
        print(f"[{done}/{total}] {section}: {'OK' if success else 'unavailable'}", file=sys.stderr, flush=True)

    try:
        result = collect_orderbooks(args.asset, args.limit, timeout=args.timeout,
                                    progress=report if args.progress else None)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summarize(result) if args.summary else result, default=json_value, indent=2))


if __name__ == "__main__":
    main()

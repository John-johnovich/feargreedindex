"""Fear & Greed: descriptive technical features from closed contiguous candles."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from datetime import datetime, timedelta

from market_data import BinanceSpot, MarketDataError, UTC, json_value
from normalization import PERIODS, finite, log_return

VERSION = "0.1.0"


def ema_series(values, period):
    """SMA seed, then exponential smoothing. None until seed exists."""
    return smooth(values, period, 2 / (period + 1))


def smooth(values, period, alpha):
    if type(period) is not int or period < 1 or not 0 < alpha <= 1:
        raise ValueError("Invalid smoothing parameters")
    values = [finite(x) for x in values]
    out = [None] * len(values)
    if len(values) >= period:
        out[period - 1] = statistics.fmean(values[:period])
        for i in range(period, len(values)):
            out[i] = out[i - 1] + alpha * (values[i] - out[i - 1])
    return out


def wilder(values, period=14):
    return smooth(values, period, 1 / period)


def sma(values, period):
    return statistics.fmean(values[-period:]) if len(values) >= period else None


def rsi(close, period=14):
    changes = [b - a for a, b in zip(close, close[1:])]
    if len(changes) < period:
        return None
    gain = wilder([max(x, 0) for x in changes], period)[-1]
    loss = wilder([max(-x, 0) for x in changes], period)[-1]
    # Explicit flat-series convention; not a directional forecast.
    if gain == loss == 0:
        return 50.0
    if loss == 0:
        return 100.0
    return 100 - 100 / (1 + gain / loss)


def macd(close):
    fast, slow = ema_series(close, 12), ema_series(close, 26)
    line = [a - b for a, b in zip(fast, slow) if a is not None and b is not None]
    if not line:
        return {"line": None, "signal": None, "histogram": None}
    signal = ema_series(line, 9)[-1]
    return {"line": line[-1], "signal": signal,
            "histogram": line[-1] - signal if signal is not None else None}


def directional(high, low, close, period=14):
    """Wilder TR, ATR, directional movement and ADX (first TR uses prior close)."""
    tr, pos, neg = [], [], []
    for i in range(1, len(close)):
        tr.append(max(high[i] - low[i], abs(high[i] - close[i-1]),
                      abs(low[i] - close[i-1])))
        up, down = high[i] - high[i-1], low[i-1] - low[i]
        pos.append(up if up > down and up > 0 else 0.0)
        neg.append(down if down > up and down > 0 else 0.0)
    if len(tr) < period:
        return dict(atr=None, plus_di=None, minus_di=None, adx=None)
    atr, p, n = (wilder(x, period)[period-1:] for x in (tr, pos, neg))
    plus = [100 * a / t if t else 0.0 for a, t in zip(p, atr)]
    minus = [100 * a / t if t else 0.0 for a, t in zip(n, atr)]
    dx = [100 * abs(a-b)/(a+b) if a+b else 0.0 for a,b in zip(plus, minus)]
    return dict(atr=atr[-1], plus_di=plus[-1], minus_di=minus[-1],
                adx=wilder(dx, period)[-1])


def cross_50_200(close):
    """Report a crossing on the latest closed bar only, not a persistent event."""
    if len(close) < 201:
        return None
    before = sma(close[:-1], 50) - sma(close[:-1], 200)
    now = sma(close, 50) - sma(close, 200)
    event = ("golden_cross" if before <= 0 < now else
             "death_cross" if before >= 0 > now else "none")
    return {"event": event, "previous_gap": before, "current_gap": now,
            "regime": "above" if now > 0 else "below" if now < 0 else "equal"}


def obv_features(close, volume):
    signed = [v if b > a else -v if b < a else 0.0
              for a, b, v in zip(close, close[1:], volume[1:])]
    total20 = math.fsum(volume[-20:]) if len(signed) >= 20 else None
    delta20 = math.fsum(signed[-20:]) if len(signed) >= 20 else None
    return {"window_obv_base": math.fsum(signed), "change_20_base": delta20,
            "imbalance_20": delta20 / total20 if total20 else None}


def validate_candles(candles):
    rows = list(candles)
    if not rows:
        raise ValueError("No candles available")
    first = rows[0]
    identity = (first.source, first.market, first.symbol, first.interval)
    if first.interval not in PERIODS:
        raise ValueError("Unsupported interval")
    step = timedelta(seconds=PERIODS[first.interval])
    now = datetime.now(UTC)
    close, high, low, volume = [], [], [], []
    previous = None
    for c in rows:
        if (c.source, c.market, c.symbol, c.interval) != identity:
            raise ValueError("Mixed candle series")
        if any(t.tzinfo is None or t.utcoffset() is None
               for t in (c.open_time, c.close_time, c.received_at)):
            raise ValueError("Naive candle timestamp")
        if c.close_time != c.open_time + step - timedelta(milliseconds=1):
            raise ValueError("Invalid candle duration")
        if c.close_time >= min(c.received_at, now):
            raise ValueError("Unclosed candle")
        if previous is not None and c.open_time != previous.open_time + step:
            raise ValueError("Candle gap, duplicate or unordered series")
        o, h, l, p, v = map(finite, (c.open, c.high, c.low, c.close, c.base_volume))
        if not (0 < l <= min(o, p) <= max(o, p) <= h and v >= 0):
            raise ValueError("Invalid OHLCV")
        close.append(p); high.append(h); low.append(l); volume.append(v)
        previous = c
    return rows, close, high, low, volume


def technical_features(candles, *, expected_count=None):
    """Pure computation: accept existing Candle objects, make no API requests."""
    rows, close, high, low, volume = validate_candles(candles)
    n, last = len(close), close[-1]
    averages = {f"sma_{p}": sma(close, p) for p in (20, 50, 200)}
    averages.update({f"ema_{p}": ema_series(close, p)[-1] for p in (12, 26, 50, 200)})
    m = macd(close)
    d = directional(high, low, close)
    o = obv_features(close, volume)
    returns = [log_return(a, b) for a, b in zip(close, close[1:])]
    rv = 100 * math.sqrt(math.fsum(r*r for r in returns[-20:])) if n >= 21 else None
    relative = {f"distance_{k}_pct": 100 * (last/v - 1) if v is not None else None
                for k, v in averages.items()}
    relative.update({"atr_pct": 100*d["atr"]/last if d["atr"] is not None else None,
                     "macd_histogram_pct": 100*m["histogram"]/last if m["histogram"] is not None else None,
                     "log_return_5_pct": 100*log_return(close[-6], last) if n >= 6 else None,
                     "log_return_20_pct": 100*log_return(close[-21], last) if n >= 21 else None})
    if n >= 20:
        lo, hi = min(low[-20:]), max(high[-20:])
        relative["range_position_20"] = (last-lo)/(hi-lo) if hi > lo else None
        relative["range_width_20_pct"] = 100*(hi-lo)/last
    else:
        relative.update(range_position_20=None, range_width_20_pct=None)
    cross = cross_50_200(close)
    r = rsi(close)
    indicators = {"rsi_14": r, "macd": m, "moving_averages": averages,
                  "directional_14": d, "obv": o, "realized_volatility_20_pct": rv,
                  "sma_50_200_cross": cross, "relative_features": relative}
    # Readiness counts indicator families, not predictive data sufficiency.
    ready = {"rsi": r is not None, "macd": m["histogram"] is not None,
             "moving_averages": all(v is not None for v in averages.values()),
             "directional": d["adx"] is not None, "obv": o["imbalance_20"] is not None,
             "volatility": rv is not None, "cross": cross is not None,
             "relative": all(v is not None for v in relative.values())}
    warnings = []
    if n < 201:
        warnings.append("insufficient_history_for_some_indicators")
    if n < 400:
        warnings.append("ema_200_seed_sensitivity_short_window")
    if expected_count is not None and n < expected_count:
        warnings.append("shorter_than_requested_window")
    age = (datetime.now(UTC) - rows[-1].close_time).total_seconds()
    if age > PERIODS[rows[0].interval] + 60:
        warnings.append("latest_closed_candle_older_than_expected")
    count = sum(ready.values())
    return {"version": VERSION, "source": rows[0].source, "market": rows[0].market,
            "symbol": rows[0].symbol, "interval": rows[0].interval, "candle_count": n,
            "window_start": rows[0].open_time, "as_of": rows[-1].close_time,
            "last_close": last, "status": "complete" if count == len(ready) else
            "partial" if count else "unavailable", "available_sections": count,
            "requested_sections": len(ready), "readiness": ready, "warnings": warnings,
            "indicators": indicators}


def collect_technical(asset="BTC", interval="1h", limit=400, *, timeout=10, spot=None):
    if asset not in ("BTC", "ETH") or interval not in PERIODS or type(limit) is not int or not 2 <= limit <= 999:
        raise ValueError("Supported: BTC/ETH, common intervals, limit 2..999")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Invalid timeout")
    client = BinanceSpot(timeout=timeout) if spot is None else spot
    try:
        return technical_features(client.candles(asset, interval, limit), expected_count=limit)
    except (MarketDataError, OSError, ValueError, ArithmeticError) as exc:
        return {"version": VERSION, "asset": asset, "interval": interval,
                "status": "unavailable", "available_sections": 0, "requested_sections": 8,
                "errors": {"technical": str(exc)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    parser.add_argument("--interval", choices=tuple(PERIODS), default="1h")
    parser.add_argument("--limit", type=int, default=400)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        result = collect_technical(args.asset, args.interval, args.limit, timeout=args.timeout)
    except ValueError as exc:
        parser.error(str(exc))
    if args.summary and "indicators" in result:
        data = result.pop("indicators")
        result["rsi_14"] = data["rsi_14"]
        result["sma_50_200_cross"] = data["sma_50_200_cross"]
        result["atr_pct"] = data["relative_features"]["atr_pct"]
    print(json.dumps(result, default=json_value, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

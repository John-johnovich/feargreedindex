"""Independent LONG/SHORT historical price outcomes, not trade execution."""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from market_data import BinanceSpot, Candle, MarketDataError, UTC, json_value
from futures_data import BinanceFutures

VERSION = "0.1.0"
PERIODS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800,
           "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
MS = timedelta(milliseconds=1)
D = Decimal


def decimal(value, name):
    try:
        result = D(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite():
        raise ValueError(f"Invalid {name}")
    return result


@dataclass(frozen=True)
class OutcomeConfig:
    horizon_bars: int  # Explicit research parameter, no trading default.
    target_roi_pct: Decimal = D("10.9")
    leverage: Decimal = D("10")
    stop_price_pct: Decimal | None = None  # Price move, not ROI.

    def __post_init__(self):
        if type(self.horizon_bars) is not int or self.horizon_bars < 1:
            raise ValueError("horizon_bars must be a positive integer")
        for name in ("target_roi_pct", "leverage", "stop_price_pct"):
            value = getattr(self, name)
            if name == "stop_price_pct" and value is None:
                continue
            value = decimal(value, name)
            if value <= 0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, value)
        if self.target_price_pct >= 100 or (self.stop_price_pct is not None and self.stop_price_pct >= 100):
            raise ValueError("Price barriers must be below 100 percent")

    @property
    def target_price_pct(self):
        return self.target_roi_pct / self.leverage


def validate_series(candles, as_of):
    if as_of.tzinfo is None or as_of.utcoffset() != timedelta(0):
        raise ValueError("as_of must be UTC-aware")
    if not candles:
        raise ValueError("No candles")
    first = candles[0]
    if first.interval not in PERIODS:
        raise ValueError("Only fixed-duration intervals are supported")
    step = timedelta(seconds=PERIODS[first.interval])
    identity = (first.source, first.market, first.symbol, first.interval)
    previous = None
    for c in candles:
        if (c.source, c.market, c.symbol, c.interval) != identity:
            raise ValueError("Mixed source, market, symbol or interval")
        for t in (c.open_time, c.close_time):
            if t.tzinfo is None or t.utcoffset() != timedelta(0):
                raise ValueError("Candle timestamps must be UTC-aware")
        if c.close_time != c.open_time + step - MS or c.close_time >= as_of:
            raise ValueError("Invalid duration or unclosed candle")
        if previous is not None and c.open_time <= previous:
            raise ValueError("Duplicate or unordered candles")
        prices = [decimal(v, "OHLC") for v in (c.open, c.high, c.low, c.close)]
        o, h, l, close = prices
        if not 0 < l <= min(o, close) <= max(o, close) <= h:
            raise ValueError("Invalid OHLC")
        previous = c.open_time
    return step


def touch(c, barrier, upward):
    """Return 0 for opening price touch, 1 for intrabar, None for no touch."""
    if (c.open >= barrier if upward else c.open <= barrier):
        return 0
    if (c.high >= barrier if upward else c.low <= barrier):
        return 1
    return None


def direction_outcome(entry, future, config, is_long):
    sign = D(1) if is_long else D(-1)
    target = entry * (1 + sign * config.target_price_pct / 100)
    stop = None if config.stop_price_pct is None else entry * (1 - sign * config.stop_price_pct / 100)
    hit = None
    order = None if stop is None else "neither_touched"
    order_decided = stop is None
    adverse = D(0)
    pre_low = pre_high = None
    mfe = mae = D(0)

    def excursion(price):
        return sign * (price - entry) / entry * 100

    for i, c in enumerate(future, 1):
        best = excursion(c.high if is_long else c.low)
        worst = -excursion(c.low if is_long else c.high)
        mfe, mae = max(mfe, best), max(mae, worst)
        target_touch = touch(c, target, is_long)
        if hit is None:
            if target_touch is not None:
                hit = {"bar": i, "time_lower_utc": c.open_time,
                       "time_upper_utc": c.open_time if target_touch == 0 else c.close_time,
                       "at_open": target_touch == 0}
                # Before first touch, earlier full bars and this opening are known.
                pre_low = max(adverse, -excursion(c.open), D(0))
                pre_high = pre_low if target_touch == 0 else max(pre_low, worst)
            else:
                adverse = max(adverse, worst)
        if not order_decided:
            stop_touch = touch(c, stop, not is_long)
            if target_touch is not None or stop_touch is not None:
                if target_touch is None:
                    order = "stop_first"
                elif stop_touch is None:
                    order = "target_first"
                elif target_touch < stop_touch:
                    order = "target_first"
                elif stop_touch < target_touch:
                    order = "stop_first"
                else:
                    order = "ambiguous_same_bar"
                order_decided = True
    return {"target_price": target, "stop_price": stop, "target_reached": hit is not None,
            "first_target_touch": hit, "barrier_order": order,
            "pre_target_mae_lower_pct": pre_low, "pre_target_mae_upper_pct": pre_high,
            "horizon_mfe_pct": mfe, "horizon_mae_pct": mae}


def evaluate(candles: list[Candle], config: OutcomeConfig, *, as_of=None, stride=1):
    """Observation at previous bar close; hypothetical entry at next bar open.

    Full future windows only; gaps invalidate an entire observation, not a failure.
    OHLC does not prove fill, mark-price liquidation, or intrabar event ordering.
    """
    as_of = datetime.now(UTC) if as_of is None else as_of
    if type(stride) is not int or stride < 1:
        raise ValueError("stride must be a positive integer")
    step = validate_series(candles, as_of)
    h = config.horizon_bars
    rows = []
    excluded_gaps = 0
    for i in range(0, max(0, len(candles) - h), stride):
        future = candles[i+1:i+1+h]
        if any(b.open_time - a.open_time != step for a, b in zip(candles[i:i+h], future)):
            excluded_gaps += 1
            continue
        entry = future[0].open
        rows.append({"decision_close_utc": candles[i].close_time,
                     "entry_open_utc": future[0].open_time, "entry_price": entry,
                     "label_available_after_utc": future[-1].close_time + MS,
                     "long": direction_outcome(entry, future, config, True),
                     "short": direction_outcome(entry, future, config, False)})
    n = len(rows)
    def rate(x):
        return None if not n else 100 * x / n
    stats = {}
    for side in ("long", "short"):
        targets = sum(r[side]["target_reached"] for r in rows)
        s = {"target_count": targets, "target_frequency_pct": rate(targets)}
        if config.stop_price_pct is not None:
            orders = {key: sum(r[side]["barrier_order"] == key for r in rows)
                      for key in ("target_first", "stop_first", "neither_touched", "ambiguous_same_bar")}
            s.update(orders=orders, target_before_stop_lower_pct=rate(orders["target_first"]),
                     target_before_stop_upper_pct=rate(orders["target_first"]+orders["ambiguous_same_bar"]))
        stats[side] = s
    both = sum(r["long"]["target_reached"] and r["short"]["target_reached"] for r in rows)
    neither = sum(not r["long"]["target_reached"] and not r["short"]["target_reached"] for r in rows)
    first = candles[0]
    return {"version": VERSION, "source": first.source, "market": first.market,
            "symbol": first.symbol, "interval": first.interval, "as_of_utc": as_of,
            "config": {**asdict(config), "target_price_pct": config.target_price_pct, "stride": stride},
            "entry_rule": "next_bar_open_hypothetical", "sample_kind": "historical_unconditional_frequencies_not_forecast",
            "candles": len(candles), "eligible_observations": n, "excluded_gap_windows": excluded_gaps,
            "unlabeled_tail_bars": min(h, len(candles)), "first_candle_utc": first.open_time,
            "last_candle_close_utc": candles[-1].close_time,
            "status": "computed" if n else "no_eligible_observations",
            "statistics": stats, "joint_target_counts": {"both": both, "neither": neither,
                "long_only": stats["long"]["target_count"]-both,
                "short_only": stats["short"]["target_count"]-both},
            "warnings": ["overlapping_windows_possible" if stride < h else "nonoverlapping_forward_windows_not_independent",
                         "trade_price_ohlc_not_mark_price_liquidation", "fees_funding_slippage_and_execution_not_modeled",
                         "not_calibrated_probabilities"], "observations": rows}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--asset", choices=("BTC", "ETH"), default="BTC")
    p.add_argument("--market", choices=("futures", "spot"), default="futures")
    p.add_argument("--interval", choices=PERIODS, default="1h")
    p.add_argument("--limit", type=int, default=999)
    p.add_argument("--horizon", type=int, required=True)
    p.add_argument("--target-roi", default="10.9")
    p.add_argument("--leverage", default="10")
    p.add_argument("--stop-pct", help="Optional research stop as percent of price, not margin ROI")
    p.add_argument("--stride", type=int, default=1)
    p.add_argument("--output", type=Path)
    p.add_argument("--summary", action="store_true")
    args = p.parse_args()
    try:
        config = OutcomeConfig(args.horizon, args.target_roi, args.leverage, args.stop_pct)
        client = BinanceFutures() if args.market == "futures" else BinanceSpot()
        data = client.candles(args.asset, args.interval, args.limit)
        report = evaluate(data, config, stride=args.stride)
        if args.output:
            args.output.write_text(json.dumps(report, default=json_value, indent=2), encoding="utf-8")
        if args.summary:
            report = {k: v for k, v in report.items() if k != "observations"}
        print(json.dumps(report, default=json_value, indent=2))
    except (MarketDataError, ValueError, OSError) as exc:
        p.exit(1, f"Historical outcomes error: {exc}\n")


if __name__ == "__main__":
    main()

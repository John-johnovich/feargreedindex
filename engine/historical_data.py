"""Fear & Greed: resumable Binance USD-M historical OHLCV archive (UTC)."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from futures_data import BinanceFutures, MARKET
from historical_outcomes import OutcomeConfig, evaluate
from market_data import Candle, MarketDataError, UTC, json_value, number, utc_ms

VERSION = '0.1.0'
PERIODS = {'1m': 60, '5m': 300, '15m': 900, '30m': 1800,
           '1h': 3600, '4h': 14400, '1d': 86400}
PAGE_SIZE = 499
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
PRICE_FIELDS = ('open', 'high', 'low', 'close', 'base_volume', 'quote_volume',
                'taker_buy_base_volume', 'taker_buy_quote_volume')
TIME_FIELDS = ('open_time', 'close_time', 'received_at')


def ms(t):
    if t.tzinfo is None or t.utcoffset() != timedelta(0):
        raise ValueError('UTC timestamp required')
    return (t - EPOCH) // timedelta(milliseconds=1)


def date_ms(value):
    return ms(datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=UTC))


def identity(asset, interval):
    if asset not in ('BTC', 'ETH') or interval not in PERIODS:
        raise ValueError('Unsupported asset or interval')
    return ('binance', MARKET, asset + 'USDT', interval)


def bounds(start, end, step):
    if start >= end or start % step or end % step:
        raise ValueError('Range must be nonempty and aligned to candle boundaries')


def parse_page(rows, key, start, end, received):
    step = PERIODS[key[3]] * 1000
    if not isinstance(rows, list):
        raise ValueError('Expected a list of klines')
    result = []
    previous = start - step
    for r in rows:
        if not isinstance(r, list) or len(r) != 12:
            raise ValueError('Invalid kline schema')
        t, close = r[0], r[6]
        if type(t) is not int or type(close) is not int or not (start <= t < end):
            raise ValueError('Kline outside requested range')
        if t % step or t <= previous or close != t + step - 1 or close >= end:
            raise ValueError('Duplicate, unordered or invalid candle duration')
        o, h, low, c, v, q, buy, buy_q = map(number, (r[1], r[2], r[3], r[4], r[5], r[7], r[9], r[10]))
        trades = r[8]
        if not (type(trades) is int and trades >= 0 and 0 < low <= min(o, c) <= max(o, c) <= h
                and 0 <= buy <= v and 0 <= buy_q <= q):
            raise ValueError('Invalid OHLCV or trade count')
        result.append(Candle(*key, utc_ms(t), utc_ms(close), received,
                             o, h, low, c, v, q, trades, buy, buy_q))
        previous = t
    return result


def connect(path):
    db = sqlite3.connect(path)
    db.execute('''CREATE TABLE IF NOT EXISTS fg_candles_v1 (
        source TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL,
        interval TEXT NOT NULL, open_ms INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(source,market,symbol,interval,open_ms))''')
    db.commit()
    return db


def decode(payload):
    d = json.loads(payload)
    for field in PRICE_FIELDS:
        d[field] = number(d[field])
    for field in TIME_FIELDS:
        d[field] = datetime.fromisoformat(d[field])
    return Candle(**d)


def save_page(db, candles):
    # Commit one validated page atomically; keep first recorded observation.
    with db:
        for c in candles:
            key = (c.source, c.market, c.symbol, c.interval, ms(c.open_time))
            existing = db.execute('SELECT payload FROM fg_candles_v1 WHERE source=? AND market=? AND symbol=? AND interval=? AND open_ms=?', key).fetchone()
            if existing:
                old, new = asdict(decode(existing[0])), asdict(c)
                old.pop('received_at'); new.pop('received_at')
                if old != new:
                    raise ValueError(f'Historical revision conflict at {c.open_time.isoformat()}')
                continue
            db.execute('INSERT INTO fg_candles_v1 VALUES (?,?,?,?,?,?)',
                       (*key, json.dumps(asdict(c), default=json_value, sort_keys=True)))


def read_range(db, key, start, end):
    rows = db.execute('SELECT payload FROM fg_candles_v1 WHERE source=? AND market=? AND symbol=? AND interval=? AND open_ms>=? AND open_ms<? ORDER BY open_ms', (*key, start, end))
    return [decode(r[0]) for r in rows]


def gaps(candles, start, end, step):
    missing = []
    cursor = start
    for c in candles:
        t = ms(c.open_time)
        if t < cursor or t >= end or t % step:
            raise ValueError('Invalid stored timestamp')
        if t > cursor:
            missing.append((cursor, t))
        cursor = t + step
    if cursor < end:
        missing.append((cursor, end))
    return missing


def archive_summary(db, key, start, end):
    step = PERIODS[key[3]] * 1000
    bounds(start, end, step)
    candles = read_range(db, key, start, end)
    missing = gaps(candles, start, end, step)
    expected = (end - start) // step
    return {'version': VERSION, 'source': key[0], 'market': key[1], 'symbol': key[2],
            'interval': key[3], 'start_utc': utc_ms(start), 'end_exclusive_utc': utc_ms(end),
            'expected_candles': expected, 'stored_candles': len(candles),
            'missing_candles': expected - len(candles), 'archive_coverage_pct': 100 * len(candles) / expected,
            'status': 'complete' if not missing else 'partial' if candles else 'unavailable',
            'gap_ranges': [{'start_utc': utc_ms(a), 'end_exclusive_utc': utc_ms(b), 'candles': (b-a)//step} for a,b in missing],
            'warnings': ['trade_price_ohlcv_not_mark_price', 'historical_download_not_original_publication_timestamp']}


def download(db, key, start, end, get, *, page_size=PAGE_SIZE, pause=0.25, progress=None):
    step = PERIODS[key[3]] * 1000
    bounds(start, end, step)
    if type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE or pause < 0:
        raise ValueError('Invalid page size or pause')
    # Snapshot server time once, then exclude all candles not closed at that cutoff.
    cutoff = get('/fapi/v1/time', {})['serverTime']
    if type(cutoff) is not int or end > cutoff // step * step:
        raise ValueError('End must be no later than the last closed candle boundary')
    missing = gaps(read_range(db, key, start, end), start, end, step)
    errors, requests = [], 0
    for a, b in missing:
        for left in range(a, b, step * page_size):
            right = min(b, left + step * page_size)
            try:
                requests += 1
                rows = get('/fapi/v1/klines', {'symbol': key[2], 'interval': key[3],
                           'startTime': left, 'endTime': right - 1, 'limit': (right-left)//step})
                candles = parse_page(rows, key, left, right, datetime.now(UTC))
                save_page(db, candles)
            except (MarketDataError, ValueError, ArithmeticError, OSError, TypeError) as exc:
                errors.append({'start_utc': utc_ms(left), 'end_exclusive_utc': utc_ms(right), 'error': str(exc)})
                break
            if progress:
                progress(f'{key[2]} {utc_ms(left).isoformat()} — {len(candles)}/{(right-left)//step} candles')
            if pause:
                time.sleep(pause)
        if errors:
            break  # avoid repeated requests on bans/timeouts; rerun to resume
    report = archive_summary(db, key, start, end)
    report.update(server_cutoff_utc=utc_ms(cutoff), page_requests=requests, errors=errors)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--asset', choices=('BTC','ETH'), required=True)
    p.add_argument('--interval', choices=PERIODS, default='1h')
    p.add_argument('--start', required=True, help='UTC YYYY-MM-DD inclusive')
    p.add_argument('--end', required=True, help='UTC YYYY-MM-DD exclusive')
    p.add_argument('--db', type=Path, default=Path('market_history.sqlite3'))
    p.add_argument('--timeout', type=float, default=20)
    p.add_argument('--progress', action='store_true')
    p.add_argument('--offline', action='store_true', help='Do not contact exchange')
    p.add_argument('--horizon', type=int, help='Optional independent LONG/SHORT research horizon in bars')
    p.add_argument('--stride', type=int, default=1)
    p.add_argument('--target-roi', default='10.9')
    p.add_argument('--leverage', default='10')
    p.add_argument('--stop-pct', help='Optional research stop in percent of price')
    args = p.parse_args()
    try:
        key = identity(args.asset,args.interval)
        start, end = date_ms(args.start), date_ms(args.end)
        bounds(start, end, PERIODS[args.interval]*1000)
        config = None if args.horizon is None else OutcomeConfig(args.horizon,args.target_roi,args.leverage,args.stop_pct)
        if args.stride < 1:
            raise ValueError('stride must be positive')
        if args.offline and not args.db.is_file():
            raise ValueError('Archive does not exist')
        db = connect(args.db)
        try:
            if args.offline:
                report = archive_summary(db,key,start,end)
            else:
                report = download(db,key,start,end,BinanceFutures(timeout=args.timeout)._get,
                                  progress=(lambda msg: print(msg,file=sys.stderr)) if args.progress else None)
            if config is not None:
                candles = read_range(db,key,start,end)
                if candles:
                    outcome = evaluate(candles,config,stride=args.stride)
                    report['outcomes'] = {k:v for k,v in outcome.items() if k != 'observations'}
                else:
                    report['outcomes'] = None
            print(json.dumps(report, default=json_value, indent=2))
        finally:
            db.close()
        return 0 if report['status'] == 'complete' else 1
    except (ValueError, MarketDataError, OSError, sqlite3.Error, KeyError, TypeError, ArithmeticError) as exc:
        p.exit(1, f'Historical archive error: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())

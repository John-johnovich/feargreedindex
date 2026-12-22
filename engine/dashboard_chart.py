"""Read-only chart projection; no contribution to analytical scores."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from contextlib import closing
import math
import sqlite3

HOUR = timedelta(hours=1)
MS = timedelta(milliseconds=1)
UTC = timezone.utc


def utc(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(t, datetime) or t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("Aware timestamp required")
    return t.astimezone(UTC)


def num(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("Invalid number")
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("Nonfinite number")
    return n


def _series(snapshot, rows, market):
    """Use true closed Binance spot rows, UTC alignment and exact 4h buckets."""
    out = {"source": "Binance spot", "analysis_interval": "1h", "timeframes": {},
           "status": "unavailable", "rejected_rows": 0, "gap_hours": 0}
    try:
        if snapshot["asset"] not in ("BTC", "ETH") or snapshot["interval"] != "1h":
            return out
        end = utc(snapshot["completed_at"])
        if not isinstance(rows, (list,tuple)):
            return out
    except (KeyError, AttributeError, TypeError, ValueError):
        return out
    out['reasons'] = {}
    candles, duplicated = {}, set()
    for r in rows:
        try:
            if tuple(r.get(k) for k in ("source","market","symbol","interval")) != ("binance",market,snapshot["asset"]+"USDT","1h"):
                raise ValueError("Instrument mismatch")
            t, close = utc(r["open_time"]), utc(r["close_time"])
            if t != t.replace(minute=0, second=0, microsecond=0) or close != t+HOUR-MS or t+HOUR > end:
                raise ValueError("Invalid or open candle")
            if r.get("received_at") is not None and not close <= utc(r["received_at"]) <= end:
                raise ValueError("Invalid receipt time")
            o,h,l,c,v = (num(r[k]) for k in ("open","high","low","close","base_volume"))
            if not 0 < l <= min(o,c) <= max(o,c) <= h or v < 0:
                raise ValueError("Invalid OHLCV")
            if t in candles:
                duplicated.add(t)
                raise ValueError("Duplicate timestamp")
            candles[t] = dict(time=t.isoformat(), end=(t+HOUR).isoformat(), open=o, high=h, low=l, close=c, volume=v)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            reason = str(exc) if str(exc) in ('Invalid receipt time','Invalid or open candle','Instrument mismatch','Duplicate timestamp','Invalid OHLCV') else 'Invalid fields'
            out['reasons'][reason] = out['reasons'].get(reason,0)+1
            out["rejected_rows"] += 1
    # Never pick one of conflicting/duplicated rows.
    for t in duplicated:
        candles.pop(t, None)
        out["rejected_rows"] += 1
    keys = sorted(candles)
    if not keys:
        return out
    out["gap_hours"] = sum(max(0, int((b-a)/HOUR)-1) for a,b in zip(keys, keys[1:]))
    four = []
    for t in keys:
        if t.hour % 4 or not all(t+i*HOUR in candles for i in range(4)):
            continue
        a = [candles[t+i*HOUR] for i in range(4)]
        v = sum(x["volume"] for x in a)
        if math.isfinite(v):
            four.append(dict(time=a[0]["time"], end=a[-1]["end"], open=a[0]["open"], high=max(x["high"] for x in a), low=min(x["low"] for x in a), close=a[-1]["close"], volume=v))
    out["timeframes"] = {"1h":[candles[t] for t in keys[-120:]], "4h":four[-120:]}
    out["status"] = "partial" if out["rejected_rows"] or out["gap_hours"] else "computed"
    out["last_closed_at"] = candles[keys[-1]]["end"]
    out["as_of"] = end.isoformat()
    out["stale"] = end >= keys[-1]+2*HOUR
    return out


def candle_chart(snapshot):
    blocks = snapshot.get('blocks') or {}
    data = (blocks.get('market') or {}).get('data') or {}
    sources = [('technical.history','spot',(blocks.get('technical') or {}).get('history')),
               ('binance.spot_candles','spot',data.get('binance.spot_candles')),
               ('binance.futures_candles','usdt_perpetual',data.get('binance.futures_candles'))]
    reports = []
    for key,market,rows in sources:
        obj = _series(snapshot, rows, market)
        obj.update(source='Binance spot' if market=='spot' else 'Binance USDT perpetual',
                   market=market, dataset=key, input_rows=len(rows) if isinstance(rows,(list,tuple)) else 0)
        reports.append(obj)
    def quality(c):
        return (bool(c['timeframes']),not c.get('stale',True),c['market']=='spot',
                c.get('last_closed_at',''),len(c['timeframes'].get('1h',[])), -c['gap_hours'])
    best = max(reports,key=quality)
    best['diagnostics'] = {r['dataset']:dict(rows=r['input_rows'],valid=len(r['timeframes'].get('1h',[])),
                         rejected=r['rejected_rows'], reasons=r.get('reasons',{})) for r in reports}
    return best


def level_overlays(snapshot, chart, db, *, include_candidates=False, allow_usd_reference=False):
    """Current reference overlays only, never expose publication text or modify DB."""
    result = {"status":"unavailable", "levels":[], "excluded":{}, "scoring_allowed":False}
    if not db or chart.get("status") == "unavailable":
        return result
    try:
        from author_levels import open_readonly, registry, project
        with closing(open_readonly(db)) as conn:
            entries = registry(conn)
            saved = dict(conn.execute("SELECT version_id,saved_at FROM kb_annotations")) if entries else {}
        now = utc(snapshot["completed_at"])
        frames = chart["timeframes"]
        start = min(utc(rows[0]["time"]) for rows in frames.values() if rows)
        # Do not rescale candles around far-away historical levels.
        price = frames["1h"][-1]["close"]
        excluded = result["excluded"]
        def skip(reason):
            excluded[reason] = excluded.get(reason,0)+1
        for e in entries:
            if e.get("asset") != snapshot["asset"]:
                continue
            status = e.get("review_status")
            if status not in ("approved","candidate") or (status == "candidate" and not include_candidates):
                skip("not_reviewed"); continue
            if e.get("geometry_state") != "complete":
                skip("incomplete_geometry"); continue
            venue=(e.get("venue") or "").strip().lower()
            if venue not in ("","binance") and not (include_candidates and venue in ("bingx","bybit")):
                skip("other_venue"); continue
            currency = e.get("price_currency")
            pair = e.get("pair")
            asset = snapshot["asset"]
            if currency == "USDT" and pair in (None,asset+"USDT",asset+"/USDT"):
                proxy = True  # annotation schema has no spot/perpetual identity
            elif allow_usd_reference and currency == "USD" and pair in (None,asset+"USD",asset+"/USD",asset+"USDT",asset+"/USDT"):
                proxy = True
            else:
                skip("currency_or_pair"); continue
            try:
                pub = utc(e["published_at"])
                available = max(pub, utc(e["observed_at"]), utc(saved[e["version_id"]]))
                level = e["level"]; shape = level["shape"]
                if available > now:
                    skip("not_yet_available"); continue
                if e.get("horizon_hours") and now > pub+timedelta(hours=e["horizon_hours"]):
                    skip("expired"); continue
                if shape == "trendline":
                    a,b = (utc(x["time"]) for x in level["anchors"])
                    if now > b+(b-a):
                        skip("trend_extrapolation_limit"); continue
                left = max(start,available)
                if left > now:
                    skip("outside_window"); continue
                points=[]
                for i in range(17 if shape=="trendline" else 2):
                    t=left+(now-left)*i/(16 if shape=="trendline" else 1)
                    lo,hi=project(e,t,allow_candidate=include_candidates)
                    points.append({"time":t.isoformat(),"low":lo,"high":hi})
                result["levels"].append(dict(version_id=e["version_id"], venue=e.get("venue"), shape=shape,
                    role=level.get("role") or "unknown", currency="USDT", original_currency=currency, review_status=status,
                    reference_only=proxy, published_at=pub.isoformat(), available_from=available.isoformat(),
                    historical_availability=e["historical_availability"], points=points))
            except (ValueError,KeyError,TypeError,OverflowError,ArithmeticError):
                skip("invalid_projection")
        # Keep the compact graph readable. Sort nearest current geometry, approved first.
        result["levels"].sort(key=lambda x:(x["review_status"]!="approved",abs(x["points"][-1]["low"]/price-1)))
        if len(result["levels"])>12:
            excluded["display_limit"]=len(result["levels"])-12
            result["levels"]=result["levels"][:12]
        result["status"]="computed" if result["levels"] else "no_compatible_levels"
    except (ImportError,OSError,sqlite3.Error,ValueError,KeyError,TypeError,AttributeError):
        result.update(status="unavailable",levels=[])
    return result


def market_tiles(snapshot, research):
    """Explicit source, units, timeframe — no inferred risk or model coverage."""
    out={}
    blocks=snapshot.get("blocks",{})
    data=blocks.get("market",{}).get("data",{})
    asset=snapshot.get("asset")
    try:
        end=utc(snapshot["completed_at"])
        f=data["binance.funding"]
        if tuple(f.get(k) for k in ("source","market","symbol")) != ("binance","usdt_perpetual",asset+"USDT"):
            raise ValueError()
        t=utc(f["observed_at"]); received=utc(f["received_at"])
        if not t <= received <= end or end-t>HOUR:
            raise ValueError()
        pct=num(f["last_funding_rate"])*100
        out["funding"]={"value":num(pct),"observed_at":t.isoformat(),"source":"Binance USDT perpetual","unit":"percent","basis":"last reported funding rate; interval not inferred"}
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError): pass
    try:
        end=utc(snapshot["completed_at"])
        rows=data["binance.oi_history"]
        vals={}
        for r in rows:
            if tuple(r.get(k) for k in ("source","market","symbol")) != ("binance","usdt_perpetual",asset+"USDT"):
                raise ValueError()
            t=utc(r["observed_at"]); received=utc(r["received_at"])
            q=num(r["quantity_base"])
            if q<=0 or t in vals or not t<=received<=end or t.minute or t.second or t.microsecond:
                raise ValueError()
            vals[t]=q
        t=max(vals)
        if end-t > 2*HOUR:
            raise ValueError()
        prev=vals[t-24*HOUR]
        out["oi_24h"]={"value":num((vals[t]/prev-1)*100),"observed_at":t.isoformat(),
                       "source":"Binance USDT perpetual","unit":"percent","basis":"24h change in base quantity"}
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, ZeroDivisionError): pass
    try:
        d=blocks["macro"]["data"]["dxy"]
        if (d.get("provider"),d.get("provider_symbol"),d.get("frequency")) != ("xaus","dxy","daily"):
            raise ValueError()
        f=d["features"]; value=num(f["latest_value"]); observed=date.fromisoformat(f["latest_date"])
        if value<=0 or observed>utc(snapshot["completed_at"]).date():
            raise ValueError()
        out["dxy"]={"value":value,"observed_at":observed.isoformat(),"source":"xaus DXY daily","stale":f.get("age_warning") is not False}
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError): pass
    t=research.get("target") or {}
    try:
        roi, leverage, move=(num(t[k]) for k in ("target_roi_pct","leverage","target_price_pct"))
        if roi>0 and leverage>0 and math.isclose(roi/leverage,move,rel_tol=1e-8):
            out["target_roi"]={"value":roi,"leverage":leverage,"target_move_pct":move,"horizon_bars":t["horizon_bars"]}
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError): pass
    return out

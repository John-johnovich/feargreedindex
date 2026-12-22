"""Descriptive evidence for a single snapshot, no fitting and no score changes."""
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from divergence_study import classify
from datetime import timedelta
from dashboard_chart import utc, num, HOUR, MS

ERRORS=(TypeError,ValueError,KeyError,OverflowError,AttributeError,ArithmeticError)


def targets(price,roi,leverage):
    p,r,k=(Decimal(str(x)) for x in (price,roi,leverage))
    if not all(x.is_finite() and x>0 for x in (p,r,k)) or r/k>=100:
        raise ValueError('Invalid reference or target')
    def cents(value):
        return str(value.quantize(Decimal('.01'),rounding=ROUND_HALF_UP))
    return dict(reference=str(p),long=cents(p*(1+r/k/100)),short=cents(p*(1-r/k/100)),
                move_pct=float(r/k),roi_pct=float(r),leverage=float(k))


def zones(rows,ref):
    """Confirmed radius-2 pivots, broken levels excluded. Use contiguous suffix."""
    if len(rows)<5:return []
    start=len(rows)-1
    while start>0 and rows[start-1]['end']==rows[start]['time']: start-=1
    bars=rows[start:]
    if len(bars)<5:return []
    pad=median(c['high']-c['low'] for c in bars[-20:])*.15
    out=[]
    for side,key,sign in [('support','low',1),('resistance','high',-1)]:
        points=[]
        for i in range(2,len(bars)-2):
            val=bars[i][key]
            if sign*(ref-val)<=pad:continue
            if any(sign*(bars[j][key]-val)<=0 for j in (i-2,i-1,i+1,i+2)):continue
            if any(sign*(b['close']-val)<-pad for b in bars[i+1:]):continue
            points.append((val,i))
        if not points:continue
        v,i=min(points,key=lambda p:(abs(ref-p[0]),-p[1]))
        touches=sum(abs(w-v)<=pad for w,_ in points)
        out.append(dict(role=side,low=max(0,v-pad),high=v+pad,pivot=v,touches=touches,
                        confirmed=bars[i+2]['end'],distance_pct=100*(v/ref-1)))
    return out


def flow(rows,asset,market,end,asof):
    # Only the same six completed UTC hours on both markets are comparable.
    needed={end-i*HOUR for i in range(1,7)}
    found={}
    for row in rows or ():
        t=utc(row['open_time'])
        if t not in needed:continue
        if (t in found or tuple(row[k] for k in ('source','market','symbol','interval'))!=
                ('binance',market,asset+'USDT','1h') or utc(row['close_time'])!=t+HOUR-MS
                or not utc(row['close_time'])<utc(row['received_at'])<=asof):
            return None
        vol,buy,o,c,l,h=map(num,(row['base_volume'],row['taker_buy_base_volume'],row['open'],row['close'],row['low'],row['high']))
        if not (0<=buy<=vol and 0<l<=min(o,c)<=max(o,c)<=h):return None
        found[t]=(vol,2*buy-vol,o,c)
    if len(found)!=6:return None
    v=sum(x[0] for x in found.values())
    if not v:return None
    delta=sum(x[1] for x in found.values())
    return dict(cvd_base=num(delta),imbalance_pct=num(100*delta/v),
                change_pct=num((found[end-HOUR][3]/found[end-6*HOUR][2]-1)*100))


def oi_change(rows,asset,end,now):
    values={}
    for r in rows or ():
        t=utc(r['observed_at'])
        if t not in (end,end-6*HOUR):continue
        if t in values or (r['source'],r['market'],r['symbol'])!=('binance','usdt_perpetual',asset+'USDT') or not t<=utc(r['received_at'])<=now:
            return None
        values[t]=num(r['quantity_base'])
    if len(values)!=2 or min(values.values())<=0:return None
    return num(100*(values[end]/values[end-6*HOUR]-1))


def quote_window(rows, asset, market, end, asof):
    # Six deltas. Perpetual return is close-to-close, requiring a seventh bar.
    needed={end-i*HOUR for i in range(1,8 if market=='usdt_perpetual' else 7)}
    seen=set()
    total=buy=Decimal(0)
    closes={}
    for r in rows or ():
        t=utc(r['open_time'])
        if t not in needed:
            continue
        if (t in seen or tuple(r[k] for k in ('source','market','symbol','interval'))!=
                ('binance',market,asset+'USDT','1h') or utc(r['close_time'])!=t+HOUR-MS
                or not utc(r['close_time'])<utc(r['received_at'])<=asof):
            return {}
        seen.add(t)
        closes[t]=num(r['close'])
        if closes[t]<=0 or not num(r['low'])<=closes[t]<=num(r['high']):
            return {}
        if t==end-7*HOUR:
            continue
        v,b=(Decimal(str(r[k])) for k in ('quote_volume','taker_buy_quote_volume'))
        if not (v.is_finite() and b.is_finite() and 0<=b<=v):
            return {}
        total+=v
        buy+=b
    if seen!=needed or not total:
        return {}
    result=dict(quote_delta=num(2*buy-total),quote_imbalance_pct=num(100*(2*buy-total)/total))
    if market=='usdt_perpetual':
        result['close_return_pct']=num(100*(closes[end-HOUR]/closes[end-7*HOUR]-1))
    return result


def context(snapshot,chart,tiles,levels):
    now=utc(snapshot['completed_at'])
    end=now.replace(minute=0,second=0,microsecond=0)
    asset=snapshot['asset']
    data=((snapshot['blocks'].get('market') or {}).get('data') or {})
    out=dict(scoring_allowed=False,flow_end=end.isoformat(),flows={},zones=[],targets=None,
             oi_change_6h_pct=None,alignment='insufficient',obstacles={})
    for kind,mkt in [('spot','spot'),('futures','usdt_perpetual')]:
        try:
            item=flow(data.get('binance.'+kind+'_candles'),asset,mkt,end,now)
            if item:
                out['flows'][kind]=item
                item.update(quote_window(data.get('binance.'+kind+'_candles'),asset,mkt,end,now))
        except ERRORS:pass
    try:out['oi_change_6h_pct']=oi_change(data.get('binance.oi_history'),asset,end,now)
    except ERRORS:pass
    if len(out['flows'])==2:
        a,b=(out['flows'][k]['imbalance_pct'] for k in ('spot','futures'))
        out['alignment']='both_buy' if min(a,b)>0 else 'both_sell' if max(a,b)<0 else 'mixed'
    rows=chart.get('timeframes',{}).get('1h') or []
    if not rows or chart.get('stale'):return out
    f=out['flows'].get('futures',{})
    s=out['flows'].get('spot',{})
    out['divergence']=classify(f.get('close_return_pct'),s.get('quote_imbalance_pct'),
                               f.get('quote_imbalance_pct'),out['oi_change_6h_pct'])
    ref=rows[-1]['close']
    basis='1H close'
    try:
        spot=chart['market']=='spot'
        row=data['binance.spot_ticker' if spot else 'binance.funding']
        when=utc(row['window_close_time' if spot else 'observed_at'])
        price=num(row['price' if spot else 'mark_price'])
        if (price>0 and (row['source'],row['market'],row['symbol'])==('binance',chart['market'],asset+'USDT')
            and timedelta(0)<=now-when<=timedelta(minutes=10)):
            ref=price
            basis='spot ticker' if spot else 'perpetual mark'
    except ERRORS:pass
    out.update(reference=ref,basis=basis,zones=zones(rows,ref))
    config=tiles.get('target_roi')
    if not config:return out
    target=out['targets']=targets(ref,config['value'],config['leverage'])
    for side in ('long','short'):
        low,high=sorted((ref,float(target[side])))
        out['obstacles'][side]=[z['role'] for z in out['zones'] if z['low']<=high and z['high']>=low]
        for level in levels['levels']:
            p=level['points'][-1]
            if low<=p['high'] and high>=p['low']:
                out['obstacles'][side].append('archive '+level['review_status']+' · '+str(level.get('venue') or 'unspecified'))
    return out

"""Quality diagnostics only. Never adjusts the directional estimates."""
from datetime import datetime, timezone
from collections import Counter
import math
from dashboard_chart import utc

H=3600000
SIDES=('long','short')
HOURS=(2,4,6,12)
RAW=('market','orderbooks','liquidations','positioning','macro','news')


def require(ok,where):
    if not ok:
        raise ValueError('Inconsistent report: '+where)


def close(a,b):
    return type(a) in (float,int) and math.isclose(a,b,abs_tol=1e-8,rel_tol=1e-10)


def check_curve(c):
    n=c['windows']
    require(type(n) is int and n>0,'windows')
    for side in SIDES:
        counts=c['first_hour_counts'][side]
        require(set(counts)=={str(i) for i in range(1,13)}|{'not_by_12h'} and
                all(type(v) is int and v>=0 for v in counts.values()) and sum(counts.values())==n,'touch counts')
        prev=0
        for h in HOURS:
            v=c['horizons'][str(h)]
            s=v[side]
            hits=sum(counts[str(i)] for i in range(1,h+1))
            require(s['hits']==hits and s['new_hits']==hits-prev and close(s['frequency_pct'],100*hits/n),'cumulative')
            rate=s['additional_pct_of_pending']
            require(rate is None if prev==n else close(rate,100*(hits-prev)/(n-prev)),'pending')
            j=v['joint']
            require(set(j)=={'both','neither','long_only','short_only'} and sum(j.values())==n and
                    all(type(a) is int and a>=0 for a in j.values()) and j[side+'_only']+j['both']==hits,'joint')
            prev=hits


def audit(d,sessions=None):
    require(d['symbol'] in ('BTCUSDT','ETHUSDT') and d['scoring_allowed'] is False and
            close(d['target_price_pct']*d['leverage'],d['target_roi_pct']),'configuration')
    all_rows=d['overall']
    check_curve(all_rows)
    check_curve(d['nonoverlap_check'])
    n=all_rows['windows']
    require(n+sum(d['excluded_validation'].values())==d['eligible_6h_windows'],'exclusions')
    for dimension in ('week_part','session','weekday_utc','hour_utc'):
        groups=list(d['groups'][dimension].values())
        for g in groups:
            check_curve(g)
        require(sum(g['windows'] for g in groups)==n,dimension)
        for side in SIDES:
            for key,count in all_rows['first_hour_counts'][side].items():
                require(sum(g['first_hour_counts'][side][key] for g in groups)==count,dimension+' first hit')
        for h in HOURS:
            for key,count in all_rows['horizons'][str(h)]['joint'].items():
                require(sum(g['horizons'][str(h)]['joint'][key] for g in groups)==count,dimension+' joint')
    if sessions is not None:
        for k in ('symbol','dataset_sha256','reserved_test_rows','target_price_pct'):
            require(sessions[k]==d[k],k)
        require(sessions['horizon_hours']==6 and sessions['scoring_allowed'] is False,'sessions')
        prior=sessions['overall']
        skipped=len(sessions['skipped_ms'])
        require(prior['windows']+skipped==d['eligible_6h_windows'],'session windows')
        require(sum(prior['joint'].values())==prior['windows'],'session joint total')
        excluded=sum(d['excluded_validation'].values())
        for key,hits in all_rows['horizons']['6']['joint'].items():
            require(-skipped<=prior['joint'].get(key,0)-hits<=excluded,'session outcomes')
    return dict(status='consistent',windows=n,session_check=sessions is not None,
                full_clock=len(d['groups']['hour_utc'])==24 and len(d['groups']['weekday_utc'])==7)


def frequencies(pairs):
    pairs=list(pairs)
    if not pairs:
        return None
    return {str(h):{s:100*sum(p[i] is not None and p[i]<=h for p in pairs)/len(pairs)
                   for i,s in enumerate(SIDES)} for h in HOURS}


def stability(val,d):
    require(len(val)==d['overall']['windows'] and min(val)==d['first_ms'] and max(val)==d['last_ms'],'cohort')
    require(all(t%H==0 for t in val),'unaligned decision')
    midpoint=(min(val)+max(val))//2
    parts=[[p for t,p in val.items() if (t<midpoint)==early] for early in (True,False)]
    bins=[[p for t,p in val.items() if t//H%12==k] for k in range(12)]
    phases=[dict(offset_utc=k,n=len(v),rates=frequencies(v)) for k,v in enumerate(bins)]
    weeks=Counter(datetime.fromtimestamp(t/1000,timezone.utc).strftime('%G-W%V') for t in val)
    halves=[dict(n=len(v),rates=frequencies(v)) for v in parts]
    out={}
    for h in map(str,HOURS):
        out[h]={}
        for s in SIDES:
            rates=[p['rates'][h][s] for p in phases if p['n']]
            delta=halves[1]['rates'][h][s]-halves[0]['rates'][h][s] if all(parts) else None
            out[h][s]=dict(min_phase_pct=min(rates),max_phase_pct=max(rates),
                          phase_span_pp=max(rates)-min(rates),second_minus_first_pp=delta)
    return dict(weeks=len(weeks),halves=halves,phases=phases,variation=out,
                full_phase_coverage=all(bins),scoring_allowed=False)


def live(snap,result):
    """Section counts exclude the derived technical block, as in market_snapshot."""
    blocks=snap['blocks']
    issues=[]
    counts=[]
    for name in RAW:
        b=blocks.get(name) or {}
        n,k=b.get('available_sections'),b.get('requested_sections')
        if type(n)!=int or type(k)!=int or not 0<=n<=k or k<=0:
            issues.append(name+'_counts')
            continue
        counts.append((name,n,k))
        if b.get('age_warning_sections'):
            issues.append(name+'_age')
    a,q=snap.get('available_sections'),snap.get('requested_sections')
    valid=(len(counts)==len(RAW) and type(a)==type(q)==int and a==sum(v for _,v,_ in counts)
           and q==sum(v for _,_,v in counts))
    pct=100*a/q if valid else None
    if not valid:
        issues.append('inconsistent_counts')
    elif pct<30:
        issues.append('below_30')
    elif a<q:
        issues.append('partial')
    chart=result.get('candle_chart') or {}
    for key in ('gap_hours','rejected_rows','stale'):
        if chart.get(key):
            issues.append('chart_'+key)
    if not chart.get('timeframes',{}).get('1h'):
        issues.append('no_chart')
    try:
        now=utc(snap['completed_at'])
        if now<utc(snap['started_at']):
            issues.append('clock_order')
        age=(now-utc(result.get('ticker_time'))).total_seconds()
        if age<0 or age>600:
            issues.append('ticker_time')
    except (TypeError,ValueError,AttributeError,OverflowError):
        issues.append('missing_timestamp')
    return dict(scoring_allowed=False,source_pct=pct,issues=issues,
                missing={k:m-n for k,n,m in counts if n<m},
                without_source_pct={k:100*(a-n)/q for k,n,m in counts} if valid else {})

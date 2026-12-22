"""Descriptive interactions only. No writes, text exports or signal adjustments."""
import json
from datetime import datetime, timezone
from contextlib import closing
from statistics import median

H = 3600000

def ms(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Missing UTC offset')
    return round(dt.timestamp()*1000)

def utc(t):
    return datetime.fromtimestamp(t/1000, timezone.utc)

def closed_hours(rows, cut):
    groups = {}
    for row in rows:
        hour = row[0]//H*H
        if hour+H <= cut:
            groups.setdefault(hour, []).append(row)
    return [(hour, max(x[2] for x in bars), min(x[3] for x in bars),
             bars[-1][4], sum(x[5] for x in bars))
            for hour,bars in sorted(groups.items())
            if len(bars)==60 and all(x[0]==hour+i*60000 for i,x in enumerate(bars))]

def interactions(bars, available, bounds):
    """Hourly range vs geometry at bar open. Two closes away rearm the level."""
    data = []
    for t,high,low,close,volume in bars:
        if t < available:
            continue
        a,b = bounds(t)
        side = 1 if close>b*1.001 else -1 if close<a*.999 else 0
        far = 1 if close>b*1.0025 else -1 if close<a*.9975 else 0
        data.append((t, high>=a*.999 and low<=b*1.001, side, far, close,volume,(a+b)/2))
    if len(data)<3:
        return None
    counts = dict(tests=0, above=0, below=0, held=0, breaks=0, reclaimed=0,
                  unresolved=0, pending=0, flips=0, volume_n=0, high_volume=0,
                  hours=len(data), since=utc(data[0][0]).isoformat())
    last_break = 0
    armed = prev = 0
    reactions = []
    for i,(t,touch,side,far,price,vol,mid) in enumerate(data):
        if i and t-data[i-1][0]!=H:
            armed = prev = last_break = 0
        if armed and touch:
            origin = armed
            armed = prev = 0
            counts['tests']+=1
            counts['above' if origin>0 else 'below']+=1
            counts['last']=utc(t).isoformat()
            if i>=20 and data[i-20][0]==t-20*H:
                counts['volume_n']+=1
                counts['high_volume']+=int(vol>median(x[5] for x in data[i-20:i]))
            if i+2>=len(data) or data[i+2][0]!=t+2*H:
                counts['pending']+=1
                continue
            after = data[i+2]
            reactions.append(origin*(after[4]/mid-1)*100)
            if after[2]==-origin:
                counts['breaks']+=1
                last_break = -origin
            elif after[2]==origin:
                counts['reclaimed' if -origin in (side,data[i+1][2]) else 'held']+=1
                if last_break==origin:
                    counts['flips']+=1
                last_break = 0
            else:
                counts['unresolved']+=1
        else:
            if far and far==prev:
                armed=far
            elif side==-armed:
                armed=0
            prev=far
    if reactions:
        counts['reaction']=round(median(reactions),3)
    return counts

def enrich(levels, rows, cut, db, owner=False):
    from author_levels import open_readonly, registry, project
    if not levels or not db:
        return
    bars=closed_hours(rows,cut)
    with closing(open_readonly(db)) as conn:
        entries={e['version_id']:e for e in registry(conn)}
        forecasts={}
        if owner:
            for rev,raw,saved in conn.execute("""SELECT revision_id,payload_json,saved_at
                FROM kb_annotations a WHERE NOT EXISTS
                (SELECT 1 FROM kb_annotations b WHERE b.parent_version=a.version_id)"""):
                p=json.loads(raw)
                if (p['kind']=='prospective_hypothesis' and p['review_status'] in ('approved','candidate')
                    and p.get('direction') in ('long','short') and ms(saved)<=cut):
                    forecasts.setdefault((rev,p.get('asset')),set()).add((p['direction'],p['review_status']))
    for line in levels:
        e=entries.get(line['version_id'])
        if not e:
            continue
        if owner:
            line['forecasts']=[dict(direction=d,status=s) for d,s in
                sorted(forecasts.get((e['revision_id'],e['asset']),()))]
        try:
            line['activity']=interactions(bars,ms(line['available_from']),
                lambda t: project(e,utc(t),allow_candidate=True))
        except (ValueError,ArithmeticError,KeyError,TypeError):
            line['activity']=None

def zone_activity(zones, rows, cut):
    bars=closed_hours(rows,cut)
    for z in zones:
        z['activity']=interactions(bars,ms(z['confirmed']),lambda _: (z['low'],z['high']))

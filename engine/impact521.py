"""Descriptive event windows only. Never imported by the pricing model."""
import json,math,re,time,tempfile
from pathlib import Path
from events520 import recent,init,stamp,LEADS
M=60000

def impact(rows,when,now):
    # Use the open of the first whole minute on/after the event.
    t=((when+M-1)//M)*M
    if t>=now or t not in rows:return None
    ref=rows[t][1]
    if not math.isfinite(ref) or ref<=0:return None
    out={'ref':ref,'start':t}
    for n in (-15,15,60,120,240,360):
        a,b=sorted((t,t+n*M))
        if b>now or any(i not in rows for i in range(a,b,M)):continue
        x=rows[a][1] if n<0 else rows[b-M][4]
        if math.isfinite(x) and x>0:out[n]=100*((ref/x if n<0 else x/ref)-1)
    return out

def describe(asset,items,bars,now):
    rows={b[0]:b for b in bars if b[0]+M<=now}
    if not rows:return 'No completed candles. Run analysis first.'
    out=[f'5.21 {asset} · Binance perpetual · UTC · through {stamp(max(rows)+M)}',
         'Price change around events. Overlapping windows may share moves.']
    for _,seen,sources,e in items:
        note=e['source'] in LEADS
        label='Owner note' if note else e['source']
        out.append(f"\n{label} · {e['title'][:104]}")
        moments=[]
        if not note and e.get('pub') and not e.get('revision'):
            moments.append(('Publication (retrospective)',e['pub']))
        moments.append(('First seen',seen))
        for name,when in moments:
            r=impact(rows,when,now)
            if not r:
                out.append(name+' · '+stamp(when)+' · no complete data')
                continue
            out.append(f"{name} · {stamp(r['start'])} · ${r['ref']:,.2f}")
            out.append('  '.join(f'{n} {r[k]:+.2f}%' for k,n in [(-15,'Prior 15m'),(15,'15m'),(60,'1h'),(120,'2h'),(240,'4h'),(360,'6h')] if k in r) or 'Pending')
    if not items:out.append('No events in the last seven days.')
    return '\n'.join(out)

def command(asset,*,public_only=False):
    from store56 import connect,restore
    if asset not in ('BTC','ETH'):return 'Use /impact BTC or /impact ETH'
    now=time.time_ns()//1000000
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'prices.json'
        with connect() as c:
            restore(c,'perp53_'+asset+'.json',path,False)
            init(c)
            items=recent(c,now,asset,5,public_only=public_only)
        if not path.exists():return 'Run analysis first.'
        data=json.loads(path.read_text())
        if data.get('symbol')!=asset+'USDT':return 'Price history unavailable.'
        return describe(asset,items,data['bars'],now)

def headlines(block,asset,cut):
    from events520 import prepare,FEEDS
    from datetime import datetime,timezone
    items,_=prepare(block,time.time_ns()//1000000)
    picked=[]
    seen=set()
    for e in sorted(items,key=lambda v:v['pub'] or 0,reverse=True):
        if not e['pub'] or not 0<=cut-e['pub']<=24*3600000:continue
        if e['scope'] not in (asset,'ALL') or e['group_id'] in seen:continue
        if e['scope']=='ALL' and e['topic'] not in ('Inflation','Jobs','Rates','Crypto','ETF','Liquidity'):continue
        if e['source']=='boj' and e['topic']!='Rates' and e['scope']=='ALL':continue
        seen.add(e['group_id'])
        picked.append(dict(source=FEEDS[e['source']],title=e['title'][:175],topic=e['topic'],
                           published=datetime.fromtimestamp(e['pub']/1000,timezone.utc).isoformat()))
        if len(picked)==3:break
    return picked

"""Owner-only pre-event diagnostics. No scoring imports, network calls or user identifiers."""
import json, os, tempfile, time
from pathlib import Path
from events520 import DAY, LEADS, instant, stamp, recent, init
from impact521 import M, impact

def setup(c):
    c.execute("SET LOCAL lock_timeout='250ms'")
    c.execute("SET LOCAL statement_timeout='1200ms'")
    if not c.execute("SELECT to_regclass('fg522_market')").fetchone()[0]:
        c.execute("""CREATE TABLE IF NOT EXISTS fg522_market(
          asset text NOT NULL, bucket bigint NOT NULL, seen bigint NOT NULL,
          data jsonb NOT NULL, PRIMARY KEY(asset,bucket))""")

def market(r,cut,seen):
    f=r.get('perspective') or {}
    if (f.get('delayed') or f.get('minute_proxy') or f.get('cut')!=cut
        or not 0<=cut-f['stamp']<=15000 or not 0<=seen-cut<=5*M):return {}
    d={'cut':cut}
    study=r.get('scenario523') or {}
    if study.get('rev')=='523a' and study.get('tags'):
        d['candidates']=[name+' '+side for name,side in study['tags']]
    obs=r.get('behavior515') or {}
    flow=obs.get('flow')
    end=cut//(5*M)*5*M
    if flow and flow['end']==end:
        d['end']=end
        d['spot'],d['perp']=flow['blocks'][-1][:2]
    for name in ('positions','top','crowd'):
        item=(obs.get('positioning') or {}).get(name)
        if item and item['at']==end-5*M:
            d[name]=item['change']
            d['asof']=item['at']
    for key,age in (('oi_24h',120),('funding',60)):
        v=(r.get('market_tiles') or {}).get(key)
        if v and 0<=seen-instant(v['observed_at'])<=age*M:
            d[key]=v['value']
            d[key+'_time']=instant(v['observed_at'])
    levels=[]
    for line in (r.get('author_levels') or {}).get('levels',[]):
        if line.get('review_status')!='approved' or not line.get('points'):continue
        p=line['points'][-1]
        if 0<p['low']<=p['high']:
            levels.append(max(p['low'],min(p['high'],f['price'])))
    if levels:
        d['level']=min(levels,key=lambda x:abs(x-f['price']))
        d['distance']=100*(d['level']/f['price']-1)
    return d if len(d)>1 else {}

def capture(c,asset,cut,r):
    seen=time.time_ns()//1000000
    data=market(r,cut,seen)
    if not data:return
    setup(c)
    c.execute("""INSERT INTO fg522_market AS old VALUES(%s,%s,%s,%s::jsonb)
        ON CONFLICT(asset,bucket) DO UPDATE SET seen=excluded.seen,data=excluded.data
        WHERE excluded.seen<old.seen""",(asset,seen//M,seen,json.dumps(data,allow_nan=False)))
    c.execute('DELETE FROM fg522_market WHERE asset=%s AND bucket<%s',(asset,(seen-30*DAY)//M))

def prior(c,asset,t):
    return c.execute("""SELECT seen,data FROM fg522_market
        WHERE asset=%s AND bucket BETWEEN %s AND %s AND seen<%s
        AND seen>=%s ORDER BY bucket DESC LIMIT 1""",
        (asset,(t-15*M)//M,t//M,t,t-15*M)).fetchone()

def measure(rows,end,n):
    start=end-n*M
    buy=q=0.
    for t in range(start,end,M):
        b=rows.get(t)
        if not b or not 0<=b[7]<=b[6]<1e20:return
        buy+=b[7]
        q+=b[6]
    a,b=rows[start][1],rows[end-M][4]
    if not (0<a<1e10 and 0<b<1e10 and q>0):return
    return (100*(b/a-1),q,2*buy-q,100*(2*buy/q-1))

def study(rows,t,n):
    # The event minute is never in the pre-window, even at xx:xx:59.
    end=t//M*M
    x=measure(rows,end,n)
    if not x:return
    history=[]
    for j in range(1,7*1440//n+1):
        a=measure(rows,end-j*n*M,n)
        if a:history.append(a)
    d=dict(change=x[0],volume=x[1],delta=x[2],flow=x[3],count=len(history))
    if len(history)>=96:
        for k,name in [(0,'move'),(1,'size'),(3,'pressure')]:
            # Conservative rank: ties cannot create an extreme observation.
            d[name]=100*sum(abs(v[k])<abs(x[k]) for v in history)/len(history)
        d['joint']=max(d['move'],d['pressure'])>=95 and d['size']>=95
    return d

def context(row,t):
    if not row:return 'No prior snapshot within 15m'
    seen,d=row
    parts=['Seen '+stamp(seen)]
    if d.get('candidates'):
        parts.append('Candidates at snapshot: '+', '.join(d['candidates'])[:125])
    if 'end' in d and 0<=t-d['end']<=15*M:
        parts.append(f"15m spot/perp {d['spot']:+.1f}/{d['perp']:+.1f}% to {stamp(d['end'])[-5:]}")
        if d['spot']*d['perp']<0:parts.append('Opposing flows')
    if 'asof' in d and 0<=t-d['asof']<=20*M:
        parts.append('30m Δ long pp to '+stamp(d['asof'])[-5:]+' '+', '.join(
            f"{label} {d[k]:+.2f}" for k,label in [('positions','top positions'),('top','top accounts'),('crowd','all accounts')] if k in d))
        if 'top' in d and 'crowd' in d:
            parts.append(f"Δ gap {d['top']-d['crowd']:+.2f} pp")
        if 'positions' in d and 'top' in d and d['positions']*d['top']<0:
            parts.append('Top positions vs accounts diverge')
    for key,label,age in [('oi_24h','OI 24h',120),('funding','Funding',60)]:
        if key in d and 0<=t-d[key+'_time']<=age*M:
            parts.append(f"{label} {d[key]:+.4f}%")
    if 'level' in d:parts.append(f"Author zone edge/inside {d['level']:,.2f} ({d['distance']:+.2f}%)")
    return ' · '.join(parts) if len(parts)>1 else 'Snapshot inputs stale'

def describe(rows,t):
    out=[]
    for n in (15,60):
        v=study(rows,t,n)
        if not v:
            out.append(f'{n}m · missing bars')
            continue
        line=f"{n}m {v['change']:+.2f}% · perp Δ {v['delta']/1e6:+.2f}M USDT ({v['flow']:+.1f}%)"
        if v['flow']*v['change']<0:line+=' · price opposes flow'
        if 'joint' in v:
            line+=f" · ranks {v['move']:.1f}/{v['size']:.1f}/{v['pressure']:.1f}"
            if v['joint']:line+=' · unusual'
        else:line+=' · insufficient history'
        out.append(line+f" · n={v['count']}")
    return out

def command(asset,*,public_only=False):
    from store56 import connect,restore
    if os.getenv('FG_BEFORE_522')=='0':return 'Pre-event study disabled.'
    if asset not in ('BTC','ETH'):return 'Use /before BTC or /before ETH'
    now=time.time_ns()//1000000
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'prices.json'
        with connect() as c:
            restore(c,'perp53_'+asset+'.json',path,False)
            if not path.exists():return 'Run analysis first.'
            data=json.loads(path.read_text())
            if data.get('symbol')!=asset+'USDT':return 'Symbol mismatch.'
            rows={b[0]:b for b in data['bars'] if b[0]+M<=now}
            if not rows:return 'Run analysis first.'
            init(c)
            setup(c)
            cut=max(rows)+M
            lines=[f'5.22 {asset} · UTC · scores unchanged','Ranks |return| / volume / |imbalance| · retrospective',
                   'Last closed bars through '+stamp(cut)]
            lines.extend(describe(rows,cut))
            lines.append(context(prior(c,asset,now),now))
            for _,seen,_,e in recent(c,now,asset,3,public_only=public_only):
                pub=e.get('pub')
                published=bool(pub and pub<=seen and not e.get('revision') and e['source'] not in LEADS)
                t=pub if published else seen
                tag='Published' if published else 'First seen only'
                lines.append(f"\n{tag} {stamp(t)} · {e['source']} · {e['title'][:74]}")
                lines.extend(describe(rows,t))
                lines.append(context(prior(c,asset,t),t))
                post=impact(rows,t,now) or {}
                lines.append('After · '+(' / '.join(f'{k}m {post[k]:+.2f}%' for k in (15,60,120,360) if k in post) or 'pending or gaps'))
    return '\n'.join(lines)

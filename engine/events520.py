"""Independent public release ledger and private owner observations. No model input."""
import hashlib,html,json,re,time,unicodedata
from datetime import datetime,timezone
from urllib.parse import urlsplit

DAY=86400000
CHANNELS={'tg_kv':'kopeechkav','tg_mt':'markettwits'}
FEEDS={'fed_policy':'Fed policy','fed_speeches':'Fed speech','bls':'BLS','boj':'BoJ','sec':'SEC'}
LEADS={'mt':'MarketTwits','kv':'Kopeechka','own':'Owner'}
RULES=[
 ('Bonds',r'government bonds?|\bjgb\b|bond market|гособлигац'),
 ('ETF',r'\betfs?\b|exchange.traded funds?'),
 ('Inflation',r'\b(cpi|pce|ppi)\b|inflation|consumer price|инфляц'),
 ('Jobs',r'payroll|employment|labou?r|занятост|безработ'),
 ('Rates',r'fomc|monetary|interest rate|federal funds|ставк|фрс'),
 ('Security',r'hack|exploit|theft|взлом|краж'),
 ('Holdings',r'acquir|purchas|holdings?|accumulat|купил|покуп|накопл'),
 ('Liquidity',r'liquidity|repo facility|ликвидност'),
 ('Regulation',r'regulat|lawsuit|approv|filing|регулир|одобр'),
 ('Crypto',r'\b(btc|eth)\b|crypto|digital assets?|bitcoin|ethereum|битко|эфир|крипт')]
def stamp(ms):
    return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat()[:16].replace('T',' ')
def instant(raw):
    dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
    if dt.utcoffset() is None:raise ValueError('missing timezone')
    return int(dt.timestamp()*1000)
def digest(*args):
    return hashlib.sha256(json.dumps(args,ensure_ascii=False).encode()).hexdigest()
def clean(title):
    if not isinstance(title,str):raise ValueError('title')
    s=re.sub(r'<[^>]*>|[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e]', ' ',html.unescape(title))
    s=' '.join(unicodedata.normalize('NFKC',s).split())
    if len(s)<4 or len(s)>500:raise ValueError('length')
    return s
def event(source,title,seen,pub=None,scope=None,link='',revision=''):
    title=clean(title)
    text=title.casefold()
    btc=bool(re.search(r'\bbtc\b|bitcoin|битко',text))
    eth=bool(re.search(r'\beth\b|ethereum|эфири',text))
    if scope is None:scope='BTC' if btc and not eth else 'ETH' if eth and not btc else 'ALL'
    topic=next((k for k,rx in RULES if re.search(rx,text)),FEEDS.get(source,'Other'))
    # Exact normalized match within one UTC day. Keep numbers, signs and negation.
    group=digest('note' if source in LEADS else 'feed',scope,(pub or seen)//DAY,text)
    return dict(id=digest(group,source,link,pub,revision),group_id=group,source=source,
                title=title,scope=scope,topic=topic,seen=seen,pub=pub,link=link,revision=revision)
def prepare(block,now):
    available=sorted(set(block.get('sections') or {})&FEEDS.keys())
    items={}
    bad=0
    for r in (block.get('records') or [])[:500]:
        try:
            source=r['source']
            if source not in FEEDS:continue
            seen=instant(r['observed_at_utc'])
            if seen>now or seen<now-DAY:raise ValueError('clock')
            raw=r.get('published_at_utc')
            pub=instant(raw) if raw else None
            if pub is None:
                day=datetime.strptime(r['publication_date'],'%Y-%m-%d').replace(tzinfo=timezone.utc)
                when=int(day.timestamp()*1000)
            else:when=pub
            if when>seen:raise ValueError('future')
            if seen-when>7*DAY:continue
            rev=r.get('updated_at_utc') or ''
            if rev and instant(rev)>seen:raise ValueError('future edit')
            link=r['url']
            u=urlsplit(link)
            if u.scheme not in ('https','http') or not u.hostname or u.username or len(link)>1024:raise ValueError('link')
            e=event(source,r['title'],seen,pub,link=link,revision=rev or (r.get('publication_date') if not pub else ''))
            items[e['id']]=e
        except (KeyError,TypeError,ValueError,OverflowError,AttributeError):bad+=1
    return list(items.values()),dict(at=now,available=available,rejected=bad,accepted=len(items))

def init(c):
    c.execute("SET LOCAL lock_timeout='250ms'")
    c.execute("SET LOCAL statement_timeout='1200ms'")
    if not c.execute("SELECT to_regclass('fg520_events')").fetchone()[0]:
        c.execute("""CREATE TABLE IF NOT EXISTS fg520_events(
            id text PRIMARY KEY, group_id text NOT NULL, source text NOT NULL,
            seen bigint NOT NULL, pub bigint, data jsonb NOT NULL)""")
        c.execute('CREATE INDEX IF NOT EXISTS fg520_seen ON fg520_events(seen DESC)')
def write(c,items,status=None):
    init(c)
    if items:
        c.execute("""INSERT INTO fg520_events AS old (id,group_id,source,seen,pub,data)
           SELECT x->>'id',x->>'group_id',x->>'source',(x->>'seen')::bigint,(x->>'pub')::bigint,x
           FROM jsonb_array_elements(%s::jsonb) x ORDER BY x->>'id'
           ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,data=excluded.data WHERE old.seen>excluded.seen""",
           (json.dumps(items),))
    if status:
        c.execute("""INSERT INTO fg520_events AS old VALUES('health','health','health',%s,NULL,%s::jsonb)
            ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,data=excluded.data WHERE old.seen<excluded.seen""",
            (status['at'],json.dumps(status)))
def capture(c,block):
    items,status=prepare(block or {},time.time_ns()//1000000)
    status['counts']={k:sum(e['source']==k for e in items) for k in status['available']}
    status['errors']={}
    for k,x in ((block or {}).get('errors') or {}).items():
        if k not in FEEDS:continue
        match=re.search(r'HTTP Error (\d{3})',str(x))
        status['errors'][k]='HTTP '+match[1] if match else next((code for code in ('TimeoutError','ValueError','URLError','ParseError') if str(x).startswith(code)), 'feed error')
    write(c,items,status)

def recent(c,cut,scope='ALL',limit=8,*,public_only=False):
    # Only information already observed at cut. Do not backdate a later discovery.
    rows=c.execute("""SELECT group_id,min(seen),array_agg(DISTINCT source),
        (array_agg(data ORDER BY seen,id))[1]
        FROM fg520_events WHERE source<>'health' AND seen BETWEEN %s AND %s
        AND (NOT %s OR source=ANY(%s::text[])) AND (%s='ALL' OR data->>'scope' IN ('ALL',%s))
        GROUP BY group_id ORDER BY coalesce(max(pub),min(seen)) DESC,min(seen) DESC,group_id LIMIT %s""",
        (cut-7*DAY,cut,public_only,list(FEEDS),scope,scope,limit)).fetchall()
    return rows
def command(cmd,args,*,public_only=False):
    if public_only and cmd!='/events':return 'Owner only.'
    from store56 import connect
    now=time.time_ns()//1000000
    if cmd=='/event':
        parts=args.split(maxsplit=2)
        if len(parts)!=3 or parts[0].upper() not in ('BTC','ETH','ALL') or parts[1].lower() not in LEADS:
            return 'Usage: /event BTC|ETH|ALL mt|kv|own your own factual note'
        if len(parts[2])>220 or re.search(r'https?://|t[.]me/',parts[2],re.I):
            return 'Use your own note, 4–220 characters, without links.'
        try:e=event(parts[1].lower(),parts[2],now,scope=parts[0].upper())
        except ValueError:return 'Invalid note.'
        with connect() as c:write(c,[e])
        return 'Recorded · unverified owner note · '+e['scope']+' · '+e['topic']+' · scores unchanged'
    scope=args.strip().upper() or 'ALL'
    if scope not in ('BTC','ETH','ALL'):return 'Usage: /events [BTC|ETH|ALL]'
    with connect() as c:
        init(c)
        status=c.execute("SELECT data FROM fg520_events WHERE id='health'").fetchone()
        rows=recent(c,now,scope,public_only=public_only)
        delivered=[] if public_only else c.execute(
            "SELECT DISTINCT ON (source) source,seen,data->>'ingest' FROM fg520_events WHERE source=ANY(%s::text[]) ORDER BY source,seen DESC",
            (list(CHANNELS),)).fetchall()
    out=['5.24 · News research · UTC · scores unchanged']
    if not public_only:
        latest={k:mode+' '+stamp(t) for k,t,mode in delivered}
        out.extend('@'+name+' · '+latest.get(k,'no posts received') for k,name in CHANNELS.items())
    if status:
        v=status[0]
        missing=[(FEEDS[k]+' '+v.get('errors',{}).get(k,'')).strip() for k in FEEDS if k not in v['available']]
        out.append(f"RSS {len(v['available'])}/5 · {stamp(v['at'])} · accepted {v['accepted']} · rejected {v['rejected']}")
        if missing:out.append('Unavailable · '+', '.join(missing))
        if v.get('counts'):out.append('Feed items · '+', '.join(FEEDS[k]+' '+str(n) for k,n in v['counts'].items() if k in FEEDS))
    else:out.append('No RSS scan recorded yet.')
    for _,seen,sources,e in rows:
        manual=e['source'] in LEADS
        names=', '.join({**FEEDS,**LEADS,**CHANNELS}[k] for k in sources)
        label='Unverified note' if manual else ('Published '+stamp(e['pub']) if e['pub'] else 'Publication time unknown')
        topic=e['topic'] if e['source'] in CHANNELS else event(e['source'],e['title'],seen,scope=e['scope'])['topic']
        if topic in FEEDS.values():topic='Official release'
        out.append(f"{names} · {e['scope']} · {topic}\n{label} · seen {stamp(seen)}\n{e['title'][:155]}")
    if not rows:out.append('No events in the last 7 days.')
    return '\n\n'.join(out)

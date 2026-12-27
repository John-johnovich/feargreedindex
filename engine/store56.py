"""Dedicated Prisma Postgres DB. Durable history and forecasts, scoped scratch per invocation."""
import os,json,gzip,time,tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse,unquote_plus
from contextvars import ContextVar

stage=ContextVar('cloud_stage',default='startup')
def db_url(raw):
    url=raw.strip()
    if urlparse(url).scheme not in ('postgres','postgresql'):
        raise ValueError('Use PostgreSQL TCP URL')
    head,_,query=url.partition('?')
    kept=[]
    for pair in query.split('&'):
        if not pair:continue
        k,_,v=pair.partition('=')
        k=unquote_plus(k)
        if k in ('pgbouncer','connection_limit','pool_timeout','statement_cache_size'):continue
        if k=='schema' and unquote_plus(v)=='public':continue
        kept.append(pair)
    return head+('?'+'&'.join(kept) if kept else '')
import psycopg
from perspective55 import ForwardJournal
from fg_dashboard import Dashboard
from compute56 import calculate

def connect():
    stage.set('DATABASE_URL')
    url=db_url(os.environ['DATABASE_URL'])
    psycopg.conninfo.conninfo_to_dict(url)
    stage.set('postgres_connect')
    options={} if not urlparse(url).hostname else {'sslmode':'require'}
    return psycopg.connect(url,connect_timeout=12,prepare_threshold=None,**options)

def schema(c):
    c.execute('''CREATE TABLE IF NOT EXISTS fg56_files(
      name text PRIMARY KEY, stamp bigint NOT NULL, content bytea NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS fg56_runs(
      id bigserial PRIMARY KEY, asset text NOT NULL, clicked bigint NOT NULL,
      ready bigint, start bigint, payload text, state text NOT NULL,
      retry bigint DEFAULT 0,error text,actual text, imported text UNIQUE)''')
    c.execute('CREATE INDEX IF NOT EXISTS fg56_due ON fg56_runs(state,retry,start)')

def save(c,name,raw,stamp=0):
    c.execute('''INSERT INTO fg56_files VALUES(%s,%s,%s)
      ON CONFLICT(name) DO UPDATE SET stamp=excluded.stamp,content=excluded.content
      WHERE fg56_files.stamp<=excluded.stamp''',(name,stamp,gzip.compress(raw,compresslevel=3,mtime=0)))

def restore(c,name,path,required=True):
    # Bound individual result rows for poolers. Content stays consistent in this statement.
    stage.set("read_"+name)
    chunks=c.execute('''SELECT substring(content from i for 262144) FROM fg56_files,
      LATERAL generate_series(1,octet_length(content),262144) i WHERE name=%s ORDER BY i''',(name,),binary=True).fetchall()
    if not chunks:
        if required:raise RuntimeError('Run migration')
        return
    stage.set("unpack_"+name)
    path.write_bytes(gzip.decompress(b''.join(bytes(row[0]) for row in chunks)))

class Connection:
    """Adapt the fixed SQL statements of both existing journal reports."""
    def __init__(self,guest=False):
        self.table=' fg5102_test_runs' if guest else ' fg56_runs'
        self.pg=connect()
        self.pg.autocommit=True
    def execute(self,sql,args=()):
        return self.pg.execute(sql.replace(' runs',self.table).replace('?','%s'),args)
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def close(self):self.pg.close()

class CloudJournal(ForwardJournal):
    social_enabled=True
    def __init__(self):pass
    def db(self):return Connection()
    guest=False

    def permitted(self):return True

    def save_forecast(self,asset,cut,encoded,state):
        # Same request clock on both attempts. The dispatch lock serializes each account.
        table='fg5102_test_runs' if self.guest else 'fg56_runs'
        for attempt in range(2):
            try:
                self.write_stage='consent'
                if not self.permitted():return 'access_changed'
                self.write_stage='connect'
                with connect() as db:
                    if attempt:
                        self.write_stage='reconcile'
                        existing=db.execute(f"SELECT id FROM {table} WHERE asset=%s AND start=%s AND payload=%s LIMIT 1",
                            (asset,cut,encoded)).fetchone()
                        if existing:return existing[0]
                    self.write_stage='insert'
                    row=db.execute(f"INSERT INTO {table}(asset,clicked,ready,start,payload,state) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",
                        (asset,cut,time.time_ns()//1000000,cut,encoded,state)).fetchone()
                    if not row or type(row[0]) is not int:raise ValueError('missing receipt')
                    self.write_stage='commit'
                return row[0]
            except Exception as exc:
                code=getattr(exc,'sqlstate',None) or ''
                if attempt:raise
                if self.guest and code=='42P01':
                    self.write_stage='schema'
                    if not self.permitted():return 'access_changed'
                    test_table(create=True)
                elif (self.write_stage=='consent' or code.startswith('08') or
                      code in ('40001','40P01','53300','57P01','57P03') or
                      (not code and isinstance(exc,(psycopg.OperationalError,OSError)))):
                    time.sleep(.25)
                else:raise


def test_table(create=False):
    with connect() as db:
        if db.execute("SELECT to_regclass('fg5102_test_runs')").fetchone()[0]:
            return True
        if not create:return False
        db.execute('''CREATE TABLE IF NOT EXISTS fg5102_test_runs(
          id bigserial PRIMARY KEY, asset text NOT NULL, clicked bigint NOT NULL,
          ready bigint, start bigint, payload text, state text NOT NULL,
          retry bigint DEFAULT 0,error text,actual text)''')
        db.execute('CREATE INDEX IF NOT EXISTS fg5102_due ON fg5102_test_runs(state,retry,start)')
        return True


class GuestJournal(CloudJournal):
    social_enabled=True
    def __init__(self,allowed=None):self.allowed=allowed
    def db(self):return Connection(guest=True)
    guest=True
    def permitted(self):return bool(self.allowed and self.allowed())


def settle_test(**kwargs):
    try:
        if test_table():GuestJournal().settle(**kwargs)
        return True
    except Exception as exc:
        print('Guest check unavailable',type(exc).__name__,flush=True)


def run(asset,cut,owner,guest_allowed=None):
    if asset not in ('BTC','ETH'):raise ValueError('asset')
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        kb=root/'levels.sqlite3'
        ds=root/(asset.lower()+'_research.jsonl')
        caches=['perp53_'+a+'.json' for a in ('BTC','ETH')]
        with connect() as c:
            restore(c,ds.name,ds)
            restore(c,'levels',kb,False)
            for name in caches:restore(c,name,root/name,False)
            stage.set('settings_'+asset)
            meta=c.execute('SELECT content FROM fg56_files WHERE name=%s',('settings_'+asset,)).fetchone()
        settings=json.loads(gzip.decompress(bytes(meta[0])))
        stage.set("dashboard")
        app=Dashboard(dataset_root=root,datasets={asset:ds},kb_db=kb if kb.exists() else None,
                      include_candidates=True,allow_usd_reference=True)
        for name in ('session_reports','synthesis_reports','regime_limits'):
            setattr(app,name,{asset:settings[name]} if name in settings else {})
        if owner:app.forward=CloudJournal()
        elif guest_allowed:
            app.guest_mode=True
            app.forward=GuestJournal(guest_allowed)
        stage.set("analysis")
        app.live_positioning=True
        # Retain only the existing public RSS block outside the forecast payload.
        feed=[]
        def observe(*args,**kwargs):
            snapshot=collect(*args,**kwargs)
            try:feed.append(snapshot['blocks']['news'])
            except (KeyError,TypeError):pass
            return snapshot
        if os.getenv("FG_NEWS_520")!="0":
            collect=app.collector
            app.collector=observe
        out=calculate(app,asset,cut)
        try:
            with connect() as c:
                for name in caches:
                    path=root/name
                    if path.exists():
                        raw=path.read_bytes()
                        save(c,name,raw,json.loads(raw)['bars'][-1][0])
                if feed:
                    c.commit()
                    try:
                        from events520 import capture
                        with c.transaction():capture(c,feed[-1])
                    except Exception as exc:print('news ledger',type(exc).__name__)
                if os.getenv('FG_NEWS_520')!='0' and os.getenv('FG_BEFORE_522')!='0':
                    try:
                        if not feed:c.commit()
                        from before522 import capture
                        with c.transaction():capture(c,asset,cut,out.get('result') or {})
                    except Exception as exc:print('pre-event capture',type(exc).__name__)
        except Exception as exc:print('minute cache',type(exc).__name__)
        if not (out.get('result') or {}).get('perspective'):
            return {'status':'unavailable'}
        if feed:
            try:
                from impact521 import headlines
                out['result']['headlines']=headlines(feed[-1],asset,cut)
            except Exception:out['result']['headlines']=[]
        return out

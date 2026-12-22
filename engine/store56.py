"""Dedicated Prisma Postgres DB. Durable history and forecasts, scoped scratch per invocation."""
import os,json,gzip,time,tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from perspective55 import ForwardJournal
from fg_dashboard import Dashboard
from compute56 import calculate

def connect():
    url=os.environ['DATABASE_URL'].strip()
    if urlparse(url).scheme not in ('postgres','postgresql'):
        raise ValueError('Use PostgreSQL TCP URL')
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
    chunks=c.execute('''SELECT substring(content from i for 262144) FROM fg56_files,
      LATERAL generate_series(1,octet_length(content),262144) i WHERE name=%s ORDER BY i''',(name,)).fetchall()
    if not chunks:
        if required:raise RuntimeError('Run migration')
        return
    path.write_bytes(gzip.decompress(b''.join(bytes(row[0]) for row in chunks)))

class Connection:
    """Adapt the fixed SQL statements of both existing journal reports."""
    def __init__(self):
        self.pg=connect()
        self.pg.autocommit=True
    def execute(self,sql,args=()):
        return self.pg.execute(sql.replace(' runs',' fg56_runs').replace('?','%s'),args)
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def close(self):self.pg.close()

class CloudJournal(ForwardJournal):
    def __init__(self):pass
    def db(self):return Connection()

def run(asset,cut,owner):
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
            meta=c.execute('SELECT content FROM fg56_files WHERE name=%s',('settings_'+asset,)).fetchone()
        settings=json.loads(gzip.decompress(bytes(meta[0])))
        app=Dashboard(dataset_root=root,datasets={asset:ds},kb_db=kb if kb.exists() else None,
                      include_candidates=True,allow_usd_reference=True)
        for name in ('session_reports','synthesis_reports','regime_limits'):
            setattr(app,name,{asset:settings[name]} if name in settings else {})
        if owner:app.forward=CloudJournal()
        out=calculate(app,asset,cut)
        try:
            with connect() as c:
                for name in caches:
                    path=root/name
                    if path.exists():
                        raw=path.read_bytes()
                        save(c,name,raw,json.loads(raw)['bars'][-1][0])
        except Exception as exc:print('minute cache',type(exc).__name__)
        if not (out.get('result') or {}).get('perspective'):
            return {'status':'unavailable'}
        return out

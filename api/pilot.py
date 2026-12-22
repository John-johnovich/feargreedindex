"""Single Vercel Python endpoint. Deployment secrets are server-side only."""
import os,sys,time,hmac,hashlib,json,re,secrets
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from urllib.request import Request,urlopen
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'engine'))
from access56 import authenticated_id,redis
from compute56 import handle_message
from store56 import run,CloudJournal,connect

def cfg():
    token=os.environ['FG_BOT_TOKEN'].strip()
    config=os.environ['FG_PILOT'].strip()
    owner,key=config.split(':')
    if not re.fullmatch('[1-9][0-9]{0,15}',owner) or not hmac.compare_digest(
            key,hmac.digest(b'WebAppData',token.encode(),'sha256').hex()):
        raise ValueError('Bot settings')
    url=os.environ['FG_APP_URL'].strip().rstrip('/')
    if not re.fullmatch('https://[A-Za-z0-9.-]+',url):raise ValueError('URL')
    return token,owner,key,'fg51:'+hashlib.sha256(config.encode()).hexdigest()[:18]+':',url

class Guests:
    def __init__(self,prefix):self.name=prefix+'guest'
    def call(self,op,**kw):
        if op=='allow':redis('SET',self.name,kw['account'])
        elif op=='revoke':redis('DEL',self.name)
        return {'guest':str(redis('GET',self.name) or '')}

def telegram(method,**kw):
    req=Request('https://api.telegram.org/bot'+cfg()[0]+'/'+method,json.dumps(kw).encode(),
                {'Content-Type':'application/json'})
    with urlopen(req,timeout=9) as res:return json.load(res)['result']

def settle():
    try:CloudJournal().settle()
    except Exception as exc:print('settlement',type(exc).__name__)

def check_storage():
    with connect() as c:
        return c.execute("""SELECT has_table_privilege(current_user,'fg56_runs','INSERT')
             AND has_table_privilege(current_user,'fg56_runs','UPDATE')
             AND has_table_privilege(current_user,'fg56_runs','SELECT')
             AND has_sequence_privilege(current_user,'fg56_runs_id_seq','USAGE')""").fetchone()[0]

def dispatch(d,headers):
    cut=time.time_ns()//1000000
    token,owner,key,prefix,url=cfg()
    guests=Guests(prefix)
    secret=headers.get('X-Telegram-Bot-Api-Secret-Token','')
    if secret:
        if not hmac.compare_digest(secret,hmac.digest(token.encode(),b'fg56-hook','sha256').hex()):
            return 403,{}
        uid=d.get('update_id')
        if type(uid)!=int:return 400,{}
        name=prefix+'update:'+str(uid)
        if redis('SET',name,'1','NX','EX',86400):
            try:
                handle_message(telegram,SimpleNamespace(forward=CloudJournal()),int(owner),url,d.get('message') or {},guests)
            except Exception:
                redis('DEL',name)
                raise
        return 200,{'ok':True}
    asset=d.get('asset')
    if asset not in ('BTC','ETH'):return 400,{}
    op=d.get('op')
    probe=op=='probe'
    if probe:
        stamp=d.get('stamp')
        if type(stamp)!=int or abs(time.time()-stamp)>90:return 403,{}
        signed=f'{url}|{asset}|{stamp}'
        if not hmac.compare_digest(str(d.get('signature','')),hmac.digest(token.encode(),signed.encode(),'sha256').hex()):
            return 403,{}
        account=owner
    else:
        if op!='run' or d.get('version')!='5.6':return 400,{}
        account=authenticated_id(d.get('auth'),key)
        if not account or not re.fullmatch('[1-9][0-9]{0,15}',account):return 401,{}
        if account!=owner and guests.call('guest')['guest']!=account:return 401,{}
    lock=prefix+'busy56:'+account
    nonce=secrets.token_hex(12)
    if not redis('SET',lock,nonce,'NX','EX',320):return 409,{}
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            if account==owner and not probe:pool.submit(settle)
            result=run(asset,cut,account==owner and not probe)
        r=result.get('result') or {}
        f=r.get('perspective') or {}
        if probe:
            storage_ok=check_storage()
            cron_ok=len(os.getenv('CRON_SECRET',''))>=16
            ok=bool(storage_ok and cron_ok and f.get('samples') and not f.get('minute_proxy',True) and not f.get('delayed',True)
                    and r.get('available_sections') and r.get('asset')==asset and r.get('pilot')=='5.6')
            return 200,dict(ready=ok,storage=storage_ok,cron=cron_ok,asset=asset,matches=f.get('samples',0),
                quote=bool(f) and not f.get('minute_proxy'),sections=r.get('available_sections',0),
                levels=len(r.get('author_levels',{}).get('levels',[])),
                hourly=r.get('research',{}).get('status'),elapsed_s=round(time.time()-cut/1000,1),
                proof=hmac.digest(token.encode(),('ready|'+signed+'|'+str(ok)).encode(),'sha256').hex())
        if account!=owner and guests.call('guest')['guest']!=account:return 401,{}
        if not f:return 502,{}
        return 200,result
    finally:
        try:redis('EVAL',"if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end return 0",1,lock,nonce)
        except Exception:print('Lock release deferred')

class handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,code,obj):
        raw=json.dumps(obj,allow_nan=False,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','private, no-store')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def do_GET(self):
        key=os.getenv('CRON_SECRET','')
        if len(key)<16 or not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+key):
            return self.reply(401,{})
        try:
            CloudJournal().settle()
            self.reply(200,{'ok':True})
        except Exception:self.reply(503,{})
    def do_POST(self):
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=1000000 or self.headers.get_content_type()!='application/json':
                return self.reply(400,{})
            d=json.loads(self.rfile.read(n))
            code,obj=dispatch(d,self.headers) if isinstance(d,dict) else (400,{})
        except Exception as exc:
            print('Cloud request failed',type(exc).__name__)
            code,obj=503,{}
        self.reply(code,obj)

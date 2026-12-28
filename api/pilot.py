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
import stars525 as stars
from store56 import run,CloudJournal,connect,stage,GuestJournal,test_table,settle_test

def cfg():
    stage.set("FG_BOT_TOKEN")
    token=os.environ['FG_BOT_TOKEN'].strip()
    stage.set("FG_PILOT")
    config=os.environ['FG_PILOT'].strip()
    owner,key=config.split(':')
    if not re.fullmatch('[1-9][0-9]{0,15}',owner) or not hmac.compare_digest(
            key,hmac.digest(b'WebAppData',token.encode(),'sha256').hex()):
        raise ValueError('Bot settings')
    stage.set("FG_APP_URL")
    url=os.environ['FG_APP_URL'].strip().rstrip('/')
    if not re.fullmatch('https://[A-Za-z0-9.-]+',url):raise ValueError('URL')
    return token,owner,key,'fg51:'+hashlib.sha256(config.encode()).hexdigest()[:18]+':',url

class Guests:
    def __init__(self,prefix):self.name=prefix+'guest'
    def subscriber(self,uid):
        try:
            if stars.expiry(uid)>time.time():return True
        except Exception:pass
        channel=os.getenv('FG_CHANNEL_ID','').strip()
        if not re.fullmatch(r'(?:-100[0-9]{5,16}|@[a-zA-Z][a-zA-Z0-9_]{4,31})',channel):return False
        member=telegram('getChatMember',chat_id=channel,user_id=int(uid))
        return (str(member.get('user',{}).get('id'))==str(uid)
                and member.get('status') in ('creator','administrator','member'))
    def guest_log(self):
        return GuestJournal() if test_table() else None
    def ticket(self,uid):
        value=str(redis('GET',self.name+':opt') or '')
        return value if value.startswith(uid+':') else ''
    def consent(self,uid,cmd):
        if self.call('guest')['guest']!=uid:return 'Access expired.'
        key=self.name+':opt'
        if cmd=='/journal_on' and not self.ticket(uid):
            try:test_table(create=True)
            except Exception:return 'Log unavailable. Check database permissions.'
            if self.call('guest')['guest']!=uid:return 'Access expired.'
            redis('SET',key,uid+':'+secrets.token_hex(16))
        elif cmd=='/journal_off':
            redis('DEL',key)
        if not self.ticket(uid):return 'Test log OFF'
        return 'Test log ON · Check the receipt after Run analysis.'
    def can_read(self,uid):
        return (self.call('guest')['guest']==str(uid) and
                str(redis('GET',self.name+':research') or '')==str(uid))
    def research(self,enable):
        uid=self.call('guest')['guest']
        if not uid:return 'No active guest.'
        if enable:redis('SET',self.name+':research',uid)
        else:redis('DEL',self.name+':research')
        return 'Guest research view '+('ON' if enable else 'OFF')+' · Run analysis again.'
    def call(self,op,**kw):
        if op in ('allow','revoke'):redis('DEL',self.name+':research')
        if op in ('allow','revoke'):redis('DEL',self.name+':opt')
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
        stage.set("journal_permissions")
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
                if stars.handle(d,telegram,connect,int(time.time())):pass
                elif d.get('channel_post'):
                    from telegram524 import capture
                    capture(d['channel_post'])
                else:handle_message(telegram,SimpleNamespace(forward=CloudJournal()),int(owner),url,d.get('message') or {},guests)
            except Exception:
                redis('DEL',name)
                raise
        return 200,{'ok':True}
    if d.get('op') in ('account','invoice'):
        account=authenticated_id(d.get('auth'),key)
        if not account or not re.fullmatch('[1-9][0-9]{0,15}',account):return 401,{}
        if d['op']=='account':
            return 200,dict(expires=stars.expiry(account),offers=stars.offers(),owner=account==owner,
                            terms=os.getenv('FG_TERMS',''),support=os.getenv('FG_SUPPORT',''))
        kind=d.get('kind')
        if kind not in ('tip','pass') or kind not in stars.offers():return 400,{}
        if not redis('SET',prefix+'invoice:'+account,'1','NX','EX',10):return 429,{}
        with connect() as db:bill=stars.invoice(db,account,kind,int(time.time()))
        return 200,{'url':telegram('createInvoiceLink',**bill)}
    asset=d.get('asset')
    if asset not in ('BTC','ETH'):return 400,{}
    op=d.get('op')
    subscriber=False
    probe=op=='probe'
    if op=='web525':
        shared=os.getenv('WEB_SHARED_KEY','')
        payer,nonce,stamp=(d.get(k) for k in ('payer','nonce','stamp'))
        if (len(shared)<40 or type(stamp)!=int or abs(time.time()-stamp)>60 or
            not re.fullmatch('0x[0-9A-Fa-f]{40}',str(payer)) or not re.fullmatch('[0-9a-f]{48}',str(nonce))):return 403,{}
        expected=hmac.digest(shared.encode(),f'{payer}|{asset}|{nonce}|{stamp}'.encode(),'sha256').hex()
        if not hmac.compare_digest(expected.encode(),str(d.get('signature')).encode()):return 403,{}
        if not redis('SET',prefix+'nonce525:'+nonce,'1','NX','EX',130):return 403,{}
        account='web'+hashlib.sha256(payer.lower().encode()).hexdigest()
        if not redis('SET',prefix+'web525:'+account,'1','NX','EX',30):return 429,{}
        subscriber=True
    elif probe:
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
        if account!=owner and guests.call('guest')['guest']!=account:
            try:subscriber=guests.subscriber(account)
            except Exception:return 503,{}
            if not subscriber:return 401,{}
            if not redis('SET',prefix+'channel521:'+account,'1','NX','EX',30):return 429,{}
    lock=prefix+'busy56:'+account
    nonce=secrets.token_hex(12)
    stage.set('redis_lock')
    if not redis('SET',lock,nonce,'NX','EX',320):return 409,{}
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            if account==owner and not probe:pool.submit(settle)
            stage.set("analysis")
            ticket=''
            log_state='off'
            if account!=owner and not subscriber:
                try:ticket=guests.ticket(account)
                except Exception:log_state='consent_unavailable'
            if ticket:
                # Drain a small batch on subsequent analyses as well as the daily cron.
                pool.submit(settle_test,limit=3,deadline=time.monotonic()+8)
                def allowed():
                    return guests.call('guest')['guest']==account and guests.ticket(account)==ticket
                result=run(asset,cut,False,guest_allowed=allowed)
            else:
                result=run(asset,cut,account==owner and not probe)
        stage.set('analysis_result')
        r=result.get('result') or {}
        f=r.get('perspective') or {}
        if probe:
            storage_ok=check_storage()
            stage.set('probe_result')
            cron_ok=len(os.getenv('CRON_SECRET',''))>=16
            ok=bool(storage_ok and cron_ok and f.get('samples') and not f.get('minute_proxy',True) and not f.get('delayed',True)
                    and r.get('available_sections') and r.get('asset')==asset and r.get('pilot')=='5.6')
            return 200,dict(ready=ok,storage=storage_ok,cron=cron_ok,asset=asset,matches=f.get('samples',0),
                quote=bool(f) and not f.get('minute_proxy'),sections=r.get('available_sections',0),
                levels=len((r.get('author_levels') or {}).get('levels') or []),
                hourly=(r.get('research') or {}).get('status'),elapsed_s=round(time.time()-cut/1000,1),
                proof=hmac.digest(token.encode(),('ready|'+signed+'|'+str(ok)).encode(),'sha256').hex())
        if op=='web525':
            if not f.get('samples') or f.get('delayed') or f.get('minute_proxy'):return 502,{}
            study=r.get('trajectory524') or {}
            return 200,dict(asset=asset,price=f['price'],cut=f['cut'],n=f['samples'],
                long=f['long']['pct'],short=f['short']['pct'],mae=study.get('mae',{}).get('6h'),motifs=study.get('n'))
        if not subscriber and account!=owner and guests.call('guest')['guest']!=account:return 401,{}
        if not f:return 502,{}
        if account!=owner and not ticket:r['receipt']=log_state
        research=account==owner
        if not research and not subscriber:
            try:research=str(redis('GET',guests.name+':research') or '')==account
            except Exception:research=False
        r['researchAccess']=research
        if not research:
            study=r.get('trajectory524')
            if study and (stars.offers().get('pass') or os.getenv('FG_PASS_READ')=='1'):
                try:
                    if stars.expiry(account)>time.time():
                        r['pro525']={'n':study['n'],'mae':study['mae']}
                except Exception:pass
            if 'scenario523' in r:
                r['scenario523']={'room':r['scenario523']['room']}
            for key in ('metrics','analysis','path_risk','drawdown_curve','regimes','synthesis','validation','target_speed'):
                r.pop(key,None)
            for key in ('features','baseline_n','eligible','available','days','spot_used','oi_used'):
                f.pop(key,None)
            for side in ('long','short'):
                if isinstance(f.get(side),dict):
                    f[side]={k:v for k,v in f[side].items() if k in ('hits','pct','direction','first')}
            assessment=r.get('assessment') or {}
            assessment.pop('paths',None)
            for v in ((r.get('outlook57') or {}).get('sides') or {}).values():
                v.pop('positives',None)
                v.pop('risks',None)
            if subscriber:
                levels=r.get('author_levels') or {}
                levels['levels']=[l for l in levels.get('levels',[]) if l.get('review_status')=='approved']
                levels.pop('excluded',None)
                for l in levels['levels']:l.pop('forecasts',None)
            if r.get('fast519'):r['fast519']={k:v for k,v in r['fast519'].items() if k not in ('studies','background')}
            for k in ('trajectory524','receipt_detail','horizons511','intraday','pressure512','turn517','adaptive516','behavior515','research','context58'):
                r.pop(k,None)
            if isinstance((r.get('assessment') or {}).get('pair'),dict):r['assessment']['pair'].pop('study',None)
            for group in (r.get('reaction513') or {}).values():group.pop('flows',None)
        return 200,result
    finally:
        try:redis('EVAL',"if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end return 0",1,lock,nonce)
        except Exception:print('Lock release deferred')

def failure(d,exc):
    import traceback
    f=traceback.extract_tb(exc.__traceback__)[-1]
    kind=type(exc).__name__
    status=getattr(exc,'sqlstate',None) or getattr(exc,'code',None)
    code=str(status) if re.fullmatch(r'[A-Z0-9]{5}|[0-9]{3}',str(status)) else '-'
    for label,pattern in [('auth','password authentication failed'),('dns','could not translate host|failed to resolve host'),('timeout','timed out|timeout expired'),('tls','ssl error|certificate verify failed'),('size','response size|result size'),('refused','connection refused')]:
        if re.search(pattern,str(exc),re.I):
            code=label
            break
    info=f'{stage.get()} / {kind} / {code} / {Path(f.filename).name}:{f.lineno}'
    print('Cloud request failed',info,flush=True)
    # Only the bot token holder may read deployment diagnostics.
    if isinstance(d,dict) and d.get('op')=='probe' and d.get('asset') in ('BTC','ETH'):
        token=os.getenv('FG_BOT_TOKEN','').strip()
        stamp=d.get('stamp')
        if token and type(stamp)==int and abs(time.time()-stamp)<=90:
            url=os.getenv('FG_APP_URL','').strip().rstrip('/')
            signed=f"{url}|{d['asset']}|{stamp}"
            sig=hmac.digest(token.encode(),signed.encode(),'sha256').hex()
            if hmac.compare_digest(str(d.get('signature','')).encode(),sig.encode()):
                return {'diagnostic':info}
    return {}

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
            start=time.monotonic()
            ok=True
            try:CloudJournal().settle(limit=128,deadline=start+110)
            except Exception:ok=False
            if not settle_test(limit=128,deadline=start+235) or not ok:return self.reply(503,{})
            self.reply(200,{'ok':True})
        except Exception:self.reply(503,{})
    def do_POST(self):
        d=None
        stage.set("request")
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=1000000 or self.headers.get_content_type()!='application/json':
                return self.reply(400,{})
            d=json.loads(self.rfile.read(n))
            code,obj=dispatch(d,self.headers) if isinstance(d,dict) else (400,{})
        except Exception as exc:
            code,obj=503,failure(d,exc)
        self.reply(code,obj)

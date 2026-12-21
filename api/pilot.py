"""Vercel Function. No files, bot token or history required."""
from http.server import BaseHTTPRequestHandler
import os,json,hashlib,hmac,re,time,secrets
from urllib.parse import parse_qsl
from urllib.request import Request,urlopen


def redis(*command):
    url=os.getenv('KV_REST_API_URL') or os.getenv('UPSTASH_REDIS_REST_URL')
    token=os.getenv('KV_REST_API_TOKEN') or os.getenv('UPSTASH_REDIS_REST_TOKEN')
    if not url or not url.startswith('https://') or not token:
        raise RuntimeError('storage')
    req=Request(url.rstrip('/')+'/',json.dumps(command).encode(),
                {'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    with urlopen(req,timeout=6) as resp:
        return json.load(resp)['result']


def authenticated_id(raw,key):
    try:
        if not isinstance(raw,str) or not raw or len(raw)>8192:return False
        fields=parse_qsl(raw,strict_parsing=True,keep_blank_values=True,max_num_fields=40)
        data=dict(fields)
        if len(data)!=len(fields):return False
        sig=bytes.fromhex(data.pop('hash'))
        body='\n'.join(k+'='+data[k] for k in sorted(data))
        return (hmac.compare_digest(hmac.digest(bytes.fromhex(key),body.encode(),'sha256'),sig)
            and -30<=time.time()-int(data['auth_date'])<3600
            and str(json.loads(data['user'])['id']))
    except (TypeError,ValueError,KeyError,RecursionError):
        return False


def dispatch(data):
    received_ms=time.time_ns()//1000000
    config=os.getenv('FG_PILOT','').strip()
    if not re.fullmatch('[0-9]+:[a-f0-9]{64}',config):
        return 503,{'error':'FG_PILOT'}
    owner,key=config.split(':')
    prefix='fg51:'+hashlib.sha256(config.encode()).hexdigest()[:18]+':'
    op=data.get('op')
    worker=op in ('check','take','finish','guest','allow','revoke')
    if worker:
        expected=hmac.digest(bytes.fromhex(key),b'fg51-worker','sha256').hex()
        if not secrets.compare_digest(expected.encode(),str(data.get('worker','')).encode()):
            return 401,{}
    else:
        account=authenticated_id(data.get('auth'),key)
        if not account or not re.fullmatch('[1-9][0-9]{0,15}',account):return 401,{}
        if account!=owner and redis('GET',prefix+'guest')!=account:return 401,{}
    if op in ('allow','revoke','guest'):
        if op=='allow':
            guest=str(data.get('account',''))
            if guest==owner or not re.fullmatch('[1-9][0-9]{0,15}',guest):return 400,{}
            redis('SET',prefix+'guest',guest)
        elif op=='revoke':
            redis('DEL',prefix+'guest')
        return 200,{'guest':redis('GET',prefix+'guest')}
    if op=='check':
        redis('GET',prefix+'pending')
        return 200,{'version':'5.1','access':True,'request_clock':True,'pilot':'5.4'}
    if op=='take':
        raw=redis('GETDEL',prefix+'pending')
        job=json.loads(raw) if isinstance(raw,str) else raw
        if job and job.get('account')!=owner and (not job.get('account') or redis('GET',prefix+'guest')!=job['account']):
            job=None
        return 200,{'job':job}
    if op=='run':
        asset=data.get('asset')
        if asset not in ('BTC','ETH'):return 400,{}
        job={'id':secrets.token_hex(16),'asset':asset,'cut':received_ms}
        if not redis('SET',prefix+'pending',json.dumps(dict(job,account=account)),'EX',60,'NX'):
            return 409,{}
        return 200,job
    uid=data.get('id')
    if not isinstance(uid,str) or not re.fullmatch('[0-9a-f]{32}',uid):return 400,{}
    if op=='finish':
        account=str(data.get('account',''))
        if not re.fullmatch('[1-9][0-9]{0,15}',account):return 400,{}
        redis('SET',prefix+account+':'+uid,json.dumps(data['payload'],ensure_ascii=False,allow_nan=False),'EX',300)
        return 200,{'ok':True}
    if op=='result':
        value=redis('GET',prefix+account+':'+uid)
        return 200,{'payload':json.loads(value) if isinstance(value,str) else value}
    return 400,{}


class handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        try:
            n=int(self.headers.get('Content-Length','0'))
            if n<=0 or n>900000 or self.headers.get_content_type()!='application/json':
                code,obj=400,{}
            else:
                d=json.loads(self.rfile.read(n))
                code,obj=dispatch(d) if isinstance(d,dict) else (400,{})
        except Exception:
            code,obj=503,{'error':'storage_or_request'}
        body=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','private, no-store')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

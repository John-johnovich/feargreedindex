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



"""Optional hourly public X summary. No posts, profile data or identifiers stored."""
import re
import time
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT='https://news.finderside.com'
HOUR=3600000


def parse(html, asset, cut, diag=None):
    def reject(reason):
        if diag is not None:diag['reason']=reason
    if asset not in ('BTC','ETH'):return None
    def stamp(key):
        v=datetime.fromisoformat(re.search('"'+key+'":"([^"]+)"',html)[1])
        if v.tzinfo is None:raise ValueError('No offset')
        return int(v.timestamp()*1000)
    published=stamp('datePublished')
    modified=stamp('dateModified')
    if modified>cut or modified<published:return reject('invalid publication time')
    if published<cut-90*60000:return reject('older than 90m')
    row=next((x for x in re.findall(r'<tr\b[^>]*>(.*?)</tr>',html,re.S)
              if 'href="/coin/'+asset+'/"' in x and 'text-bull' in x),None)
    if not row:return reject('asset row missing')
    authors=int(re.search(r'>(\d+) authors?<',row)[1])
    if authors<1:return None
    vals=[int(v) for v in re.findall(r'style="width:(\d+)%"',row)]
    if len(vals)!=3 or sum(vals)!=100:return None
    bull,neutral,bear=vals
    if ('▲ '+str(bull)+'%') not in row or ('▼ '+str(bear)+'%') not in row:return None
    return dict(source='Finderside X',published=published,modified=modified,authors=authors,
        bull=bull,bear=bear,neutral=neutral,net_pp=bull-bear,
        signal=(bull-bear)/100*authors/(authors+20))


def fetch(url):
    with urlopen(url,timeout=4) as response:
        html=response.read(500001)
        if len(html)>500000:raise ValueError('Too large')
        return html.decode('utf8')


def collect(asset,cut,get=fetch,diag=None):
    stage="index"
    try:
        urls=set(re.findall(r'href="(/\d+-[a-z0-9-]+/)"',get(ROOT+'/')))
        if not urls:
            if diag is not None:diag['reason']='index format unavailable'
            return None
        path=max(urls,key=lambda p:int(p.split('-')[0][1:]))
        stage="article"
        data=parse(get(ROOT+path),asset,cut,diag)
        if data:
            data.update(path=path,received=int(time.time()*1000))
        return data
    except HTTPError as exc:
        if diag is not None:diag["reason"]=f"{stage} HTTP {exc.code}"
        return None
    except Exception as exc:
        if diag is not None:diag['reason']='fetch or parse '+type(exc).__name__
        return None


def shadow(study,social):
    # Fixed sensitivity experiment. Upper bound 5 pp, no change to published estimates.
    if not study or not social:return None
    model=study['models'].get('combined')
    if not model:return None
    delta=.05*social['signal']
    return [min(1.,max(0.,p+sign*delta)) if p is not None else None
            for p,sign in zip(model['scores'][:3],(1,-1,1))]


def compare(records):
    from study59 import outcome6
    scores={}
    until={}
    for asset,t,study,pred,actual in sorted(records,key=lambda r:(r[0],r[1])):
        if t<until.get(asset,0):continue
        buckets=scores.setdefault(asset,[[0,0.] for _ in range(3)])
        for bucket,y,p,b in zip(buckets,outcome6(actual),pred,study['models']['combined']['scores']):
            if None in (y,p,b):continue
            bucket[0]+=1
            bucket[1]+=(p-y)**2-(b-y)**2
        until[asset]=t+6*HOUR
    return scores

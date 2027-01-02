"""Private forecast audit. No credentials, raw exceptions or Telegram IDs."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime,timezone
import json

VERSION='5.27.0'
HORIZONS=('15m','1','2','4','6')
LABELS=('15M','1H','2H','4H','6H')


def stamp(ms):
    return datetime.fromtimestamp(ms/1000,timezone.utc).strftime('%Y-%m-%d %H:%M:%S') if ms else 'unknown'


def version(p):
    return p.get('version') or 'legacy (unknown)'


def directions(p):
    pairs=(p.get('flow510') or {}).get('pairs') or []
    def vote(x):
        if x is None or abs(x-.5)<1e-10:return 'tie'
        return 'long' if x>.5 else 'short'
    def flow(k):
        return vote(pairs[k][1]) if len(pairs)>k and pairs[k] else None
    two=p.get('two5101') or {}
    joint=two.get('scores',{}).get('joint',{})
    w=(p.get('windows512') or {}).get('4h')
    four=vote(.5+(w['long_close']-w['short_close'])/(2*w['n'])) if w and w.get('n') else None
    return [flow(0),flow(1),vote(joint['up']) if joint.get('up') is not None else None,four,p.get('lean')]


def outcomes(actual):
    h=actual.get('horizons') or {}
    return [(h.get(k) or {}).get('direction') or (actual.get('direction') if k=='6' else None) for k in HORIZONS]


def leader(p):
    stats=p.get('stats') or {}
    a,b=[(stats.get(k) or {}).get('pct') for k in ('long','short')]
    if a is None or b is None or a==b:return None
    return 'long' if a>b else 'short'


def skip(trace,group,why):
    if trace is not None:trace[group]=why


def invalid(f):
    if not f:return 'missing quote'
    if f.get('minute_proxy'):return 'minute proxy'
    if f.get('delayed') or not 0<=f['cut']-f['stamp']<=15000:return 'quote timing'
    return 'too few matches'


class Audit:
    def __init__(self):
        self.versions=Counter()
        self.latest=0
        self.reasons=Counter()
        self.results=defaultdict(Counter)
    def record(self,p,ready):
        self.versions[version(p)]+=1
        self.latest=max(self.latest,ready or 0)
        for k,v in (p.get('skips') or {}).items():
            self.reasons[k+' · '+v]+=1
    def checked(self,asset,p,actual):
        c=self.results[asset]
        for key,guess,y in zip(LABELS,directions(p),outcomes(actual)):
            if guess not in ('long','short') or y not in ('long','short'):continue
            c[key+' n']+=1
            c[key+' correct']+=int(guess==y)
            c[key+guess+' n']+=1
            c[key+guess+' wrong']+=int(guess!=y)
        side=leader(p)
        if side and actual.get('first') in ('long','short'):
            c[side+' first n']+=1
            c[side+' first wrong']+=int(side!=actual['first'])
    def lines(self):
        out=['Last saved UTC · '+(stamp(self.latest) if self.latest else '—'),
             'Saved by version · '+(' / '.join(f'{k}: {n}' for k,n in self.versions.items()) or 'none')]
        if self.results:out.append('Close accuracy · wrong by lean (LONG / SHORT)')
        for asset,c in sorted(self.results.items()):
            def frac(key,what='wrong'):
                return f"{c[key+' '+what]}/{c[key+' n']}" if c[key+' n'] else '—'
            for h in LABELS:
                out.append(f"{asset} {h} · correct {frac(h,'correct')} · LONG err {frac(h+'long')} · SHORT err {frac(h+'short')}")
            out.append(f"{asset} 6H touch lead · opposite first LONG {frac('long first')} / SHORT {frac('short first')}")
        if self.reasons:
            out.append('Study skips · recorded since 5.10.2')
            out.extend(f'{label}: {n}' for label,n in self.reasons.most_common())
        out.append('15M/1H flow · 2H joint · 4H/6H base. Flat, tied and missing directions excluded.')
        return out


def runs(journal,cmd,before):
    if before and (not before.isascii() or not before.isdigit() or len(before)>18):
        return 'Use '+cmd+' or the cursor shown on the last page.'
    with closing(journal.db()) as db:
        rows=db.execute('SELECT id,asset,start,ready,payload,state,actual FROM runs'+(' WHERE id<?' if before else '')+' ORDER BY id DESC LIMIT 7',
                        (int(before),) if before else ()).fetchall()
    code={'long':'L','short':'S','flat':'flat','tie':'tie'}
    out=[f'Server {VERSION} · UTC · 15M 1H 2H 4H 6H · forecast/actual · legacy flow/joint/base closes']
    for uid,asset,t,ready,raw,state,actual in rows[:6]:
        p=json.loads(raw or '{}')
        y=json.loads(actual or '{}')
        out.append(f'#{uid} {asset} · {version(p)} · {state} · {stamp(t)}')
        out.append('  '.join(code.get(a,'–')+'/'+code.get(b,'–') for a,b in zip(directions(p),outcomes(y))))
        windows=(p.get('validation526') or {}).get('windows',{})
        if windows:
            def card(w):
                e=w['events']
                return f"{e['long']:.2%}/{e['short']:.2%}"
            out.append('Cards L/S · '+' · '.join(h+' '+card(windows[h]) for h in ('15m','1h','2h','4h','6h') if h in windows))
        stats=p.get('stats') or {}
        if stats.get('price') and leader_values(stats):
            out.append(f"Ref {stats['price']:,.2f} · 6h touches L {stats['long']['pct']:.1f}% / S {stats['short']['pct']:.1f}% · first {y.get('first') or '—'}")
        fast=p.get('fast519') or {}
        if fast.get('rev')=='519a':
            l,s=fast['estimate']
            out.append(f"5.19 15m ±1.09% L {l:.2%} / S {s:.2%} · n={fast['n']} · closes up/down {fast['up']}/{fast['down']}")
        trial=p.get('adaptive516') or {}
        if trial.get('rev')=='516a':
            w=trial['scores']['6h']
            out.append(f"5.16 shadow · {trial['regime']} · {trial['volatility']} vol · 6h L {100*w['long'][3]:.1f}% / S {100*w['short'][3]:.1f}%")
        turn=p.get('turn517') or {}
        if turn.get('rev')=='517a':
            pair=turn['scores']['6h']
            out.append(f"5.17 shadow · {turn['state']} · {turn['gap']} · mirror 6h L {100*pair['long'][1]:.1f}% / S {100*pair['short'][1]:.1f}%")
        shadow=p.get('calibration527') or {}
        if isinstance(shadow,dict) and shadow.get('rev')=='527a':
            try:
                values=shadow['scores']
                brief=' · '.join(f"{h} {values[h]['long'][1]:.2%}/{values[h]['short'][1]:.2%}"
                                for h in ('15m','1h','2h','4h','6h') if h in values)
                if brief:out.append('5.27 shadow L/S · '+brief)
            except (KeyError,IndexError,TypeError,ValueError):
                out.append('5.27 unavailable')
        if p.get('behavior525'):
            d=p['behavior525']
            out.append(f"5.25 · {d['lead']} lead · fast {d['fast']} · counter study {int(d['candidate'])}")
        if p.get('trajectory524'):
            study=p['trajectory524']
            pair=study['matches']['6h']
            out.append(f"5.24 · {study['n']}/{study['total']} motifs · 6h before 0.5% L {pair['long'].get('direct',0)} S {pair['short'].get('direct',0)}")
        if p.get('scenario523'):
            try:
                from scenario523 import summary
                out.append(summary(p['scenario523']))
            except Exception:out.append('5.23 study unavailable')
        if p.get('reaction513'):
            labels=[tf+' '+e['source']+' '+e['kind']+' '+e['side']+' '+e['flow']+('' if e['holds'] else ' lost')
                    for tf,g in p['reaction513'].items() for e in g['events']]
            out.append((' | '.join(labels) or 'No completed setup')[:170])
        if p.get('skips'):out.append(' | '.join(k+' '+v for k,v in p['skips'].items())[:260])
    if len(rows)>6:out.append(f'Older: {cmd} {rows[5][0]}')
    if not rows:out.append('No saved forecasts.')
    return '\n'.join(out)

def panel(flow,two,f):
    """Public summaries only. A missing horizon has no implied vote."""
    out={}
    if flow:
        for k,v in zip(('15m','1h'),flow['pairs']):
            if v is not None:out[k]=v[1]
    if two and two['scores']['joint'].get('up') is not None:
        out['2h']=two['scores']['joint']['up']
    if f and f.get('samples'):
        a,b=[f.get(k,{}).get('direction') for k in ('long','short')]
        if None not in (a,b) and a+b:out['6h']=a/(a+b)
    return out

def leader_values(stats):
    return all(isinstance((stats.get(k) or {}).get('pct'),(float,int)) for k in ('long','short'))

def spaced(records):
    # Pick earliest eligible forecast, then skip overlapping windows before seeing outcomes.
    last={}
    groups=defaultdict(Counter)
    for asset,t,p,y in sorted(records,key=lambda row:row[1]):
        key=asset+' '+version(p)
        side=leader(p)
        if not side or t-last.get(key,-10**15)<21600000:continue
        last[key]=t
        c=groups[key]
        c[side]+=1
        for field in ('first','direction'):
            if y.get(field) in ('long','short'):
                c[field]+=1
                c[field+' correct']+=int(y[field]==side)
    out=[]
    for label,c in groups.items():
        out.append(f"{label} · 6h non-overlap · touch lead L {c['long']} / S {c['short']}")
        for k in ('direction','first'):
            if c[k]:out.append(f"{k} · lead {c[k+' correct']}/{c[k]} vs inverse {c[k]-c[k+' correct']}/{c[k]}")
    return out

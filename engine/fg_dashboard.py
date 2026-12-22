"""Local read-only Fear & Greed preview. No forecast or trading actions."""
from __future__ import annotations
import argparse
import webbrowser
import secrets
from http.client import HTTPConnection
from html import escape
from urllib.parse import parse_qs
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from market_data import json_value
from live_analysis import analyze
from market_context import context
from dashboard_chart import candle_chart, level_overlays, market_tiles

BUILD = '4.16'
HTML = Path(__file__).with_name('fg_dashboard.html')
ROOT = HTML.resolve().parent


def collect_snapshot(**kwargs):
    # Local dashboard and offline tests do not load API adapters until requested.
    from market_snapshot import collect_snapshot as collect
    return collect(**kwargs)
LABELS = {'market':'Binance / Bybit','orderbooks':'Стаканы','liquidations':'Ликвидации',
          'positioning':'Позиционирование','macro':'Макроэкономика','news':'Новости','technical':'Технические индикаторы'}


def numeric(x):
    try:
        if x is None or isinstance(x,bool): return None
        v=float(x)
        return v if math.isfinite(v) else None
    except (TypeError,ValueError,OverflowError): return None


def count(v):
    return v if type(v) is int and v >= 0 else None


def project_analogs(report):
    """Only expose checked, uncalibrated observations; never raw rows or error details."""
    if report is None:
        return {"status": "not_requested"}
    f = report.get("features") or {}
    a = (report.get("research") or {}).get("behavioral_analogs") or {}
    result = {"status": a.get("status", "unavailable"), "feature_status": f.get("status"),
              "feature_count": count(f.get("feature_count")), "requested_features": count(f.get("requested_features")),
              "decision_utc": f.get("decision_utc"), "window_start_utc": f.get("window_start_utc"),
              "age_seconds": numeric(f.get("age_seconds")), "scoring_allowed": False}
    if result["status"] != "computed":
        return result
    # Prevent a malformed or redefined report from accidentally becoming a forecast.
    if a.get("semantics") != "historical_target_frequency_not_calibrated_probability" or a.get("scoring_allowed") is not False:
        return dict(result, status="invalid_evidence")
    n, ref = count(a.get("analog_count")), count(a.get("eligible_reference_count"))
    # The two fields may be serialized differently; compare aware UTC instants.
    try:
        from live_analysis import utc
        matching = utc(a.get("decision_utc")) == utc(f.get("decision_utc"))
    except (ValueError, TypeError, AttributeError):
        matching = False
    if not n or not ref or n > ref or not matching or f.get("status") != "computed":
        return dict(result, status="invalid_evidence")
    tgt = a.get("target") or {}
    horizon, amplitude = count(tgt.get("horizon_bars")), numeric(tgt.get("target_price_pct"))
    stop = tgt.get("stop_price_pct")
    if not horizon or tgt.get("interval") != "1h" or amplitude is None or not 0 < amplitude < 100 or (stop is not None and (numeric(stop) is None or not 0 < numeric(stop) < 100)):
        return dict(result, status="invalid_evidence")
    sides = {}
    for side in ("long", "short"):
        observation = (a.get("analogs") or {}).get(side) or {}
        baseline = (a.get("baseline") or {}).get(side) or {}
        hit, bhit = count(observation.get("target_count")), count(baseline.get("target_count"))
        if hit is None or hit > n or bhit is None or bhit > ref:
            return dict(result, status="invalid_evidence")
        freq, base = 100*hit/n, 100*bhit/ref
        raw, raw_base = numeric(observation.get("target_frequency_pct")), numeric(baseline.get("target_frequency_pct"))
        if raw is None or raw_base is None or not math.isclose(raw, freq, abs_tol=1e-8) or not math.isclose(raw_base, base, abs_tol=1e-8):
            return dict(result, status="invalid_evidence")
        sides[side] = {"hits": hit, "frequency_pct": freq, "baseline_pct": base,
                       "lift_pp": freq-base}
        if stop is not None:
            lower = numeric(observation.get("target_before_stop_lower_pct"))
            upper = numeric(observation.get("target_before_stop_upper_pct"))
            if lower is None or upper is None or not 0 <= lower <= upper <= freq + 1e-8:
                return dict(result, status="invalid_evidence")
            sides[side].update(target_before_stop_lower_pct=lower, target_before_stop_upper_pct=upper)
    joint = (a.get("analogs") or {}).get("joint_target_counts") or {}
    joint = {k: count(joint.get(k)) for k in ("both", "neither", "long_only", "short_only")}
    if (any(v is None for v in joint.values()) or sum(joint.values()) != n or
            joint["both"]+joint["long_only"] != sides["long"]["hits"] or
            joint["both"]+joint["short_only"] != sides["short"]["hits"]):
        return dict(result, status="invalid_evidence")
    return dict(result, status="computed", semantics=a["semantics"], analog_count=n,
                eligible_reference_count=ref, used_feature_count=count(a.get("feature_count")), train_rows=count(a.get("train_rows")),
                train_last_maturity_utc=a.get("train_last_maturity_utc"),
                target={"horizon_bars":horizon,"interval":"1h","target_price_pct":amplitude,
                        "stop_price_pct":numeric(stop),"target_roi_pct":numeric(tgt.get("target_roi_pct")),
                        "leverage":numeric(tgt.get("leverage"))}, sides=sides, joint_target_counts=joint)


def checked_paths(report, research):
    if research.get("status") != "computed":
        return None
    try:
        risk = report["research"]["behavioral_analogs"]["path_risk"]
        n = research["analog_count"]
        target = research["target"]
        stop = target["stop_price_pct"]
        basis = "configured_stop" if stop is not None else "symmetric_target_reference"
        if (risk["scoring_allowed"] is not False or risk["status"] not in ("computed", "partial")
            or risk["semantics"] != "historical_path_bounds_until_target_or_horizon"
            or risk["analog_count"] != n or risk["threshold_basis"] != basis
            or numeric(risk["threshold_price_pct"]) != (stop or target["target_price_pct"])):
            return None
        clean = dict(threshold_price_pct=numeric(risk["threshold_price_pct"]), threshold_basis=basis,
                     analog_count=n, scoring_allowed=False, sides={})
        for side in ("long", "short"):
            r = risk["sides"][side]
            hits = research["sides"][side]["hits"]
            valid, missing = count(r["valid_paths"]), count(r["missing_paths"])
            if valid+missing != n or r["target_hits"] != hits:
                return None
            info = dict(valid_paths=valid, missing_paths=missing)
            if valid:
                for key,limit in (("adverse_before_target_or_end",n), ("target_before_adverse",hits)):
                    lo,hi = (count(r[key][k]) for k in ("lower_count","upper_count"))
                    if not 0 <= lo <= hi <= limit:
                        return None
                    info[key] = dict(lower_count=lo,upper_count=hi,lower_pct=100*lo/n,upper_pct=100*hi/n)
            clean["sides"][side] = info
        return clean
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def project_curve(report, paths, research):
    if not paths:
        return None
    try:
        raw=report['research']['behavioral_analogs']['drawdown_curve']
        n=paths['analog_count']
        if raw['scoring_allowed'] is not False or raw['analog_count']!=n or raw['semantics']!='historical_first_touch_bounds_same_cohort':
            return None
        points=[]
        last=0
        previous={}
        for p in raw['thresholds']:
            d=numeric(p['threshold_price_pct'])
            if not last<d<100:
                return None
            last=d
            point={'threshold_pct':d}
            for side in ('long','short'):
                item=p['sides'][side]
                hits=research['sides'][side]['hits']
                if item['target_hits']!=hits:
                    return None
                b=item['target_first']
                if b is None:
                    if paths['sides'][side]['valid_paths']:return None
                    point[side]=None
                    continue
                lo,hi=count(b['lower_count']),count(b['upper_count'])
                if not 0<=lo<=hi<=hits:return None
                if side in previous and (lo<previous[side][0] or hi<previous[side][1]):return None
                previous[side]=(lo,hi)
                if d==paths['threshold_price_pct']:
                    ref=paths['sides'][side]['target_before_adverse']
                    if (lo,hi)!=(ref['lower_count'],ref['upper_count']):return None
                point[side]=dict(first_pct=[100*lo/n,100*hi/n],after_count=[hits-hi,hits-lo],hits=hits)
            points.append(point)
        if not any(x['threshold_pct']==paths['threshold_price_pct'] for x in points):return None
        return points
    except (TypeError,KeyError,ValueError,AttributeError):
        return None


def compact(snapshot, report=None, *, kb_db=None, include_candidates=False, allow_usd_reference=False):
    blocks=snapshot['blocks']; market=blocks.get('market') or {}; tech=blocks.get('technical') or {}
    data=market.get('data') or {}; ticker=data.get('binance.spot_ticker') or {}
    features=market.get('features') or {}; ind=tech.get('indicators') or {}
    history=tech.get('history') or data.get('binance.spot_candles') or []
    points=[]
    for r in (history[-120:] if isinstance(history,(list,tuple)) else []):
        if not isinstance(r,dict): continue
        p=numeric(r.get('close'))
        if p is not None and p>0: points.append({'time':r.get('close_time'),'close':p})
    sections=[{'name':name,'label':label,'status':blocks.get(name,{}).get('status','unavailable'),
               'available':blocks.get(name,{}).get('available_sections',0),
               'requested':blocks.get(name,{}).get('requested_sections',0),
               'failed':list(blocks.get(name,{}).get('errors',{}))} for name,label in LABELS.items()]
    cards={'rsi':numeric(ind.get('rsi_14')),'atr_pct':numeric(ind.get('relative_features',{}).get('atr_pct')),
           'spot_cvd':numeric((features.get('binance.spot_flow') or {}).get('cvd_base')),
           'futures_cvd':numeric((features.get('binance.futures_flow') or {}).get('cvd_base')),
           'oi_change':numeric((features.get('binance.oi') or {}).get('last_change_pct'))}
    research=project_analogs(report if report is None or report.get('asset',snapshot['asset'])==snapshot['asset'] else {'research':{'behavioral_analogs':{'status':'invalid_evidence'}}})
    candle_data=candle_chart(snapshot)
    overlays=level_overlays(snapshot,candle_data,kb_db,include_candidates=include_candidates,allow_usd_reference=allow_usd_reference)
    tiles=market_tiles(snapshot,research)
    diagnostics={}
    for name,raw in (('funding',data.get('binance.funding')),('oi_24h',data.get('binance.oi_history')),
                     ('dxy',((blocks.get('macro') or {}).get('data') or {}).get('dxy')),
                     ('target_roi',research.get('target'))):
        if name not in tiles:
            diagnostics[name]='absent from snapshot or report' if not raw else 'failed time, unit or instrument checks'
    paths=checked_paths(report,research)
    curve=project_curve(report,paths,research)
    try:
        combined=context(snapshot,candle_data,tiles,overlays)
    except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError,OverflowError):
        diagnostics['market_context']='invalid snapshot'
        combined={}
    return dict(market_context=combined,dashboard_version='4.6',drawdown_curve=curve,diagnostics=diagnostics,candle_chart=candle_data,author_levels=overlays,market_tiles=tiles,asset=snapshot['asset'],interval=snapshot['interval'],status=snapshot['status'],
                completed_at=snapshot['completed_at'],elapsed_seconds=snapshot.get('elapsed_seconds'),
                available_sections=snapshot['available_sections'],requested_sections=snapshot['requested_sections'],
                price=numeric(ticker.get('price')),change_pct=numeric(ticker.get('change_24h_pct')),
                ticker_time=ticker.get('window_close_time'),chart=points,metrics=cards,sections=sections,
                headlines=[{'title':r.get('title',''),'source':r.get('source',''),'published':r.get('published_at_utc') or r.get('publication_date')}
                           for r in sorted(blocks.get('news',{}).get('records') or [],key=lambda r:r.get('published_at_utc') or r.get('publication_date') or '',reverse=True)[:8]],
                analysis={'long':None,'short':None,'coverage_pct':None,'status':'not_validated'},
                research=research,path_risk=paths,
                warnings=['Прогнозная модель не прошла итоговую проверку.', 'Полнота разделов не является достаточностью модели.',
                          'Источники не синхронизированы; макроданные могут быть дневными.'])


class Dashboard:
    def __init__(self, collector=collect_snapshot, analyzer=analyze, *, dataset_root=ROOT, datasets=None, timeout=8.0, kb_db=None, include_candidates=False, allow_usd_reference=False):
        self.instance_id=secrets.token_hex(16)
        self.collector=collector; self.analyzer=analyzer; self.dataset_root=Path(dataset_root)
        self.kb_db=kb_db; self.include_candidates=include_candidates; self.allow_usd_reference=allow_usd_reference
        self.datasets=datasets or {}; self.timeout=timeout; self.lock=threading.Lock()
        self.state={'status':'idle','progress':[],'result':None,'error':None}

    def read(self):
        with self.lock: return json.dumps(dict(self.state,api_version='4.6',build=BUILD,instance_id=self.instance_id),default=json_value,allow_nan=False,ensure_ascii=False).encode('utf-8')

    def start(self,asset):
        if asset not in ('BTC','ETH'): raise ValueError('BTC or ETH required')
        with self.lock:
            if self.state['status']=='running': return False
            if getattr(self,'journal',None):
                try:
                    self.run_id=self.journal.begin(asset)
                except Exception as exc:
                    self.run_id=None
                    print('Journal unavailable',type(exc).__name__)
            self.state={'status':'running' ,'stage':'collecting','asset':asset,'progress':[],'result':None,'error':None}
        threading.Thread(target=self.run,args=(asset,),daemon=True).start()
        return True

    def run(self,asset):
        def progress(done,total,name,status):
            with self.lock: self.state['progress'].append(dict(done=done,total=total,name=LABELS.get(name,name),status=status))
        try:
            snapshot=self.collector(asset=asset,interval='1h',limit=100,timeout=self.timeout,progress=progress)
            with self.lock: self.state['stage']='analyzing'
            try:
                report=self.analyzer(snapshot,asset,dataset=self.datasets.get(asset),root=self.dataset_root)
            except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
                # Market evidence remains useful even if historical analysis fails.
                report={'research':{'behavioral_analogs':{'status':'analysis_error'}}}
            result=compact(snapshot,report,kb_db=self.kb_db,include_candidates=self.include_candidates,allow_usd_reference=self.allow_usd_reference)
            validation=getattr(self,'validation_reports',{}).get(asset)
            target=result['research'].get('target') or {}
            if (validation and numeric(validation['target_price_pct'])==target.get('target_price_pct')
                    and validation['horizon_hours']==target.get('horizon_bars')):
                result['validation_curve']=validation
            speed=getattr(self,'speed_reports',{}).get(asset)
            if speed and result['research'].get('status')=='computed':
                try:
                    from target_speed import snapshot as speed_summary
                    result['target_speed']=speed_summary(speed,report)
                except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):
                    result['diagnostics']['target_speed']='unavailable'
            timing=getattr(self,'session_reports',{}).get(asset)
            if (timing and timing.get('target_price_pct')==target.get('target_price_pct')
                    and timing.get('horizon_hours')==target.get('horizon_bars')):
                try:
                    from session_research import display
                    result['session_study']=display(timing,result['research'].get('decision_utc'))
                except (TypeError,ValueError,AttributeError,KeyError,OSError,ImportError):
                    result['diagnostics']['session_study']='unavailable'
            try:
                from quality_413 import live
                result['data_quality']=live(snapshot,result)
            except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):
                result['data_quality']=dict(issues=['quality_unavailable'],source_pct=None)
            try:
                from research_synthesis import snapshot as combine
                result['synthesis']=combine(result,getattr(self,'synthesis_reports',{}).get(asset))
            except (KeyError,ValueError,TypeError,ArithmeticError,AttributeError):
                result['diagnostics']['synthesis']='unavailable'
            result['regimes']=[]
            try:
                from regime_416 import classify
                result['regimes']=classify(report.get('features',{}).get('features'),
                                           getattr(self,'regime_limits',{}).get(asset))
            except (KeyError,TypeError,ValueError,IndexError,AttributeError):
                result['diagnostics']['regimes']='unavailable'
            if getattr(self,'phone_folder',None):
                try:
                    from phone_preview import export
                    file=export(self.phone_folder,HTML.read_text(encoding='utf8'),result)
                    print(f'{asset} · offline · {file.name}',flush=True)
                except Exception as exc:
                    print(f'{asset} · offline export failed · {exc}',flush=True)
            # Validate the exact API representation before publishing it.
            json.dumps(result,default=json_value,allow_nan=False)
            ctx=result.get('market_context',{})
            print(f"{asset} · {len(result['candle_chart']['timeframes'].get('1h',[]))} candles · {len(ctx.get('zones',[]))} zones · {len(result['author_levels']['levels'])} archive · flow {ctx.get('alignment','unavailable')}",flush=True)
            if getattr(self,'journal',None):
                try:
                    if self.run_id is None:
                        raise RuntimeError('Not recorded')
                    self.journal.finish(self.run_id,result)
                except Exception as exc:
                    print('Journal write failed',type(exc).__name__,flush=True)
                    result['journal_failed']=True
            with self.lock: self.state.update(status='done' ,stage='finished',result=result)
        except Exception as exc:
            if getattr(self,'journal',None):
                try:
                    self.journal.finish(self.run_id)
                except Exception as err:
                    print('Journal unavailable',type(err).__name__)
            with self.lock: self.state.update(status='error' ,stage='finished',error=type(exc).__name__)


def handler(app):
    # Bind this page to this running process. A replacement HTML on disk
    # must never change the contract of a server that is already running.
    template=HTML.read_bytes()
    if b'__FG_INSTANCE__' not in template or b'RESEARCH 4.16' not in template:
        raise RuntimeError("Unpack fg_dashboard.html from the same 4.16 update")
    page=template.replace(b'__FG_INSTANCE__',app.instance_id.encode('ascii'))
    identity=json.dumps(dict(build=BUILD,instance_id=app.instance_id)).encode()
    class Handler(BaseHTTPRequestHandler):
        def reply(self,status,body,kind='application/json; charset=utf-8'):
            self.send_response(status); self.send_header('Content-Type',kind)
            self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff'); self.end_headers(); self.wfile.write(body)
        def log_request(self,code='-',size='-'):
            if self.path=='/api/state' and code==200:return
            super().log_request(code,size)

        def do_GET(self):
            if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}': return self.reply(403,b'{}')
            if self.path=='/favicon.ico': return self.reply(204,b'','image/x-icon')
            if self.path=='/': self.reply(200,page,'text/html; charset=utf-8')
            elif self.path=='/api/instance': self.reply(200,identity)
            elif self.path=='/run-status':
                state=json.loads(app.read())
                running=state['status']=='running'
                heading=escape(str(state.get('asset',''))+' · '+str(state.get('stage',''))+' · '+state['status'])
                body='<meta charset="utf-8">'+('<meta http-equiv="refresh" content="2">' if running else '')
                body+='<h2>Fear &amp; Greed</h2><p>'+heading+'</p>'
                r=state.get('result') or {}
                if r:
                    body+='<pre>'+escape(json.dumps({k:r.get(k) for k in ('asset','completed_at','price','research','path_risk')},indent=2))+'</pre>'
                if state.get('error'):
                    body+='<p>'+escape(state['error'])+'</p>'
                body+='<a href="/">Dashboard</a>'
                self.reply(200,body.encode(),'text/html; charset=utf-8')
            elif self.path=='/api/state':  self.reply(200,app.read())
            else: self.reply(404,b'{}')
        def do_POST(self):
            if self.path not in ('/api/run','/run-form'): return self.reply(404,b'{}')
            # Loopback only; reject cross-origin browser requests and oversized bodies.
            host=self.headers.get('Host',''); origin=self.headers.get('Origin')
            if host != f'127.0.0.1:{self.server.server_port}' or (origin and origin!='http://'+host):
                return self.reply(403,b'{}')
            instance=self.headers.get('X-FG-Instance')
            if instance is not None and instance!=app.instance_id:
                return self.reply(412,b'{}')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1024: raise ValueError()
                if self.path=='/run-form':
                    if origin!='http://'+host or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                        return self.reply(403,b'{}')
                    form=parse_qs(self.rfile.read(size).decode(),strict_parsing=True)
                    if form not in ({"asset":["BTC"]},{"asset":["ETH"]}): raise ValueError()
                    started=app.start(form["asset"][0])
                    self.send_response(303)
                    self.send_header("Location","/run-status")
                    self.send_header("Cache-Control","no-store")
                    self.end_headers()
                    return
                if self.headers.get_content_type()!='application/json': raise ValueError()
                asset=json.loads(self.rfile.read(size))['asset']; started=app.start(asset)
            except (ValueError,TypeError,KeyError,UnicodeError): return self.reply(400,b'{}')
            self.reply(202 if started else 409,identity)
    return Handler


def check_server(server,app):
    """Test the actual loopback socket and matching page before opening it."""
    for path in ('/api/instance','/api/state','/'):
        c=HTTPConnection('127.0.0.1',server.server_port,timeout=5)
        try:
            c.request('GET',path)
            r=c.getresponse()
            data=r.read()
            if r.status!=200:
                raise RuntimeError('Local HTTP check failed')
            if path=='/':
                if app.instance_id.encode() not in data or b'__FG_INSTANCE__' in data:
                    raise RuntimeError('Local dashboard page mismatch')
            else:
                info=json.loads(data)
                if info.get('instance_id')!=app.instance_id or info.get('build')!=BUILD:
                    raise RuntimeError('Local dashboard instance mismatch')
        finally:
            c.close()
    return f'http://127.0.0.1:{server.server_port}/'


def serve_dashboard(app, *, port=0, auto_open=True, opener=None):
    with ThreadingHTTPServer(('127.0.0.1',port),handler(app)) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            url=check_server(server,app)
            print(f'Fear & Greed {BUILD}  {url}  (Ctrl+C)',flush=True)
            if auto_open:
                try:
                    opened=(opener or webbrowser.open_new_tab)(url)
                except (webbrowser.Error,OSError):
                    opened=False
                if not opened:
                    print('Open the URL printed above.',flush=True)
            while thread.is_alive():
                thread.join(.35)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            thread.join(2)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port',type=int,default=0)
    p.add_argument('--no-browser',action='store_true')
    p.add_argument('--dataset-dir',type=Path,default=ROOT)
    p.add_argument('--btc-dataset',type=Path)
    p.add_argument('--eth-dataset',type=Path)
    p.add_argument('--timeout',type=float,default=8.0)
    p.add_argument('--kb-db',type=Path,default=ROOT/'knowledge_base.sqlite3')
    p.add_argument('--include-candidate-levels',action='store_true',help='Display complete unreviewed overlays as references only')
    p.add_argument('--allow-usd-reference',action='store_true',help='Show USD references without converting to USDT')
    args=p.parse_args()
    if not 0 <= args.port <= 65535: p.error('port must be 0..65535')
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60: p.error('timeout must be in (0,60]')
    if not HTML.is_file(): p.error('fg_dashboard.html must be next to this script')
    app=Dashboard(dataset_root=args.dataset_dir,datasets={'BTC':args.btc_dataset,'ETH':args.eth_dataset},
                  timeout=args.timeout,kb_db=args.kb_db,include_candidates=args.include_candidate_levels,
                  allow_usd_reference=args.allow_usd_reference)
    serve_dashboard(app,port=args.port,auto_open=not args.no_browser)

if __name__=='__main__': main()

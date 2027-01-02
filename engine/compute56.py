import time,json,re
from audit5102 import VERSION,runs
import perspective55 as live
def legacy(app,asset):
    if asset not in ('BTC','ETH') or not app.start(asset):
        return {'status':'error'}
    while True:
        info=json.loads(app.read())
        if info['status']!='running':break
        time.sleep(.5)
    if info['status']!='done':return {'status':'error'}
    result=info['result']
    for key in ('diagnostics','chart','validation_curve','warnings'):
        result.pop(key,None)
    return {'status':'done','result':result}


def calculate(app,asset,cut):
    if type(cut)!=int or asset not in ('BTC','ETH'):return {'status':'error'}
    with live.ThreadPoolExecutor(max_workers=7) as pool:
        market=pool.submit(live.load,asset,cut,root=app.dataset_root,retain=True)
        peer=pool.submit(live.load,'ETH' if asset=='BTC' else 'BTC',cut,root=app.dataset_root,retain=True)
        dollar=pool.submit(live.dxy,cut)
        social=None
        social_diag={}
        social_skip="source disabled"
        if getattr(getattr(app,'forward',None),'social_enabled',False) is True:
            try:
                from social591 import collect,shadow
                social=pool.submit(collect,asset,cut,diag=social_diag)
                social_skip='no valid recent snapshot'
            except ImportError:
                social_skip='social module unavailable'
        sources={}
        if getattr(app,'live_positioning',False) is True:
            try:
                from regime515 import series,PATHS
                for k in PATHS:sources[k]=pool.submit(series,asset,cut,k)
            except ImportError:pass
        original=legacy(app,asset)
        price,fx=live.safe(market),live.safe(dollar)
        other=live.safe(peer)
    if original['status']!='done':
        if not price:return original
        original={'status':'done','result':dict(asset=asset,dashboard_version='4.6',completed_at=live.iso(cut),
            market_context={},available_sections=0,requested_sections=1,headlines=[],partial_snapshot=True)}
    r=original['result']
    try:live.combine(r,price,fx,cut,app.kb_db)
    except Exception as exc:
        print('5.7 projection:',type(exc).__name__,flush=True)
        return {'status':'error'}
    live.assess(r,price,other)
    if price and len(price)>2:
        try:
            from levels55 import enrich, zone_activity
            zone_activity(r["market_context"]["zones"],price[2][0],cut)
            enrich(r["author_levels"]["levels"],price[2][0],cut,app.kb_db,owner=bool(getattr(app,"forward",None)) and not getattr(app,"guest_mode",False))
        except Exception as exc:
            print("5.7 level history unavailable",type(exc).__name__,flush=True)
    sections=r.pop('sections',[])
    try:
        from outlook57 import evaluate
        r['outlook57']=evaluate(r)
    except Exception as exc:
        print('Entry assessment unavailable',type(exc).__name__,flush=True)
    r['context58']=None
    if price and len(price)>2:
        try:
            from context58 import inspect
            r['context58']=inspect(r,price[2])
        except Exception as exc:
            print('Momentum comparison unavailable',type(exc).__name__,flush=True)
    trace={}
    two=None
    if price and len(price)>2:
        try:
            from intraday5101 import predict as research, display
            two=research(price[2],r.get('perspective'),trace)
            if two:
                r['intraday']=display(two)
        except Exception as exc:
            two=None
            trace['2h']='calculation error'
            print('Intraday study unavailable',type(exc).__name__,flush=True)
    flow=None
    try:
        if price and len(price)>2:
            from flow510 import predict as flow_predict
            flow_data=price[2]
            try:
                from flow510 import extend_history
                flow_data=extend_history(asset,flow_data,r.get('perspective'))
            except Exception as exc:trace['flow_backfill']=type(exc).__name__
            flow=flow_predict(flow_data,r.get('perspective'),trace)
    except Exception:
        trace['flow']='calculation error'
    from audit5102 import panel
    r['horizons511']=panel(flow,two,r.get('perspective'))
    if price and len(price)>2:
        def extra512(key,fn):
            try:
                import research512
                value=fn(research512)
                if value:r[key]=value
                else:trace[key]='insufficient aligned data'
            except Exception as exc:
                trace[key]=type(exc).__name__
        f=r.get('perspective') or {}
        extra512('windows512',lambda m:m.curves(price[2][0],f))
        try:
            from outlook518 import build
            outlook=build(price[2][0],f,r.get('windows512'))
            if outlook:r['outlook518']=outlook
            else:trace['outlook']='stale snapshot or missing history'
        except Exception as exc:
            trace['outlook']=type(exc).__name__
        try:
            from fast519 import predict as fast
            selected526=[]
            fast_result=fast(price[2][0],f,r.get('windows512'),r.get('outlook518'),selected=selected526)
            if fast_result:r['fast519']=fast_result
            else:trace['fast']='stale reference or insufficient 15m history'
        except Exception as exc:
            trace['fast']=type(exc).__name__
        try:
            from adaptive516 import predict as adaptive
            trial=adaptive(price[2],f,r.get('windows512'))
            if trial:r['adaptive516']=trial
            else:trace['adaptive']='stale reference or insufficient aligned data'
        except Exception as exc:
            trace['adaptive']=type(exc).__name__
        try:
            from turn517 import predict as turn_model
            turn=turn_model(price[2],f,r.get('adaptive516'))
            if turn:r['turn517']=turn
            else:trace['turn']='insufficient aligned history or stale quote'
        except Exception as exc:
            trace['turn']=type(exc).__name__
        if not (f.get('delayed') or f.get('minute_proxy')) and f.get('cut')==cut:
            extra512('pressure512',lambda m:m.pressure(*price[2][:2]))
        else:trace['pressure512']='stale reference'
        extra512('geometry512',lambda m:{k:m.geometry(v) for k,v in r['candle_chart']['timeframes'].items()})
        try:
            from regime515 import observe
            observed=observe(r,price[2],{k:live.safe(job) for k,job in sources.items()})
            if observed:
                r['behavior515']=observed
                missing=[k for k in sources if k not in observed['positioning']]
                if missing:trace['positioning']='missing or stale '+','.join(missing)
            else:trace['behavior']='stale reference'
        except Exception as exc:
            trace['behavior']=type(exc).__name__
        try:
            from reaction513 import scan
            result513=scan(r,price[2])
            if result513:r['reaction513']=result513
            else:trace['reaction']='stale quote or incomplete bars'
        except Exception as exc:
            trace['reaction']=type(exc).__name__


        try:
            from scenario523 import build as scenarios
            scenario=scenarios(r,price[2])
            if scenario:r['scenario523']=scenario
            else:trace['scenario']='stale quote'
        except Exception as exc:trace['scenario']=type(exc).__name__

        try:
            from trajectory524 import build as trajectories
            study=trajectories(price[2][0],f)
            if study:r['trajectory524']=study
            else:trace['trajectory']='stale or insufficient comparable windows'
        except Exception as exc:trace['trajectory']=type(exc).__name__

    if getattr(app,'forward',None):
        if not price or len(price)<3:trace['studies']='missing minute data'
        if price and len(price)>2 and r.get('windows512'):
            try:
                from validation526 import background,fast_order
                if r.get('fast519'):
                    r['_order526']=fast_order(price[2][0],selected526)
                r['_background526']=background(price[2][0])
            except Exception as exc:
                trace['background526']=type(exc).__name__
        r['_audit']=trace
        r['_two5101']=two
        r['_sources57']=sections
        r['_social591']=live.safe(social) if social else None
        if isinstance(r['_social591'],dict) and r.get('behavior515'):
            r['behavior515']['social']={k:r['_social591'][k] for k in ('net_pp','authors','published') if k in r['_social591']}
        if not r['_social591']:trace['social']=social_diag.get('reason',social_skip)
        r['_study59']=None
        if price and len(price)>2:
            try:
                from study59 import predict
                r['_study59']=predict(price[2],r.get('perspective'),trace)
            except Exception as exc:
                trace['study']='calculation error'
                print('5.9 study skipped',type(exc).__name__,flush=True)
        r['_flow510']=flow
        r['_social_prediction']=None
        if r['_social591']:
            try:
                r['_social_prediction']=shadow(r['_study59'],r['_social591'])
                if r['_social_prediction'] is None:trace['social']='combined forecast unavailable'
            except Exception:
                trace['social']='invalid projection'
                r['_social591']=None
        try:
            saved=app.forward.record(r)
            r['receipt']=('saved' if type(saved)==int else 'access_changed' if saved=='access_changed' else 'unconfirmed')
        except Exception as exc:
            stage=getattr(app.forward,'write_stage','encode')
            if stage not in ('consent','connect','insert','commit','schema','reconcile'):stage='encode'
            code=getattr(exc,'sqlstate',None) or ''
            if not re.fullmatch('[A-Z0-9]{5}',code):code=type(exc).__name__
            if isinstance(exc,ModuleNotFoundError) and re.fullmatch('[a-zA-Z0-9_.]{1,48}',exc.name or ''):
                code+=' ('+exc.name+')'
            print('Forecast write failed',stage,code,flush=True)
            r['receipt']='write_failed'
            r['receipt_detail']=stage+' / '+code
        finally:
            r.pop('_order526',None)
            r.pop('_background526',None)
            r.pop('_audit',None)
            r.pop('_two5101',None)
            r.pop('_flow510',None)
            r.pop('_study59',None)
            r.pop('_sources57',None)
            r.pop('_social591',None)
            r.pop('_social_prediction',None)
    if r.get('perspective'):
        stats=r['perspective']
        print(asset,'· 5.26.1 ·',stats['price'],'·',stats['samples'],'matches ·',live.iso(cut),flush=True)
        stats.pop('starts',None)
    return original


def journal_summary(report):
    states=report['states']
    lines=['Server core '+VERSION,*report.get('audit',[]),'Verification since 5.3 · 6H · ±1.09%',
           f"Pending {states.get('pending',0)} · Checked {states.get('done',0)}",
           f"Awaiting retry {report['retries']} · Duplicates {report['duplicate_minutes']}"]
    for label in ('running','unscored','interrupted','failed'):
        if states.get(label):lines.append(f"{label.title()} {states[label]}")
    for asset,groups in sorted(report['groups'].items()):
        g=groups['all']
        lines.append(f"\n{asset} · {g['n']} distinct requests")
        for name,a,b in [('Direction at 6H','correct','direction_trials'),
                         ('Close lean vs first hit','first_correct','first_trials')]:
            n=g[b]
            lines.append(f"{name} · {g[a]}/{n} ({100*g[a]/n:.1f}%)" if n else name+' · No eligible cases')
        lines.append(f"Both hit {g['both']} · Neither hit {g['neither']} · Order unclear {g['ambiguous']}")
        for name,bucket in report.get('checks54',{}).get(asset,{}).items():
            close=f"{bucket['close']}/{bucket['close_n']}" if bucket['close_n'] else 'n/a'
            first=f"{bucket['first']}/{bucket['first_n']}" if bucket['first_n'] else 'n/a'
            prefix='All versions' if report.get('entries57') else '5.6'
            lines.append(f"{prefix} {name} · close {close} · first hit {first}")
        for state, b in sorted(report.get('momentum58',{}).get(asset,{}).items()):
            lines.append(f"5.8 {state} · n={b['n']} · touch {b['hit']} · first {b['first']} · unclear {b['unknown']} · close {b['close']}")
        for key, bucket in sorted(report.get('entries57',{}).get(asset,{}).items()):
            lines.append(f"5.7+ {key} · target before 0.50% pullback {bucket['target']}/{bucket['n']} · unclear {bucket['unknown']}")
        for side in ('long','short'):
            b=report.get('forward_brier',{}).get(asset+'_'+side)
            if b:lines.append(f"{side.upper()} Brier · model {b['model']:.3f} / base {b['baseline']:.3f} · n={b['n']}")
    for asset,source in sorted(report.get('sources57',{}).items()):
        lines.append(asset+' · '+source)
    for asset,buckets in report.get('social591',{}).items():
        change=' / '.join(f'{total/n:+.4f} ({n})' if n else '–' for n,total in buckets)
        lines.append(asset+' X vs combined · Δ Brier LONG / SHORT / up close · '+change)
    try:
        from flow510 import lines as flow_lines
        lines.extend(flow_lines(report))
    except Exception:
        lines.append('5.10 report unavailable')
    try:
        from intraday5101 import lines as intraday_lines
        lines.extend(intraday_lines(report))
    except Exception:
        lines.append('2h report unavailable')
    for key,(n,base,candidate) in report.get('reaction511',{}).items():
        lines.append(f'{key} · 2h Brier joint / range {base:.4f} / {candidate:.4f} · n={n}')
    if report.get('study59'):
        from study59 import lines as study_lines
        lines.extend(study_lines(report['study59']))
    lines.append('\nBinance perpetual · Request-time reference. Windows may overlap. '
                 'Ties and flat closes are excluded from direction. First target requires a leading side and a clear first hit. These figures do not measure profit.')
    return '\n'.join(lines)


def handle_message(api,app,owner,url,m,bridge=None):
    c=m.get('chat',{})
    uid=c.get('id')
    if c.get('type')!='private' or not uid or uid!=m.get('from',{}).get('id'):
        return
    if not -30<=time.time()-m.get('date',0)<180:return
    if m.get('forward_origin') or m.get('forward_date'):
        if uid!=owner:return
        from telegram524 import capture
        try:status=capture(m,forward=True)
        except Exception:status='News write failed. Please retry.'
        return api('sendMessage',chat_id=uid,text=status,disable_web_page_preview=True)
    command=(m.get('text') or '').strip().split(maxsplit=1)
    if not command:return
    cmd=command[0]
    def reply(text):
        api('sendMessage',chat_id=uid,text=text)
    if cmd in ('/terms','/paysupport','/help'):
        import os
        return reply(os.getenv('FG_TERMS' if cmd=='/terms' else 'FG_SUPPORT') or 'Contact the channel owner.')
    if cmd in ('/plan','/fill','/exit','/miss','/plans','/mystats'):
        if uid!=owner:return reply('Owner only.')
        from plans525 import command as personal
        from store56 import connect
        try:
            with connect() as db:
                result=personal(db,cmd,command[1] if len(command)>1 else '',int(time.time()*1000),m['message_id'])
        except Exception:result='Plan ledger unavailable. Check /plans.'
        for start in range(0,len(result),3600):reply(result[start:start+3600])
        return
    if cmd=='/id':
        return reply(f'Your Telegram ID: {uid}')
    if cmd in ('/events','/event','/impact','/before'):
        guest_read=uid!=owner
        if guest_read:
            try:
                if cmd=='/event' or not bridge or not bridge.can_read(uid):return reply('Owner only.')
            except Exception:return reply('Unable to verify access.')
        scope={'public_only':True} if guest_read else {}
        import os
        if os.getenv('FG_NEWS_520')=='0':return reply('News ledger disabled.')
        try:
            arg=command[1] if len(command)>1 else ''
            if cmd=='/before':
                from before522 import command as before
                message=before(arg.strip().upper(),**scope)
            elif cmd=='/impact':
                from impact521 import command as impact
                message=impact(arg.upper(),**scope)
            else:
                from events520 import command as news_command
                message=news_command(cmd,arg,**scope)
        except Exception as exc:
            print('news command',type(exc).__name__)
            message='News ledger unavailable. Forecasts are independent.'
        return reply(message)
    if cmd not in ('/research_on','/research_off','/start','/journal','/allow','/guest','/revoke','/runs','/guestjournal','/guestruns','/journal_on','/journal_off','/journal_status'):return
    guest_info=('Optional test log for the owner: asset, time, market inputs, forecasts and outcomes. '
                'No account ID in the forecast table. /journal_on to opt in, /journal_off to stop future logging. '
                'Earlier records remain. /journal_status to check.')
    try:
        if uid!=owner:
            if cmd=='/start' and bridge and hasattr(bridge,'subscriber') and bridge.call('guest').get('guest')!=str(uid) and bridge.subscriber(uid):
                return api('sendMessage',chat_id=uid,text='Fear & Greed · Subscriber access',
                    reply_markup={'inline_keyboard':[[{'text':'Open indicator','web_app':{'url':url+'/?v=56&ui=5250'}}]]})
            if not bridge or bridge.call('guest').get('guest')!=str(uid):
                if cmd=='/start':
                    from stars525 import offers
                    if offers().get('pass'):
                        return api('sendMessage',chat_id=uid,text='Fear & Greed · Open the logo for access options. /terms · /paysupport',
                            reply_markup={'inline_keyboard':[[{'text':'Open account','web_app':{'url':url+'/?v=56&ui=5250'}}]]})
                return reply(f'Fear & Greed is in private testing. Your Telegram ID: {uid}')
            if cmd in ('/journal_on','/journal_off','/journal_status'):
                return reply(bridge.consent(str(uid),cmd)+'\n'+guest_info)
            if cmd!='/start':return reply('Owner only.')
        elif cmd in ('/journal_on','/journal_off','/journal_status'):
            return reply('Only the test account can change its consent.')
        elif cmd in ('/research_on','/research_off'):
            return reply(bridge.research(cmd=='/research_on'))
        elif cmd in ('/allow','/guest','/revoke'):
            params={}
            if cmd=='/allow':
                if len(command)!=2 or not re.fullmatch('[1-9][0-9]{0,15}',command[1]) or command[1]==str(owner):
                    return reply('Use /allow followed by the other account’s numeric Telegram ID.')
                params['account']=command[1]
            guest=bridge.call(cmd[1:],**params).get('guest')
            return reply(f'Active guest: {guest}. Send /start from that account.' if guest else 'No guest has access.')
    except Exception:
        return reply('Unable to verify access. Please retry.')
    if cmd in ('/journal','/runs','/guestjournal','/guestruns'):
        try:
            guest=cmd in ('/guestjournal','/guestruns')
            log=bridge.guest_log() if guest else getattr(app,'forward',None) or app.journal
            if log is None:return reply('Guest log · no table yet. Guest opt-in required.')
            message=('Guest history · all consented sessions' if guest else 'Owner history')+'\n'
            message+=runs(log,cmd,command[1] if len(command)>1 else '') if cmd.endswith('runs') else journal_summary(log.report())
        except Exception:
            message='Server core '+VERSION+' · Journal temporarily unavailable. Please try again.'
        while len(message)>3800:
            split=message.rfind('\n',0,3800)
            if split<=0:split=3800
            api('sendMessage',chat_id=owner,text=message[:split])
            message=message[split:].lstrip()
        api('sendMessage',chat_id=owner,text=message)
    else:
        api('sendMessage',chat_id=uid,text=('Fear & Greed · Personal Market Intelligence' if uid==owner else guest_info),
            reply_markup={'inline_keyboard':[[{'text':'Open indicator','web_app':{'url':url+'/?v=56&ui=5250'}}]]})



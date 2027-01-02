"""Owner-only explicit intentions and trades, separate from generated forecasts."""
from decimal import Decimal,InvalidOperation
import json,re
from market_context import targets

HELP="""/plan BTC long 48175 48806.32 reclaim owner:72 2h
Optional run (owner:ID or guest:ID) then forecast horizon (15m/1h/2h/4h/6h). Tags: reclaim, retest, breakout, wick, impulse, other.
/fill ID demo|live PRICE
/miss ID
/exit ID PRICE
/plans · /mystats"""
COMMANDS={'/plan','/fill','/exit','/miss','/plans','/mystats'}

def price(s):
    if not re.fullmatch(r'[0-9]{1,9}([.][0-9]{1,8})?',s) or Decimal(s)<=0:raise ValueError
    return Decimal(s)

def command(c,cmd,args,now,msg):
    c.execute("""CREATE TABLE IF NOT EXISTS fg525_plans(
        id bigserial primary key, message bigint unique not null, created bigint not null,
        plan jsonb not null,state text not null default 'planned',account text,fill numeric,
        changed bigint,exit_price numeric,filled_at bigint)""")
    try:
        if cmd=='/plan':
            asset,side,entry,edge,tag,*link=args.split()
            asset=asset.upper();side=side.lower()
            if asset not in ('BTC','ETH') or side not in ('long','short') or tag not in ('reclaim','retest','breakout','wick','impulse','other') or len(link)>2:return HELP
            x,y=price(entry),price(edge)
            sign=1 if side=='long' else -1
            if (y-x)*sign<=0:return HELP
            target=targets(entry,10.9,10)[side]
            bound=y/(1+sign*Decimal('.0109'))
            plan=dict(asset=asset,side=side,entry=entry,edge=edge,tag=tag,target=target,limit=str(bound),fits=(bound-x)*sign>=0)
            if link:
                if not re.fullmatch('(owner|guest):[1-9][0-9]{0,16}',link[0]):return HELP
                scope,key=link[0].split(':')
                table='fg56_runs' if scope=='owner' else 'fg5102_test_runs'
                row=c.execute(f"SELECT start,payload FROM {table} WHERE id=%s AND asset=%s",(int(key),asset)).fetchone()
                if not row or not 0<=now-int(row[0])<=21600000:return 'No matching run in the past six hours.'
                p=json.loads(row[1]) if isinstance(row[1],str) else row[1]
                start=int(row[0])
                plan.update(run=link[0],run_ms=start,lag_ms=now-start,ref=(p.get('stats') or {}).get('price'))
                if len(link)==2:
                    from validation526 import TIMES,build
                    h=link[1].lower()
                    if h not in TIMES:return HELP
                    if now-start>=TIMES[h]*60000:return 'Forecast horizon expired.'
                    windows=(p.get('validation526') or {}).get('windows') or build(p)
                    if h not in windows:return 'No valid forecast for this horizon.'
                    plan.update(horizon=h,card=windows[h],regime=(p.get('adaptive516') or {}).get('regime'))
            row=c.execute("INSERT INTO fg525_plans(message,created,plan) VALUES(%s,%s,%s::jsonb) ON CONFLICT(message) DO NOTHING RETURNING id",(msg,now,json.dumps(plan))).fetchone()
            if not row:return 'Already recorded.'
            return f"#{row[0]} · {side} · target {target} · entry boundary {bound:.4f} · "+('fits' if plan['fits'] else 'blocked')
        if cmd=='/mystats':
            rows=c.execute("""SELECT plan->>'asset',plan->>'tag',coalesce(account,'-'),state,
                coalesce(plan->>'horizon','unspecified'),
                count(*),avg(CASE WHEN state='closed' THEN (exit_price/fill-1)*CASE WHEN plan->>'side'='long' THEN 100 ELSE -100 END END)
                FROM fg525_plans GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5""").fetchall()
            lines=['Own plans · mean gross price move on closed trades only']
            for asset,tag,acc,state,relation,n,avg in rows:
                lines.append(f"{asset} {tag} {acc} {state} {relation} · {n}"+(f" · {float(avg):+.3f}%" if avg is not None else ""))
            return '\n'.join(lines)
        if cmd=='/plans':
            lines=[]
            for i,p,state,account,fill,exit_price,filled_at in c.execute('SELECT id,plan,state,account,fill,exit_price,filled_at FROM fg525_plans ORDER BY id DESC LIMIT 12').fetchall():
                link=p.get('run','unlinked')
                if p.get('card'):
                    e=p['card']['events']
                    link+=f" {p['horizon']} L {e['long']:.2%} S {e['short']:.2%}"
                    if p['card']['overlap']:link+=' · bands overlap'
                elif p.get('run'):link+=' · horizon unspecified'
                summary=f"#{i} {p['asset']} {p['side']} {p['tag']} @{p['entry']} · {link} · {state}"
                if fill:
                    summary+=f' {account} @{fill} → {targets(fill,10.9,10)[p["side"]]}'
                    if p.get('run_ms') and filled_at:
                        from validation526 import TIMES
                        lag=filled_at-p['run_ms']
                        summary+=f' · reported +{lag//60000}m'
                        if p.get('ref'):
                            summary+=f" · vs ref {100*(float(fill)/float(p['ref'])-1):+.3f}%"
                        if p.get('horizon') and lag>=TIMES[p['horizon']]*60000:
                            summary+=' · reported after horizon'
                    if exit_price:
                        change=(Decimal(str(exit_price))/Decimal(str(fill))-1)*(100 if p['side']=='long' else -100)
                        summary+=f' · exit {exit_price} · gross move {change:+.3f}%'
                lines.append(summary)
            return '\n'.join(lines) or HELP
        key,*values=args.split()
        if not re.fullmatch('[1-9][0-9]{0,16}',key):return HELP
        if cmd=='/fill' and len(values)==2 and values[0] in ('demo','live'):
            price(values[1])
            q="UPDATE fg525_plans SET state='open',account=%s,fill=%s,filled_at=%s,changed=%s WHERE id=%s AND state='planned' AND created<=%s"
            vals=(*values,now,now,int(key),now)
        elif cmd=='/miss' and not values:
            q="UPDATE fg525_plans SET state='missed',changed=%s WHERE id=%s AND state='planned' AND created<=%s"
            vals=(now,int(key),now)
        elif cmd=='/exit' and len(values)==1:
            price(values[0])
            q="UPDATE fg525_plans SET state='closed',exit_price=%s,changed=%s WHERE id=%s AND state='open' AND filled_at<=%s"
            vals=(values[0],now,int(key),now)
        else:return HELP
        return 'Recorded · /plans' if c.execute(q+' RETURNING id',vals).fetchone() else 'Invalid transition or unknown plan.'
    except (ValueError,InvalidOperation):return HELP

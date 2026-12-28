"""One-off Telegram Stars passes and tips. Disabled until operator configuration."""
import os,secrets,time,re

def offers():
    out={}
    if not os.getenv('FG_SUPPORT') or not os.getenv('FG_TERMS'):return out
    for product,key in [('pass','FG_PASS_XTR'),('tip','FG_TIP_XTR')]:
        value=os.getenv(key,'')
        if re.fullmatch('[1-9][0-9]{0,4}',value):out[product]=int(value)
    return out

def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS fg525_orders(
      id text PRIMARY KEY,account text NOT NULL, product text NOT NULL,amount int NOT NULL,
      created bigint NOT NULL, checkout text,charge text UNIQUE,paid bigint,refunded boolean DEFAULT false)""")
    c.execute('CREATE INDEX IF NOT EXISTS fg525_accounts ON fg525_orders(account,paid)')

def until(c,uid):
    # Rebuild entitlements after refunds. Overlapping passes stack.
    end=0
    for (at,) in c.execute("SELECT paid FROM fg525_orders WHERE account=%s AND product='pass' AND paid IS NOT NULL AND NOT refunded ORDER BY paid",(str(uid),)).fetchall():
        end=max(end,int(at))+2592000
    return end

def expiry(uid):
    if not offers() and os.getenv('FG_PASS_READ')!='1':return 0
    from store56 import connect
    with connect() as c:
        init(c)
        return until(c,uid)

def invoice(c,uid,kind,now):
    price=offers()[kind]
    init(c)
    key=secrets.token_urlsafe(22)
    c.execute('INSERT INTO fg525_orders(id,account,product,amount,created) VALUES(%s,%s,%s,%s,%s)',(key,str(uid),kind,price,now))
    title='Pro · 30 days' if kind=='pass' else 'Voluntary support'
    return dict(title=title,description='Extra path statistics. No automatic renewal.' if kind=='pass' else 'Optional contribution. No access or benefits.',
       payload=key,provider_token='',currency='XTR',prices=[dict(label=title,amount=price)])

def accept(c,q,now):
    if q.get('currency')!='XTR':return False
    row=c.execute("""UPDATE fg525_orders SET checkout=%s WHERE id=%s AND account=%s AND amount=%s
      AND paid IS NULL AND NOT refunded AND created BETWEEN %s AND %s AND (checkout IS NULL OR checkout=%s)
      RETURNING product""",(q['id'],q['invoice_payload'],str(q['from']['id']),q['total_amount'],now-900,now,q['id'])).fetchone()
    return bool(row and offers().get(row[0])==q['total_amount'])

def payment(c,uid,q,at,refund=False):
    if q.get('currency')!='XTR':return False
    # A refund can arrive before a retried successful_payment.
    row=c.execute("""UPDATE fg525_orders SET charge=%s, paid=coalesce(paid,%s),refunded=refunded OR %s
      WHERE id=%s AND account=%s AND amount=%s AND checkout IS NOT NULL AND (charge IS NULL OR charge=%s)
      RETURNING id""",(q['telegram_payment_charge_id'],at,refund,q['invoice_payload'],str(uid),q['total_amount'],q['telegram_payment_charge_id'])).fetchone()
    return bool(row)

def handle(d,api,connect,now):
    q=d.get('pre_checkout_query')
    if q:
        try:
            with connect() as c:ok=accept(c,q,now)
        except Exception:ok=False
        api('answerPreCheckoutQuery',pre_checkout_query_id=q['id'],ok=ok,**({} if ok else {'error_message':'Invoice unavailable. Please reopen your account.'}))
        return True
    m=d.get('message') or {}
    refund='refunded_payment' in m
    pay=m.get('refunded_payment') or m.get('successful_payment')
    if not pay:return False
    if m['chat']['type']!='private' or m.get('forward_origin') or m.get('forward_date'):return True
    with connect() as c:
        if not payment(c,m['chat']['id'],pay,m['date'],refund):raise ValueError('Payment mismatch')
    return True

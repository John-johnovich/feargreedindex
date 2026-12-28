"""Metadata from authenticated Telegram updates. Never fetch channel history."""
import os
import time
import events520 as events

def extract(message,seen,forward=False):
    origin=message.get('forward_origin') if forward else message
    if not origin or (forward and origin.get('type')!='channel'):return
    chat=origin.get('chat') or {}
    name=(chat.get('username') or '').lower()
    source=next((k for k,v in events.CHANNELS.items() if v==name),None)
    if not source or chat.get('type')!='channel' or not chat.get('id'):return
    mid=origin.get('message_id')
    date=origin.get('date')
    if type(mid)!=int or mid<=0 or type(date)!=int or not 0<date*1000<=seen:return
    text=message.get('text') or message.get('caption') or ''
    try:sample=events.event(source,text[:480],seen)
    except ValueError:return
    link=f'https://t.me/{name}/{mid}'
    item=events.event(source,link,seen,date*1000,sample['scope'],link,'forwarded' if forward else '')
    key=events.digest('tg',chat['id'],mid)
    item.update(id=key,group_id=key,topic=sample['topic'],ingest='forward' if forward else 'auto')
    return item

def capture(message,forward=False):
    if os.getenv('FG_NEWS_520')=='0':return 'News ledger disabled.'
    item=extract(message,time.time_ns()//1000000,forward)
    if not item:return 'Skipped · forward an original text post from @kopeechkav or @markettwits.'
    from store56 import connect
    with connect() as c:events.write(c,[item])
    return 'Recorded or already seen · '+item['link']+' · '+item['scope']+' · '+item['topic']

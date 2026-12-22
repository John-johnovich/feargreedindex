"""Optional local, non-networked single-snapshot preview. Never includes the account database."""
import json
from flow_study import save
from market_data import json_value


def export(folder,template,result):
    asset=result['asset']
    if asset not in ('BTC','ETH'):
        raise ValueError('Wrong asset')
    allowed=('regimes','dashboard_version','asset','interval','completed_at','available_sections',
        'requested_sections','price','change_pct','ticker_time','research','candle_chart',
        'target_speed','market_tiles','drawdown_curve','session_study','path_risk','data_quality','synthesis')
    payload={k:result[k] for k in allowed if k in result}
    ctx=result.get('market_context',{})
    payload['market_context']={k:ctx[k] for k in ('basis','reference','targets','zones','flows',
        'flow_end','divergence','oi_change_6h_pct') if k in ctx}
    raw=json.dumps(payload,ensure_ascii=True,default=json_value,allow_nan=False).replace('<','\\u003c')
    page=template.split("q('.asset').forEach(b=>b.onclick=")[0]
    if 'function render(r)' not in page or 'function runAnalysis' not in page:
        raise ValueError('Preview template mismatch')
    page=page.replace('__FG_INSTANCE__','offline').replace('RESEARCH 4.16','OFFLINE · 4.16')
    page=page.replace('<head>',"""<head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">""")
    if 'Content-Security-Policy' not in page:
        raise ValueError('Missing preview restrictions')
    page+="""
const data=PAYLOAD;
$('runForm').hidden=true;
$('levelsPanel').hidden=true;
$('news').parentElement.hidden=true;
q('.asset').forEach(b=>b.hidden=b.dataset.asset!==data.asset);
render(data);
text('status','Offline snapshot · '+stamp(data.completed_at)+' · no updates');
})();
</script></body></html>""".replace('PAYLOAD',raw)
    path=folder/(asset.lower()+'_phone_416.html')
    save(path,page.encode('utf8'))
    return path

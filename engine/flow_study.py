"""Development-only nested models. No selection of live weights."""
import csv
import io
import json
import math
import os
import statistics as stats
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from analog_calibration import paired_improvement, MIN_FIT, MIN_EVAL, MIN_CLASS, FIT_SHARE
from behavioral_features import FEATURE_NAMES

H = 3600000
BASE = ('log_return_6_pct', 'log_return_24_pct', 'return_std_24_pct', 'range_position_24')
F = ('quote_imbalance_6',)
O = ('oi', 'oi_x_return')
S = ('spot',)
FLOW_GROUP = ('quote_imbalance_6','quote_imbalance_24','quote_imbalance_48')
TRIALS = {
    'perp_group_vs_16': (tuple(k for k in FEATURE_NAMES if k not in FLOW_GROUP), FLOW_GROUP),
    'spot_oi_vs_19': (FEATURE_NAMES, S+O),
    'perp_flow': (BASE, F),
    'spot_after_perp': (BASE+F, S),
    'oi_after_perp': (BASE+F, O),
    'oi_after_both': (BASE+F+S, O),
    'all_vs_price': (BASE, F+S+O),
}


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def files_for(symbol, decisions):
    if symbol not in ('BTCUSDT', 'ETHUSDT'):
        raise ValueError('Invalid instrument')
    def date(t):
        return datetime.fromtimestamp(t/1000, timezone.utc).strftime('%Y-%m-%d')
    months = {date(t-i*H)[:7] for t in decisions for i in (1, 6)}
    days = {date(t-i*H-300000) for t in decisions for i in (0, 6)}
    for month in sorted(months):
        yield 'spot', f'spot/monthly/klines/{symbol}/1h/{symbol}-1h-{month}.zip'
    for day in sorted(days):
        yield 'oi', f'futures/um/daily/metrics/{symbol}/{symbol}-metrics-{day}.zip'


def parse(raw, name, kind, symbol, warnings=None):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        item = z.getinfo(name[:-4]+'.csv')
        if item.file_size > 4000000:
            raise ValueError('Archive too large')
        rows = csv.reader(io.StringIO(z.read(item).decode('utf-8-sig')))
        values = {}
        if kind == 'oi':
            header = next(rows)
            cols = [header.index(k) for k in ('create_time','symbol','sum_open_interest')]
        rejected = set()
        for line, row in enumerate(rows, 2):
            if kind == 'spot':
                if row[0]=='open_time':
                    continue
                start, end = int(row[0]), int(row[6])
                unit = 1000 if start >= 10**15 else 1
                ts = start//unit
                total, buy = float(row[7]), float(row[10])
                if start%(H*unit) or end != start+H*unit-1 or not 0<=buy<=total<math.inf:
                    raise ValueError('Invalid spot bar')
                value = total, buy
            else:
                # Keep strict instrument checks. Quarantine damaged points individually.
                if len(row)>cols[1] and row[cols[1]]!=symbol:
                    raise ValueError('Wrong OI instrument')
                ts = None
                try:
                    dt = datetime.fromisoformat(row[cols[0]])
                    if not dt.tzinfo:
                        dt = dt.replace(tzinfo=timezone.utc)
                    dt = dt.astimezone(timezone.utc)
                    if dt.microsecond or dt.second or dt.minute%5:
                        raise ValueError('Off-grid timestamp')
                    if '-metrics-' in name and not name.endswith(dt.date().isoformat()+'.zip'):
                        raise ValueError('Outside archive day')
                    ts = int(dt.timestamp())*1000
                    value = float(row[cols[2]])
                    if not 0<value<math.inf:
                        raise ValueError('Invalid quantity')
                    if ts in rejected or ts in values:
                        raise ValueError('Duplicate timestamp')
                except (ValueError, IndexError, OverflowError) as exc:
                    if warnings is None:
                        raise ValueError('Invalid OI row') from exc
                    if ts is not None:
                        rejected.add(ts)
                        values.pop(ts,None)
                    warnings.append([name,line,ts,str(exc)[:90]])
                    continue
            if ts in values:
                raise ValueError('Duplicate timestamp')
            values[ts] = value
        return values


def history(folder, symbol, decisions, download, warnings=None):
    spot, oi, issues = {}, {}, []
    failed = {'spot':0, 'oi':0}
    pending = list(files_for(symbol, decisions))
    for i,(kind, url) in enumerate(pending):
        if download and i%10==0:
            print(f'{symbol} · архивы {i}/{len(pending)}',flush=True)
        path = folder/Path(url).name
        try:
            cached = path.is_file()
            if cached:
                raw = path.read_bytes()
            elif download and failed[kind]<3:
                with urllib.request.urlopen('https://data.binance.vision/data/'+url, timeout=6) as f:
                    raw = f.read(2000001)
                if len(raw)>2000000:
                    raise ValueError('Large download')
            else:
                issues.append([path.name, 'missing'])
                continue
            batch = parse(raw, path.name, kind, symbol, warnings)
            if not batch:
                raise ValueError("No valid observations")
            dest = spot if kind=='spot' else oi
            if dest.keys() & batch.keys():
                raise ValueError('Overlapping archives')
            if not cached:
                folder.mkdir(exist_ok=True)
                save(path,raw)
            dest.update(batch)
            failed[kind]=0
        except Exception as exc:
            failed[kind]+=1
            issues.append([path.name, type(exc).__name__ + ': ' + str(exc)[:120]])
    return spot, oi, issues


def features(row, spot, oi):
    x = dict(zip(FEATURE_NAMES,row.values))
    t = row.decision
    bars = [spot.get(t-i*H) for i in range(1,7)]
    if all(bars):
        vol = sum(b[0] for b in bars)
        if vol>0:
            x['spot'] = 2*sum(b[1] for b in bars)/vol-1
    a, b = oi.get(t-6*H-300000), oi.get(t-300000)
    if a and b:
        x['oi'] = math.log(b/a)
        if x['log_return_6_pct'] is not None:
            x['oi_x_return'] = x['oi']*x['log_return_6_pct']
    return x


def predictor(rows, keys, side):
    # Ridge least squares with unpenalized intercept and fixed lambda/n = 0.1.
    centers = [stats.fmean(x[k] for x,y in rows) for k in keys]
    scales = [stats.pstdev(x[k] for x,y in rows) or 1 for k in keys]
    def vector(x):
        return [(x[k]-m)/s for k,m,s in zip(keys,centers,scales)]
    v = [vector(x) for x,y in rows]
    mean = stats.fmean(y[side] for x,y in rows)
    cols = list(zip(*v))
    A = [[sum(a*b for a,b in zip(c,d))+(0.1*len(rows) if i==j else 0)
          for j,d in enumerate(cols)] + [sum(a*(y[side]-mean) for a,(_,y) in zip(c,rows))]
         for i,c in enumerate(cols)]
    for i,c in enumerate(A):
        pivot = c[i]
        c[:] = [a/pivot for a in c]
        for j,d in enumerate(A):
            if i!=j:
                d[:] = [a-d[i]*b for a,b in zip(d,c)]
    return lambda x: max(0.,min(1.,mean+sum(c[-1]*z for c,z in zip(A,vector(x)))))


def compare(rows, spot, oi, *, trials=TRIALS, enrich=None):
    if any(a.maturity>b.start for a,b in zip(rows,rows[1:])) or any(r.split!='validation' for r in rows):
        raise ValueError('Expected disjoint validation windows')
    data = [(features(r,spot,oi),r.hits) for r in rows]
    if enrich:
        for x,_ in data:
            enrich(x)
    return compare_data(data,trials)


def compare_data(data,trials):
    split = int(len(data)*FIT_SHARE)
    results = {}
    for name,(base,extra) in trials.items():
        def usable(part):
            return [(x,y) for x,y in part if all(x.get(k) is not None and math.isfinite(x[k]) for k in base+extra)]
        fit, check = usable(data[:split]), usable(data[split:])
        report = results[name] = dict(fit=len(fit),evaluation=len(check),controls=base,added=extra)
        for side,label in enumerate(('long','short')):
            hits = [sum(y[side] for x,y in group) for group in (fit,check)]
            item = report[label] = dict(fit_hits=hits[0],eval_hits=hits[1],status='insufficient_history')
            if len(fit)<MIN_FIT or len(check)<MIN_EVAL:
                continue
            if min(*hits,len(fit)-hits[0],len(check)-hits[1])<MIN_CLASS:
                item.update(status='insufficient_classes')
                continue
            pairs = []
            for keys in (base,base+extra):
                model = predictor(fit,keys,side)
                pairs.append([(model(x),y[side]) for x,y in check])
            scores = [stats.fmean((p-y)**2 for p,y in group) for group in pairs]
            prior = hits[0]/len(fit)
            item['brier_constant_fit'] = stats.fmean((prior-y[side])**2 for x,y in check)
            item.update(status='computed',brier_base=scores[0],brier_plus=scores[1],
                        **paired_improvement(*pairs))
    return results


def run(root, rows, report, download=False):
    symbol = report['symbol']
    spot,oi,issues = history(root/'flow_archives',symbol,[r.decision for r in rows],download)
    out = {k:report[k] for k in ('symbol','windows','target_price_pct','horizon_hours','dataset_sha256','reserved_test_rows','decision_times_ms')}
    out.update(version='4.8',scoring_allowed=False, outcome='target_hit_by_horizon',
               split_index=int(len(rows)*FIT_SHARE),oi_lag_minutes=5,archive_issues=issues,
               comparisons=compare(rows,spot,oi))
    path=root/(symbol[:-4].lower()+'_flow_48.json')
    save(path,json.dumps(out,indent=2,allow_nan=False).encode())
    for name,r in out['comparisons'].items():
        values = [f"{r[s]['mean_improvement']:+.4f}" if r[s]['status']=='computed' else 'n/a' for s in ('long','short')]
        print(f"{symbol} · {name} · {r['fit']}/{r['evaluation']} · ΔBrier LONG {values[0]} SHORT {values[1]}",flush=True)
    if issues:
        print(f'{symbol} · архивов недоступно {len(issues)} · см. {path.name}',flush=True)
    return out['comparisons']

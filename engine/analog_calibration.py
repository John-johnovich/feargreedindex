"""Chronological DEVELOPMENT calibration of independent target-hit frequencies.

No test outcomes are read. No live score, trade instruction or automatic activation.
Python standard library; uses the frozen step 4.1 analog algorithm.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import os
import tempfile
import statistics as st
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from historical_analogs import AnalogIndex, LiveQuery, read_dataset, SIDES
from historical_data import PERIODS
from market_data import utc_ms, json_value

VERSION = "0.1.0"
K, MIN_ANALOGS, MIN_FEATURES, STRIDE = 50, 20, 12, 72
FIT_SHARE = 0.55
MIN_FIT, MIN_EVAL, MIN_CLASS = 30, 30, 5
RIDGE_BIAS, RIDGE_WEIGHT = 10.0, 0.25
OOD_MIN, OOD_QUANTILE = 20, 0.90
BLOCK, BOOTSTRAPS, SEED = 5, 1000, 431
MODELS = ("train_baseline", "raw_analogs", "adjusted_baseline", "adjusted_blend")


@dataclass(frozen=True, slots=True)
class Evidence:
    start: int
    decision: int
    maturity: int
    raw: tuple[float, float]
    base: tuple[float, float]
    actual: tuple[bool, bool]
    mask: tuple[str, ...]
    distance: float
    analog_count: int

    def __post_init__(self):
        if not self.start < self.decision < self.maturity:
            raise ValueError("Invalid observation timing")
        if len(self.raw) != 2 or len(self.base) != 2 or len(self.actual) != 2:
            raise ValueError("Two independent directions required")
        if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1
               for v in self.raw + self.base):
            raise ValueError("Invalid empirical frequency")
        if any(type(v) is not bool for v in self.actual):
            raise ValueError("Invalid target-hit label")
        if not self.mask or len(set(self.mask)) != len(self.mask) or not math.isfinite(self.distance) or self.distance < 0:
            raise ValueError("Invalid feature mask or distance")
        if type(self.analog_count) is not int or self.analog_count < MIN_ANALOGS:
            raise ValueError("Insufficient analogs")


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def lerp_quantile(values, probability):
    values = sorted(values)
    if not values or not 0 <= probability <= 1:
        raise ValueError("Invalid quantile")
    x = (len(values)-1)*probability
    lo = int(x)
    return values[lo] + (values[min(lo+1, len(values)-1)]-values[lo])*(x-lo)


def schedule(validation, train_last_maturity, step_ms):
    """Fixed schedule independent of features, availability, or realized outcomes."""
    if step_ms <= 0:
        raise ValueError("Invalid interval")
    selected, skipped, previous, next_start, next_decision = [], Counter(), None, train_last_maturity, None
    for row in validation:
        if row.split != "validation" or not row.start < row.decision < row.maturity:
            raise ValueError("Expected chronological validation rows")
        if previous is not None and row.decision <= previous:
            raise ValueError("Validation chronology violated")
        previous = row.decision
        if row.start < train_last_maturity:
            skipped["overlap_train"] += 1
        elif row.start < next_start or (next_decision is not None and row.decision < next_decision):
            skipped["sampling_stride_or_overlap"] += 1
        else:
            selected.append(row)
            next_start = row.maturity
            next_decision = row.decision + STRIDE*step_ms
    return selected, dict(skipped)


def get_evidence(index, row, has_stop):
    # Deliberately use the same unlabeled query interface as live_analysis.
    # row.hits is accessed only AFTER prediction; it never enters the search.
    q = LiveQuery(row.start, row.decision, row.values)
    result = index.query_live(q, k=K, min_analogs=MIN_ANALOGS, min_features=MIN_FEATURES, has_stop=has_stop)
    if result["status"] != "computed":
        return None, result["status"]
    raw = tuple(result["analogs"][s]["target_frequency_pct"]/100 for s in SIDES)
    base = tuple(result["baseline"][s]["target_frequency_pct"]/100 for s in SIDES)
    e = Evidence(row.start, row.decision, row.maturity, raw, base, row.hits,
                 tuple(result["used_features"]), result["distance"]["median"], result["analog_count"])
    return e, "computed"


def class_counts(rows, side):
    hits = sum(int(r.actual[side]) for r in rows)
    return {"hits": hits, "misses": len(rows)-hits}


def enough_classes(rows, side):
    return min(class_counts(rows, side).values()) >= MIN_CLASS


def fit_side(rows, side):
    """Ridge-regularized Brier adjustment BEFORE clipping.

    residual y-b = c + w*(a-b), 0<=w<=1.
    c,w minimize sum squared residuals + 10*c² + .25*w².
    Adjusted baseline uses c0 with w fixed at 0; fit on same prefix.
    """
    if side not in (0, 1) or len(rows) < MIN_FIT or not enough_classes(rows, side):
        return None
    ds = [r.raw[side]-r.base[side] for r in rows]
    rs = [int(r.actual[side])-r.base[side] for r in rows]
    n = len(rows)+RIDGE_BIAS
    sd, sr = math.fsum(ds), math.fsum(rs)
    den = math.fsum(d*d for d in ds)+RIDGE_WEIGHT-sd*sd/n
    if not den > 0:
        raise ArithmeticError("Invalid ridge denominator")
    weight = clamp((math.fsum(d*r for d, r in zip(ds, rs))-sd*sr/n)/den)
    return {"weight": weight, "bias": (sr-weight*sd)/n, "baseline_bias": sr/n,
            "fit_rows": len(rows), "fit_class_counts":class_counts(rows, side)}


def predictions(row, side, model):
    a, b = row.raw[side], row.base[side]
    result = {"train_baseline": b, "raw_analogs": a}
    if model is not None:
        result.update(adjusted_baseline=clamp(b+model["baseline_bias"]),
                      adjusted_blend=clamp(b+model["bias"]+model["weight"]*(a-b)))
    return result


def metrics(pairs):
    if not pairs:
        return None
    n = len(pairs)
    f = lambda ps: st.fmean(ps)
    eps = 1e-12
    if any(type(y) is not bool or not math.isfinite(p) or not 0<=p<=1 for p,y in pairs):
        raise ValueError("Invalid probability/label pair")
    bins = []
    for i in range(5):
        group = [(p, y) for p, y in pairs if min(int(p*5),4) == i]
        bins.append({"lower_pct":20*i,"upper_pct":20*(i+1),"n":len(group),
                     "mean_estimate_pct":100*f(p for p,_ in group) if group else None,
                     "actual_frequency_pct":100*f(y for _,y in group) if group else None})
    return {
        "n":n,"brier":f((p-y)**2 for p,y in pairs),
        "log_loss":-f(math.log(clamp(p if y else 1-p,eps,1-eps)) for p,y in pairs),
        "estimated_frequency_pct":100*f(p for p,_ in pairs),
        "actual_frequency_pct":100*f(y for _,y in pairs),
        "reliability_bins":bins
    }


def paired_improvement(pairs_a, pairs_b, *, seed=SEED):
    """Brier(a)-Brier(b): positive means candidate b improved over reference a.
    Exploratory circular moving-block bootstrap of ordered usable queries.
    """
    if len(pairs_a) != len(pairs_b) or any(a[1] != b[1] for a,b in zip(pairs_a,pairs_b)):
        raise ValueError("Paired predictions must share the same labels")
    if len(pairs_a) < MIN_EVAL:
        return None
    values = [(a-y)**2-(b-y)**2 for (a,y),(b,_) in zip(pairs_a,pairs_b)]
    n=len(values)
    rng=random.Random(seed)
    means=[]
    for _ in range(BOOTSTRAPS):
        chosen=[]
        while len(chosen)<n:
            start=rng.randrange(n)
            chosen.extend(values[(start+j)%n] for j in range(BLOCK))
        means.append(st.fmean(chosen[:n]))
    return {"mean_improvement":st.fmean(values),
            "bootstrap_95_pct":[lerp_quantile(means,.025),lerp_quantile(means,.975)],
            "block_size":BLOCK,"replicates":BOOTSTRAPS}


def distance_thresholds(fit):
    grouped=defaultdict(list)
    for e in fit:
        grouped[e.mask].append(e.distance)
    return {mask:{"n":len(vals),"median_distance_p90":lerp_quantile(vals,OOD_QUANTILE)}
            for mask,vals in grouped.items() if len(vals)>=OOD_MIN}


def distance_status(e, thresholds):
    threshold=thresholds.get(e.mask)
    if threshold is None:return "unassessed"
    return "outside_reference_distance" if e.distance>threshold["median_distance_p90"] else "within_reference_distance"


def evaluate(fit, evaluation):
    """Only the earlier chronological subset enters fit; no model refit in evaluation."""
    if any(a.maturity>b.start for a,b in zip(fit+evaluation,(fit+evaluation)[1:])):
        raise ValueError("Calibration/evaluation windows overlap")
    results={}
    cutoffs=distance_thresholds(fit)
    ood_counts=Counter(distance_status(row,cutoffs) for row in evaluation)
    per_query=[]
    for row in evaluation:
        per_query.append({"decision_utc":utc_ms(row.decision),"start_utc":utc_ms(row.start),
                          "maturity_utc":utc_ms(row.maturity),"analog_count":row.analog_count,
                          "used_features":list(row.mask),"median_distance":row.distance,
                          "distance_status":distance_status(row,cutoffs),
                          "actual":dict(zip(SIDES,row.actual)),"predictions":{}})
    for i,side in enumerate(SIDES):
        model=fit_side(fit,i)
        values=defaultdict(list)
        subsets=defaultdict(lambda:defaultdict(list))
        for row,record in zip(evaluation,per_query):
            preds=predictions(row,i,model);record["predictions"][side]=preds
            for name,p in preds.items():
                pair=(p,row.actual[i]);values[name].append(pair)
                subsets[record["distance_status"]][name].append(pair)
        stats={name:metrics(values.get(name,[])) for name in MODELS}
        comparisons={}
        if model is not None:
            for ref in ("train_baseline","raw_analogs","adjusted_baseline"):
                comparisons[ref]=paired_improvement(values[ref],values["adjusted_blend"],seed=SEED+i)
        if model is None:
            state="insufficient_calibration_sample"
        elif len(evaluation)<MIN_EVAL or not enough_classes(evaluation,i):
            state="insufficient_evaluation_sample"
        elif (comparisons["adjusted_baseline"]["bootstrap_95_pct"][0]>0 and
              comparisons["raw_analogs"]["mean_improvement"]>0 and
              comparisons["train_baseline"]["mean_improvement"]>0 and model["weight"]>0):
            state="candidate_for_locked_test"
        else:
            state="no_clear_added_value"
        results[side]={"status":state,"fit":model,"fit_class_counts":class_counts(fit,i),
                       "evaluation_class_counts":class_counts(evaluation,i),"metrics":stats,
                       "paired_brier_improvement_vs":comparisons,
                       "distance_subsets":{key:{name:metrics(pairs) for name,pairs in data.items()}
                                           for key,data in subsets.items()}}
    calibration_observations=[{
        "start_utc":utc_ms(e.start),"decision_utc":utc_ms(e.decision),"maturity_utc":utc_ms(e.maturity),
        "raw_analogs":dict(zip(SIDES,e.raw)),"train_baseline":dict(zip(SIDES,e.base)),
        "actual":dict(zip(SIDES,e.actual)),"used_features":list(e.mask),
        "analog_count":e.analog_count,"median_distance":e.distance
    } for e in fit]
    return {"sides":results,"calibration_observations":calibration_observations,"distance_reference_thresholds":[{"features":list(mask),**value} for mask,value in cutoffs.items()],
            "evaluation_distance_counts":dict(ood_counts),"evaluation_predictions":per_query}


def run(metadata, train, validation, test_count, *, progress=None):
    identity, config=metadata
    if identity not in (("binance","usdt_perpetual","BTCUSDT","1h"),("binance","usdt_perpetual","ETHUSDT","1h")):
        raise ValueError("Expected BTC/ETH Binance USDT perpetual 1h research_dataset")
    step_ms=PERIODS[identity[3]]*1000
    index=AnalogIndex(train)
    scheduled,skipped=schedule(validation,index.last_maturity,step_ms)
    # Split BEFORE predictions and missing-data filtering. No outcome-dependent selection.
    split=int(len(scheduled)*FIT_SHARE)
    fit_rows,eval_rows=scheduled[:split],scheduled[split:]
    fit,evaluation=[],[]
    details=[]; counts={"calibration":Counter(),"evaluation":Counter()}
    for i,row in enumerate(scheduled):
        part="calibration" if i<split else "evaluation"
        e,status=get_evidence(index,row,config.stop_price_pct is not None)
        counts[part][status]+=1
        if e is not None:(fit if i<split else evaluation).append(e)
        details.append({"phase":part,"decision_utc":utc_ms(row.decision),"status":status})
        if progress and ((i+1)%10==0 or i+1==len(scheduled)):progress(i+1,len(scheduled))
    report=evaluate(fit,evaluation)
    return {"version":VERSION,"status":"research_only","scoring_allowed":False,
            "semantics":"development_calibrated_target_hit_estimates_not_trade_success",
            "symbol":identity[2],"source":identity[0],"market":identity[1],"interval":identity[3],
            "target":{"horizon_bars":config.horizon_bars,"target_roi_pct":config.target_roi_pct,
                      "leverage":config.leverage,"target_price_pct":config.target_price_pct,
                      "stop_price_pct":config.stop_price_pct,"entry_rule":"next_bar_open_hypothetical"},
            "train_rows":len(train),"validation_rows":len(validation),"reserved_test_rows":test_count,
            "train_last_maturity_utc":utc_ms(index.last_maturity),
            "parameters":{"k":K,"min_analogs":MIN_ANALOGS,"min_features":MIN_FEATURES,
                          "stride_bars":STRIDE,"calibration_share":FIT_SHARE,"min_fit":MIN_FIT,
                          "min_evaluation":MIN_EVAL,"min_each_class":MIN_CLASS,"ridge_bias":RIDGE_BIAS,
                          "ridge_weight":RIDGE_WEIGHT,"distance_quantile":OOD_QUANTILE,"min_distance_reference":OOD_MIN,
                          "bootstrap_block":BLOCK,"bootstrap_replicates":BOOTSTRAPS,"bootstrap_seed":SEED},
            "sampling":{"scheduled_queries":len(scheduled),"not_scheduled":skipped,
                        "calibration_scheduled":len(fit_rows),"evaluation_scheduled":len(eval_rows),
                        "calibration_usable":len(fit),"evaluation_usable":len(evaluation),
                        "calibration_coverage_pct":100*len(fit)/len(fit_rows) if fit_rows else None,
                        "evaluation_coverage_pct":100*len(evaluation)/len(eval_rows) if eval_rows else None,
                        "calibration_first_utc":utc_ms(fit_rows[0].decision) if fit_rows else None,
                        "calibration_last_maturity_utc":utc_ms(fit_rows[-1].maturity) if fit_rows else None,
                        "evaluation_first_start_utc":utc_ms(eval_rows[0].start) if eval_rows else None,
                        "statuses":{name:dict(c) for name,c in counts.items()}},
            **report,"schedule":details,
            "warnings":["validation_previously_used_exploratory_not_final_holdout",
                        "test_outcomes_not_read_no_production_activation",
                        "target_touch_not_trade_profit_or_tp_before_sl",
                        "circular_block_bootstrap_exploratory_not_guaranteed_independence",
                        "feature_mask_distance_diagnostic_not_market_risk",
                        "historical_ohlcv_only_no_weights_for_other_modules"]}


def summary(report):
    return {**{k:v for k,v in report.items() if k not in ("evaluation_predictions","calibration_observations","schedule","sides","distance_reference_thresholds")},
            "sides":{s:{**{k:v for k,v in info.items() if k not in ("metrics","distance_subsets")},
                       "metrics":{name:({k:v for k,v in m.items() if k!="reliability_bins"} if m else None)
                                  for name,m in info["metrics"].items()}}
                     for s,info in report["sides"].items()}}


def digest(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
    return h.hexdigest()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--replace",action="store_true")
    args=p.parse_args()
    try:
        if args.dataset.resolve()==args.output.resolve():
            raise ValueError("Output must not overwrite dataset")
        if args.output.exists() and not args.replace:
            raise ValueError("Output exists; use another filename or --replace")
        fingerprint=digest(args.dataset)
        metadata,train,validation,test_count=read_dataset(args.dataset)
        if digest(args.dataset)!=fingerprint:
            raise ValueError("Dataset changed during reading")
        import sys
        report=run(metadata,train,validation,test_count,
                   progress=lambda done,total:print(f"Calibration queries: {done}/{total}",file=sys.stderr,flush=True))
        report.update(dataset=args.dataset.name,dataset_sha256=fingerprint)
        payload=json.dumps(report,default=json_value,allow_nan=False,ensure_ascii=False,indent=2)+"\n"
        if args.replace:
            fd,tmp=tempfile.mkstemp(prefix=".fg-calibration-",suffix=".tmp",dir=args.output.parent)
            try:
                with os.fdopen(fd,"w",encoding="utf-8") as out:out.write(payload)
                os.replace(tmp,args.output)
            finally:
                if os.path.exists(tmp):os.unlink(tmp)
        else:
            with args.output.open("x",encoding="utf-8") as out:out.write(payload)
        print(json.dumps(summary(report),default=json_value,allow_nan=False,ensure_ascii=False,indent=2))
        return 0
    except (OSError,ValueError,TypeError,ArithmeticError,KeyError) as exc:
        p.exit(1,f"Analog calibration: {exc}\n")


if __name__=="__main__":
    raise SystemExit(main())

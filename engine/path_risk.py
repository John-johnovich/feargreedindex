"""Historical path exposure in price percent. No fitting or trading score."""
from decimal import Decimal, InvalidOperation
from statistics import median

SIDES = ('long', 'short')


def number(raw):
    if isinstance(raw, bool):
        raise ValueError('Boolean price excursion')
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Invalid price excursion') from exc
    if not value.is_finite() or not 0 <= value <= Decimal('1e12'):
        raise ValueError('Invalid price excursion')
    return value


def extract(outcome):
    """Take adverse excursion up to the earlier of first target and horizon."""
    try:
        horizon = number(outcome['horizon_mae_pct'])
        if outcome['target_reached'] is False:
            return horizon, horizon
        if outcome['target_reached'] is not True:
            return None
        lo = number(outcome['pre_target_mae_lower_pct'])
        hi = number(outcome['pre_target_mae_upper_pct'])
        return (lo, hi) if lo <= hi <= horizon else None
    except (ValueError, KeyError, TypeError):
        return None


def interval(low, high, n):
    if not 0 <= low <= high <= n or not n:
        raise ValueError('Impossible count bounds')
    return dict(lower_count=low, upper_count=high, lower_pct=100*low/n, upper_pct=100*high/n)


def summarize(rows, threshold_pct, *, cohort="train"):
    threshold = number(threshold_pct)
    if not threshold or threshold >= 100:
        raise ValueError('Threshold must be between 0 and 100 percent')
    rows = tuple(rows)
    if not rows or cohort not in ("train","validation") or any(r.split != cohort for r in rows):
        raise ValueError('Unexpected cohort')
    chronological = sorted(rows, key=lambda r: r.start)
    if any(a.maturity > b.start for a,b in zip(chronological, chronological[1:])):
        raise ValueError('Overlapping analogs')
    n = len(rows)
    result = dict(status='computed', scoring_allowed=False, analog_count=n,
                  semantics='historical_path_bounds_until_target_or_horizon',
                  threshold_price_pct=str(threshold), sides={})
    for i, side in enumerate(SIDES):
        valid, hits = [], 0
        certain = possible = success = uncertain_success = missing_hits = 0
        for r in rows:
            hit = r.hits[i]
            if type(hit) is not bool:
                raise ValueError('Missing target label')
            hits += int(hit)
            bounds = r.path_bounds[i]
            if bounds is None:
                missing_hits += int(hit)
                continue
            lo, hi = map(number, bounds)
            if lo > hi:
                raise ValueError('Inverted path bounds')
            valid.append((lo, hi))
            certain += int(lo >= threshold)
            possible += int(hi >= threshold)
            success += int(hit and hi < threshold)
            uncertain_success += int(hit and lo < threshold <= hi)
        missing = n-len(valid)
        if missing:
            result['status'] = 'partial'
        info = dict(target_hits=hits, valid_paths=len(valid), missing_paths=missing,
                    ambiguous_hit_paths=uncertain_success, missing_hit_paths=missing_hits,
                    adverse_before_target_or_end=interval(certain, possible+missing, n),
                    target_before_adverse=interval(success, success+uncertain_success+missing_hits, n))
        if valid:
            info['median_adverse_valid_pct'] = [float(median(x[j] for x in valid)) for j in (0,1)]
        else:
            info.update(adverse_before_target_or_end=None, median_adverse_valid_pct=None,
                        target_before_adverse=None)
        result['sides'][side] = info
    if all(not x['valid_paths'] for x in result['sides'].values()):
        result['status'] = 'unavailable'
    return result


def drawdown_curve(rows, reference, *, cohort="train"):
    """Same disjoint cohort for every threshold. No re-ranking or refitting."""
    rows = tuple(rows)
    grid = sorted({number(x) for x in ('0.25','0.50','0.75','1.00','1.09','1.50','2.00',reference)})
    points = []
    for d in grid:
        sample = summarize(rows, d, cohort=cohort)
        point = {'threshold_price_pct': str(d), 'sides': {}}
        for i, side in enumerate(SIDES):
            x = sample['sides'][side]
            hits, early = x['target_hits'], x['target_before_adverse']
            out = dict(target_hits=hits, target_first=early, adverse_first=x['adverse_before_target_or_end'],
                       later_target_count=None, adverse_share_among_hits=None,
                       recovery_after_adverse_pct=None, valid_paths=x['valid_paths'])
            if early is not None:
                # Hit after drawdown = all hits minus target-first hits.
                lo, hi = hits-early['upper_count'], hits-early['lower_count']
                out['later_target_count'] = [lo, hi]
                if hits:
                    out['adverse_share_among_hits'] = interval(lo, hi, hits)
                # Among misses, MAE through expiry is exact if recorded.
                misses = [r.path_bounds[i] for r in rows if not r.hits[i]]
                known = sum(v is not None and number(v[0]) >= d for v in misses)
                unknown = sum(v is None for v in misses)
                out['adverse_without_target_count'] = [known, known+unknown]
                out['neither_count'] = [len(misses)-known-unknown,len(misses)-known]
                # If zero adverse episodes are possible, a conditional rate
                # may be undefined. Do not report a spurious 0% or 100%.
                if lo + known:
                    out['recovery_after_adverse_pct'] = [100*lo/(lo+known+unknown),100*hi/(hi+known)]
            point['sides'][side] = out
        points.append(point)
    return dict(analog_count=len(rows), scoring_allowed=False, reference_pct=str(reference),
                semantics='historical_first_touch_bounds_same_cohort', thresholds=points)

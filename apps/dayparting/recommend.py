"""
Dayparting recommendation engine (Phase 2, read-only).

For one campaign it proposes a weekly schedule from real hourly data:

  BID MULTIPLIERS (up and down)
    1. Cells: hour of day (24) and weekday x hour (168), over the window.
    2. Each cell's ROAS is shrunk toward the campaign's ROAS with a prior worth
       PRIOR_CLICKS clicks of spend, so thin cells barely move.
    3. multiplier = (shrunk ROAS / campaign ROAS) ** 0.5   (damped)
       A weekday x hour cell with < MIN_CLICKS uses its hour-of-day value; an
       hour with < MIN_CLICKS stays at 1.0.
    4. Scaled so the spend-weighted average multiplier is 1.0 (spend moves
       between hours, total spend stays put), then bounded and rounded to 0.05.
  ACCOUNT PATTERN (fallback for thin campaigns)
    When the rest of the marketplace (same ad type, this campaign excluded)
    has >= ACCOUNT_MIN_TOTAL clicks, its hour-of-week ROAS index becomes the
    prior instead of a flat 1.0:
      hour h:      shrink the campaign's hour toward R x idx_hour[h]
      weekday d,h: that hour's value x (idx_cell[d][h] / idx_hour[h]); a cell
                   with >= MIN_CLICKS of its own is shrunk toward that value
    The prior is worth ACCOUNT_PRIOR_ORDERS orders of spend (orders, not
    clicks, decide how noisy ROAS is). A campaign with 20 orders in total
    follows the account shape (damped); one with hundreds of orders per hour
    follows its own. Account cells need ACCOUNT_MIN_CLICKS, else their index
    is the hour's (or 1.0).
  PAUSE WINDOWS   hours with >= MIN_CLICKS, zero orders and >= 2% of spend
  BUDGET TOP-UP   when the campaign hit its budget on >= 30% of days and the
                  hours it missed earn above target ROAS on uncapped days
  PLACEMENTS      SP/SB only; a placement x hour needs >= MIN_CLICKS

Profit metrics are kept separate: break-even ACoS (contribution margin before
ads / ad sales, from CampaignProfitDaily, i.e. the actual advertised product
mix), target ACoS (override or break-even), actual ACoS, contribution profit.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median

from django.db.models import Sum

from . import insights as ins

MIN_CLICKS = 30
PRIOR_CLICKS = 30
DAMPING = 0.5
STEP = 0.05
MIN_WINDOW_DAYS = 21
ACCOUNT_PRIOR_ORDERS = 20
ACCOUNT_MIN_CLICKS = 300
ACCOUNT_MIN_TOTAL = 3000
_PATTERN_CACHE: dict = {}


def _r(x, step=STEP):
    return round(round(x / step) * step, 2)


def profit_metrics(mp, campaign_id, start, end, cost, sales) -> dict:
    from apps.dashboard.models import CampaignProfitDaily
    agg = (CampaignProfitDaily.objects.filter(marketplace=mp, campaign_id=campaign_id, date__gte=start, date__lte=end)
           .aggregate(rev=Sum('ad_revenue'), cm=Sum('contribution_margin'), gp=Sum('gross_profit'),
                      sp=Sum('spend')))
    rev, cm = float(agg['rev'] or 0), float(agg['cm'] or 0)
    be = round(cm / rev * 100, 1) if rev > 0 and cm > 0 else None
    return {'break_even_acos': be,
            'actual_acos': round(cost / sales * 100, 1) if sales else None,
            'contribution_profit': round(float(agg['gp']), 2) if agg['gp'] is not None else None,
            'profit_source': 'CampaignProfitDaily (advertised product mix)' if rev else 'unavailable'}


def _account_sums(mp, ad_product, start, end):
    """Hour-of-week sums for the whole marketplace + ad type, cached per window (one DB aggregate)."""
    key = (mp, ad_product, start, end)
    if key not in _PATTERN_CACHE:
        if len(_PATTERN_CACHE) > 32:
            _PATTERN_CACHE.clear()
        acc = defaultdict(lambda: [0.0, 0.0, 0])          # (d, h) -> cost, sales, clicks
        for r in ins.hourly_totals(mp, start, end, ad_products=[ad_product]):
            a = acc[(r['date'].weekday(), r['hour'])]
            a[0] += float(r['cost']); a[1] += float(r['sales']); a[2] += int(r['clicks'])
        _PATTERN_CACHE[key] = dict(acc)
    return _PATTERN_CACHE[key]


def account_pattern(mp, ad_product, start, end, own_rows=()):
    """ROAS index by weekday x hour and by hour for the rest of the account (own campaign subtracted)."""
    acc = {k: list(v) for k, v in _account_sums(mp, ad_product, start, end).items()}
    for r in own_rows:
        a = acc.get((r['date'].weekday(), r['hour']))
        if a:
            a[0] -= float(r['cost']); a[1] -= float(r['sales']); a[2] -= int(r['clicks'])
    cost = sum(max(0, a[0]) for a in acc.values()); sales = sum(max(0, a[1]) for a in acc.values())
    clicks = sum(max(0, a[2]) for a in acc.values())
    if clicks < ACCOUNT_MIN_TOTAL or cost <= 0 or sales <= 0:
        return None
    R = sales / cost
    hour = {}
    for h in range(24):
        c = sum(max(0, acc.get((d, h), [0, 0, 0])[0]) for d in range(7))
        s_ = sum(max(0, acc.get((d, h), [0, 0, 0])[1]) for d in range(7))
        k = sum(max(0, acc.get((d, h), [0, 0, 0])[2]) for d in range(7))
        hour[h] = (s_ / c) / R if k >= ACCOUNT_MIN_CLICKS and c > 0 else 1.0
    cell = [[((max(0, acc[(d, h)][1]) / acc[(d, h)][0]) / R
              if (d, h) in acc and acc[(d, h)][2] >= ACCOUNT_MIN_CLICKS and acc[(d, h)][0] > 0 else hour[h])
             for h in range(24)] for d in range(7)]
    return {'hour': hour, 'cell': cell, 'roas': round(R, 2), 'clicks': clicks,
            'scope': f'{mp.upper()} {ad_product.upper()}, other campaigns'}


def _bid_grid(rows, lo, hi, pattern=None):
    hours = ins.grid(rows, by_weekday=False)
    cells = ins.grid(rows, by_weekday=True)
    tot = ins.totals(rows)
    R = (tot['sales'] / tot['cost']) if tot['cost'] else 0
    cpc = tot['cpc'] or 0
    if R <= 0 or cpc <= 0:
        return None, {'reason': 'no sales or clicks in the window'}
    prior = PRIOR_CLICKS * cpc

    def mult(v):
        if not v or v['clicks'] < MIN_CLICKS:
            return None
        shrunk = (v['sales'] + prior * R) / (v['cost'] + prior)
        return (shrunk / R) ** DAMPING

    model = None
    if pattern:
        aov = tot['sales'] / tot['orders'] if tot['orders'] else tot['sales']
        w = max(ACCOUNT_PRIOR_ORDERS * aov / R, PRIOR_CLICKS * cpc)    # spend that would earn K orders

        def shrink(v, mean):
            v = v or {'sales': 0, 'cost': 0}
            return (v['sales'] + w * mean) / (v['cost'] + w)
        hour_roas = {h: shrink(hours.get((None, h)), R * pattern['hour'][h]) for h in range(24)}
        model = [[0.0] * 24 for _ in range(7)]
        for d in range(7):
            for h in range(24):
                mean = hour_roas[h] * pattern['cell'][d][h] / (pattern['hour'][h] or 1)
                v = cells.get((d, h))
                model[d][h] = shrink(v, mean) if v and v['clicks'] >= MIN_CLICKS else mean
        raw = [[(model[d][h] / R) ** DAMPING for h in range(24)] for d in range(7)]
        hod = {h: mult(hours.get((None, h))) for h in range(24)}
    else:
        hod = {h: mult(hours.get((None, h))) for h in range(24)}
        raw = [[(mult(cells.get((d, h))) or hod[h] or 1.0) for h in range(24)] for d in range(7)]
    # spend-neutral scaling
    cost = [[(cells.get((d, h)) or {}).get('cost', 0) for h in range(24)] for d in range(7)]
    tc = sum(map(sum, cost))
    wm = sum(cost[d][h] * raw[d][h] for d in range(7) for h in range(24))
    k = tc / wm if wm else 1.0
    g = [[min(hi, max(lo, _r(raw[d][h] * k))) for h in range(24)] for d in range(7)]
    moved = sum(1 for d in range(7) for h in range(24) if g[d][h] != 1.0)
    ev = {'campaign_roas': round(R, 2), 'scale': round(k, 3), 'cells_moved': moved,
          'hours_with_evidence': sum(1 for v in hod.values() if v is not None)}
    if model:
        ev['_model'] = model                    # popped by recommend(): ROAS estimate per cell
    if pattern:
        ev['pattern'] = {'scope': pattern['scope'], 'roas': pattern['roas'], 'clicks': pattern['clicks'],
                         'hour_index': [round(pattern['hour'][h], 2) for h in range(24)]}
    return g, ev


def _pause_grid(rows):
    hours = ins.grid(rows, by_weekday=False)
    tc = sum(v['cost'] for v in hours.values()) or 1
    dead = [h for h in range(24) if (v := hours.get((None, h))) and v['clicks'] >= MIN_CLICKS
            and v['orders'] == 0 and v['cost'] / tc >= 0.02]
    return [[h in dead for h in range(24)] for _ in range(7)], dead


def _topup(mp, rows, budget, target_roas):
    """Days the campaign spent its budget and stopped early; what the missed hours earn elsewhere."""
    if not budget:
        return None, {'reason': 'no budget known'}
    by_day = defaultdict(lambda: defaultdict(lambda: {'cost': 0.0, 'sales': 0.0}))
    for r in rows:
        c = by_day[r['date']][r['hour']]
        c['cost'] += float(r['cost']); c['sales'] += float(r['sales'])
    capped, last_hours, uncapped = 0, [], []
    for d, hrs in by_day.items():
        spend = sum(v['cost'] for v in hrs.values())
        last = max((h for h, v in hrs.items() if v['cost'] > 0), default=None)
        if spend >= 0.95 * float(budget) and last is not None and last < 22:
            capped += 1; last_hours.append(last)
        else:
            uncapped.append(hrs)
    days = len(by_day)
    if not days or capped / days < 0.3 or not uncapped:
        return None, {'capped_days': capped, 'days': days}
    from_h = int(median(last_hours))
    cost = sum(v['cost'] for hrs in uncapped for h, v in hrs.items() if h > from_h)
    sales = sum(v['sales'] for hrs in uncapped for h, v in hrs.items() if h > from_h)
    roas = sales / cost if cost else 0
    if roas < target_roas:
        return None, {'capped_days': capped, 'days': days, 'missed_hours_roas': round(roas, 2),
                      'reason': 'missed hours earn below target'}
    amount = min(float(budget) * 0.5, cost / len(uncapped))
    amount = round(amount, 2)
    plan = [{'from_hour': max(0, from_h - 1), 'amount': amount} for _ in range(7)]
    return plan, {'capped_days': capped, 'days': days, 'median_cap_hour': from_h,
                  'missed_hours_roas': round(roas, 2), 'amount': amount}


def _placement_grid(mp, campaign, start, end):
    if campaign is None or campaign.ad_product not in ('sp', 'sb'):
        return None, {}
    rows = list(ins.hourly_rows(mp, start, end, campaign_ids=[campaign.campaign_id], by_placement=True))
    g = ins.grid(rows, by_weekday=False, key='placement')
    tot = ins.totals(rows)
    R = (tot['sales'] / tot['cost']) if tot['cost'] else 0
    if not R:
        return None, {'reason': 'no placement data'}
    cur = {'top': campaign.placement_top or 0, 'rest': campaign.placement_rest or 0,
           'product': campaign.placement_product or 0}
    out, moved = {}, 0
    for p in ('top', 'rest', 'product'):
        row = []
        for h in range(24):
            v = g.get((p, None, h))
            if v and v['clicks'] >= MIN_CLICKS and v['roas'] is not None:
                ratio = (v['roas'] / R) ** DAMPING
                new = int(round(((1 + cur[p] / 100) * ratio - 1) * 100 / 5) * 5)
                new = max(0, min(900, new)); moved += new != cur[p]
            else:
                new = cur[p]
            row.append(new)
        out[p] = [list(row) for _ in range(7)]
    return (out if moved else None), {'cells_moved': moved, 'current': cur}


def recommend(mp: str, campaign_id: str, days: int = 56, today: date | None = None,
              min_multiplier=0.5, max_multiplier=1.5, target_acos=None, use_pattern=True) -> dict:
    from .models import AdsCampaign
    start, end = ins.window(days, today)
    rows = list(ins.hourly_rows(mp, start, end, campaign_ids=[campaign_id]))
    tot = ins.totals(rows)
    c = AdsCampaign.objects.filter(marketplace=mp, campaign_id=campaign_id).first()
    pm = profit_metrics(mp, campaign_id, start, end, tot['cost'], tot['sales'])
    tgt = float(target_acos) if target_acos else pm['break_even_acos']
    target_roas = 100 / tgt if tgt else (tot['roas'] or 0)
    warnings = []
    if tot['days'] < MIN_WINDOW_DAYS:
        warnings.append(f'Only {tot["days"]} days with activity; recommendations need {MIN_WINDOW_DAYS}+.')
    pattern = account_pattern(mp, c.ad_product, start, end, rows) if (use_pattern and c and rows) else None
    bid, bid_ev = _bid_grid(rows, float(min_multiplier), float(max_multiplier), pattern) if rows else (None, {'reason': 'no data'})
    pause, dead = _pause_grid(rows)
    topup, top_ev = _topup(mp, rows, c.budget if c else None, target_roas)
    plc, plc_ev = _placement_grid(mp, c, start, end)
    hours = ins.grid(rows, by_weekday=False)
    est = None
    model = bid_ev.pop('_model', None)
    if bid:
        # Expected impact: each cell's spend scales with its multiplier; the extra (or saved) spend earns
        # the cell's estimated ROAS - the model's when the account pattern is used, else its past ROAS.
        cells = ins.grid(rows, by_weekday=True)
        new_cost, new_sales = tot['cost'], tot['sales']
        for (d, h), v in cells.items():
            m = bid[d][h]
            roas = model[d][h] if model else ((v['sales'] / v['cost']) if v['cost'] else 0)
            new_cost += v['cost'] * (m - 1)
            new_sales += v['cost'] * (m - 1) * roas
        wk = tot['days'] / 7 or 1
        est = {'weekly_spend_before': round(tot['cost'] / wk, 2), 'weekly_spend_after': round(new_cost / wk, 2),
               'weekly_sales_before': round(tot['sales'] / wk, 2), 'weekly_sales_after': round(new_sales / wk, 2),
               'assumption': 'Extra or saved spend in each hour earns that hour’s estimated ROAS; real response is usually smaller.'}
    return {
        'window': {'start': start.isoformat(), 'end': end.isoformat(), 'days_with_data': tot['days']},
        'totals': tot, 'profit': {**pm, 'target_acos': tgt}, 'warnings': warnings,
        'bid_grid': bid, 'bid_evidence': bid_ev,
        'pause_grid': pause if dead else None, 'pause_hours': dead,
        'topup_plan': topup, 'topup_evidence': top_ev,
        'placement_grid': plc, 'placement_evidence': plc_ev,
        'expected': est,
        'hour_cells': {h: hours.get((None, h)) for h in range(24)},
    }


def save_recommendation(mp: str, campaign_id: str, rec: dict):
    """Store as a 'recommended' schedule, superseding the previous recommendation only."""
    from .conflicts import check
    from .models import AdsCampaign, DaypartSchedule
    c = AdsCampaign.objects.filter(marketplace=mp, campaign_id=campaign_id).first()
    if c is None or not rec['bid_grid'] and not rec['pause_grid'] and not rec['topup_plan']:
        return None
    DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id, status='recommended').update(status='superseded')
    last = DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id).order_by('-version').first()
    s = DaypartSchedule(
        marketplace=mp, ad_product=c.ad_product, campaign_id=campaign_id, status='recommended',
        version=(last.version + 1) if last else 1, created_by='engine',
        use_bids=bool(rec['bid_grid']), bid_grid=rec['bid_grid'] or [[1.0] * 24 for _ in range(7)],
        use_pause=False, pause_grid=rec['pause_grid'] or [],
        use_budget=False, topup_plan=rec['topup_plan'] or [],
        use_placement=False, placement_grid=rec['placement_grid'] or {},
        evidence={k: v for k, v in rec.items() if k not in ('bid_grid', 'pause_grid', 'placement_grid', 'topup_plan')})
    s.conflicts = check(s)
    s.save()
    return s

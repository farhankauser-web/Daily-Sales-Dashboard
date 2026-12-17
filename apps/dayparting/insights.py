"""
Hourly performance for dayparting — real hourly data only.

Sources, per (marketplace, local date):
  * AMS v2 (AmsV2CampaignHourly) — every marketplace; complete from
    settings.AMS_V2_HOURLY_FROM, 94-98% complete for the backfill before it.
  * AMS v1 (PPCCampaignHourlySnapshot source 'ams'/'manual') — history before
    v2 was complete. Used for a date only when its spend reconciles with the
    daily campaign report (trusted_v1_days); otherwise v2 is used.
Placement splits exist in v2 only.

Nothing here estimates an hour from a daily total. An hour with few clicks is
reported with low confidence, never hidden or smoothed.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Sum

METRICS = ('impressions', 'clicks', 'cost', 'sales', 'purchases', 'units')
CONFIDENCE = ((100, 'high'), (30, 'medium'), (0, 'low'))     # clicks in the cell


def mp_tz(mp: str) -> ZoneInfo:
    return ZoneInfo(settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE))


def v2_complete_from() -> date:
    return date.fromisoformat(getattr(settings, 'AMS_V2_HOURLY_FROM', '2026-12-09'))


def window(days: int, today: date | None = None, lag: int = 3) -> tuple[date, date]:
    """Last `days` days ending `lag` days ago (recent orders are still being attributed)."""
    end = (today or date.today()) - timedelta(days=lag)
    return end - timedelta(days=days - 1), end


V1_TOLERANCE = 0.05       # v1 day used only if its spend is within 5% of the daily report


def trusted_v1_days(mp, start, end) -> set:
    """
    Dates before the cutover where the v1 hourly stream can be trusted: spend > 0 and within
    V1_TOLERANCE of the daily campaign report (SP+SB+SD). Every other date falls through to v2.
    Catches v1 days that summed duplicate deliveries (USA 21 Oct 2026: 3.4x spend) and days
    where v1 left zero-spend placeholder rows (UK/AE/SA Jul-Nov 2026) that hid v2's data.
    """
    from apps.dashboard.models import PPCCampaignHourlySnapshot as H, PPCCampaignSnapshot as D
    cut = v2_complete_from()
    if start >= cut:
        return set()
    last = min(cut - timedelta(days=1), end)
    v1 = {r['date']: float(r['c'] or 0) for r in H.objects.filter(
        marketplace=mp, source__in=['ams', 'manual'], date__gte=start, date__lte=last)
        .values('date').annotate(c=Sum('spend'))}
    if not v1:
        return set()
    daily = {r['date']: float(r['c'] or 0) for r in D.objects.filter(
        marketplace=mp, date__in=list(v1), campaign_type__in=['sp', 'sb', 'sd'])
        .values('date').annotate(c=Sum('spend'))}
    ok = set()
    for d, c in v1.items():
        ref = daily.get(d)
        if c > 0 and (not ref or abs(c / ref - 1) <= V1_TOLERANCE):
            ok.add(d)
    return ok


MAX_RANGE_DAYS = 400
BUDGET_OUT_DAYS = 14


def parse_range(start_s, end_s, today: date | None = None) -> tuple[date, date] | None:
    """A custom date range from the page, or None when absent/invalid (the page falls back to presets)."""
    try:
        start, end = date.fromisoformat(start_s or ''), date.fromisoformat(end_s or '')
    except ValueError:
        return None
    today = today or date.today()
    end = min(end, today)
    if start > end or (end - start).days + 1 > MAX_RANGE_DAYS:
        return None
    return start, end


def recent_budget_window(today: date | None = None) -> tuple[date, date]:
    """Budget polls only exist from when Pulse started polling: always the last 14 days up to today."""
    today = today or date.today()
    return today - timedelta(days=BUDGET_OUT_DAYS - 1), today


def earliest_hourly(mp) -> date | None:
    from apps.dashboard.models import AmsV2CampaignHourly, PPCCampaignHourlySnapshot as H
    from django.db.models import Min
    a = H.objects.filter(marketplace=mp, source__in=['ams', 'manual']).aggregate(d=Min('date'))['d']
    b = AmsV2CampaignHourly.objects.filter(marketplace=mp).aggregate(d=Min('date'))['d']
    return min([d for d in (a, b) if d], default=None)


def hourly_totals(mp, start, end, ad_products=None):
    """Like hourly_rows but summed over campaigns in the database: {date, hour, metrics}. For account patterns."""
    from apps.dashboard.models import AmsV2CampaignHourly, PPCCampaignHourlySnapshot as H
    v1_days = set()
    trusted = trusted_v1_days(mp, start, end)
    if trusted:
        q = H.objects.filter(marketplace=mp, date__in=trusted, source__in=['ams', 'manual'])
        if ad_products:
            q = q.filter(campaign_type__in=ad_products)
        for r in (q.values('date', 'hour')
                  .annotate(cost=Sum('spend'), impressions=Sum('impressions'), clicks=Sum('clicks'),
                            sales=Sum('sales_7d'), purchases=Sum('orders_7d'), units=Sum('units_7d'))):
            yield {'date': r['date'], 'hour': r['hour'], **{m: r[m] or 0 for m in METRICS}}
    q = AmsV2CampaignHourly.objects.filter(marketplace=mp, date__gte=start, date__lte=end)
    if trusted:
        q = q.exclude(date__in=trusted)
    if ad_products:
        q = q.filter(ad_product__in=ad_products)
    for r in q.values('date', 'hour').annotate(**{m: Sum(m) for m in METRICS}):
        yield {**r, **{m: r[m] or 0 for m in METRICS}}


def hourly_rows(mp, start, end, campaign_ids=None, ad_products=None, by_placement=False):
    """Yield dicts {date, hour, campaign_id, ad_product, placement?, metrics...}."""
    from apps.dashboard.models import AmsV2CampaignHourly, PPCCampaignHourlySnapshot as H
    cut = v2_complete_from()
    if by_placement:            # placement splits are only complete in v2 from the cutover
        start = max(start, cut)
    v1_days = set()                     # dates this query actually took from v1 (per campaign filter)
    trusted = trusted_v1_days(mp, start, end) if not by_placement else set()
    if trusted:
        q = H.objects.filter(marketplace=mp, date__in=trusted, source__in=['ams', 'manual'])
        if campaign_ids:
            q = q.filter(campaign_id__in=campaign_ids)
        if ad_products:
            q = q.filter(campaign_type__in=ad_products)
        for r in (q.values('date', 'hour', 'campaign_id', 'campaign_type')
                  .annotate(cost=Sum('spend'), impressions=Sum('impressions'), clicks=Sum('clicks'),
                            sales=Sum('sales_7d'), purchases=Sum('orders_7d'), units=Sum('units_7d'))):
            v1_days.add(r['date'])
            yield {'date': r['date'], 'hour': r['hour'], 'campaign_id': r['campaign_id'],
                   'ad_product': r['campaign_type'], 'placement': '',
                   **{m: r[m] or 0 for m in METRICS}}
    q = AmsV2CampaignHourly.objects.filter(marketplace=mp, date__gte=start, date__lte=end)
    if v1_days:
        q = q.exclude(date__in=v1_days)
    if campaign_ids:
        q = q.filter(campaign_id__in=campaign_ids)
    if ad_products:
        q = q.filter(ad_product__in=ad_products)
    keys = ['date', 'hour', 'campaign_id', 'ad_product'] + (['placement'] if by_placement else [])
    for r in q.values(*keys).annotate(**{m: Sum(m) for m in METRICS}):
        r.setdefault('placement', '')
        yield {**r, **{m: r[m] or 0 for m in METRICS}}


def _derive(c: dict) -> dict:
    cost, sales = float(c['cost']), float(c['sales'])
    clicks, imp, orders = int(c['clicks']), int(c['impressions']), int(c['purchases'])
    conf = next(lbl for lim, lbl in CONFIDENCE if clicks >= lim)
    return {'cost': round(cost, 2), 'sales': round(sales, 2), 'clicks': clicks, 'impressions': imp,
            'orders': orders, 'units': int(c['units']),
            'acos': round(cost / sales * 100, 1) if sales else None,
            'roas': round(sales / cost, 2) if cost else None,
            'cvr': round(orders / clicks * 100, 1) if clicks else None,
            'cpc': round(cost / clicks, 2) if clicks else None,
            'ctr': round(clicks / imp * 100, 2) if imp else None,
            'confidence': conf}


def grid(rows, by_weekday=True, key=None) -> dict:
    """{(weekday 0=Mon, hour) or (None, hour): derived metrics}, optionally per extra key."""
    acc = defaultdict(lambda: {m: 0 for m in METRICS})
    for r in rows:
        k = (r['date'].weekday() if by_weekday else None, r['hour'])
        if key:
            k = (r[key],) + k
        a = acc[k]
        for m in METRICS:
            a[m] += r[m]
    return {k: _derive(v) for k, v in acc.items()}


def totals(rows) -> dict:
    a = {m: 0 for m in METRICS}
    days = set()
    for r in rows:
        days.add(r['date'])
        for m in METRICS:
            a[m] += r[m]
    out = _derive(a)
    out['days'] = len(days)
    return out


def total_sales_by_hour(mp, start, end) -> dict:
    """All-channel sales by local hour (orders report) for TACoS by hour."""
    from apps.dashboard.models import HourlyMetricSnapshot
    out = {}
    for r in (HourlyMetricSnapshot.objects.filter(marketplace=mp, date__gte=start, date__lte=end)
              .values('hour').annotate(rev=Sum('revenue'), n=Sum('orders'))):
        out[r['hour']] = {'revenue': float(r['rev'] or 0), 'orders': int(r['n'] or 0)}
    return out


def budget_out(mp, start, end, campaign_ids=None) -> dict:
    """
    Per campaign: the local hour budget usage first reached 100% on each day,
    from Pulse's budget-usage polls. Returns
    {campaign_id: {'days_observed', 'days_out', 'median_out_hour', 'out_hours': {date: hour}}}.
    """
    from .models import AdsBudgetUsage
    tz = mp_tz(mp)
    q = AdsBudgetUsage.objects.filter(
        marketplace=mp, observed_at__gte=datetime.combine(start, datetime.min.time(), tz),
        observed_at__lt=datetime.combine(end + timedelta(days=1), datetime.min.time(), tz))
    if campaign_ids:
        q = q.filter(campaign_id__in=campaign_ids)
    seen = defaultdict(set)
    first_out = defaultdict(dict)
    for cid, t, pct in q.order_by('observed_at').values_list('campaign_id', 'observed_at', 'usage_pct'):
        loc = t.astimezone(tz)
        d = loc.date()
        seen[cid].add(d)
        if pct >= Decimal('100') and d not in first_out[cid]:
            first_out[cid][d] = loc.hour
    out = {}
    for cid, days in seen.items():
        hrs = list(first_out[cid].values())
        out[cid] = {'days_observed': len(days), 'days_out': len(hrs),
                    'median_out_hour': int(median(hrs)) if hrs else None,
                    'out_hours': first_out[cid]}
    return out


def campaign_table(mp, start, end, ad_products=None) -> list[dict]:
    """One row per campaign with spend in the window: totals, best/worst hours, budget-out."""
    from .models import AdsCampaign
    rows = list(hourly_rows(mp, start, end, ad_products=ad_products))
    by_c = defaultdict(list)
    for r in rows:
        by_c[r['campaign_id']].append(r)
    info = {c.campaign_id: c for c in AdsCampaign.objects.filter(marketplace=mp, campaign_id__in=list(by_c))}
    bo = budget_out(mp, *recent_budget_window(), list(by_c))
    out = []
    for cid, rs in by_c.items():
        t = totals(rs)
        if not t['cost']:
            continue
        hours = grid(rs, by_weekday=False)
        ranked = sorted(((h, v) for (_, h), v in hours.items()
                         if v['confidence'] != 'low' and v['roas'] is not None),
                        key=lambda x: x[1]['roas'], reverse=True)
        c = info.get(cid)
        b = bo.get(cid, {})
        out.append({
            'campaign_id': cid, 'ad_product': rs[0]['ad_product'],
            'name': c.name if c else '', 'state': c.state if c else '',
            'budget': float(c.budget) if c and c.budget is not None else None,
            'strategy': c.bidding_strategy if c else '',
            **t,
            'best_hours': [h for h, _ in ranked[:3]], 'worst_hours': [h for h, _ in ranked[-3:]][::-1],
            'budget_out_days': b.get('days_out'), 'budget_days_observed': b.get('days_observed'),
            'budget_out_hour': b.get('median_out_hour'),
        })
    out.sort(key=lambda r: -r['cost'])
    return out

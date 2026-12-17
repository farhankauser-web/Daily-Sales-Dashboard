"""
Daily ad totals → DailyMetric (ppc_spend, ppc_sales, impressions, clicks, ACoS,
ROAS, TACoS, GM = CM − ad spend). Shared by backfill_ppc and reconcile_daily_ppc
so both write a day the same way.

Why `fill_from_snapshots` exists: UK, UAE and KSA share one Ads account and its
report quota. When the Sponsored Brands (or Display) report hit 429, backfill_ppc
skipped it and then rewrote seven days of DailyMetric from SP (+SD) alone, wiping
SB spend that earlier runs had stored (UAE 15 Dec: 1,191 written vs 1,731 real).
A type that could not be fetched now keeps its existing per-campaign snapshot
rows instead of counting as zero.
"""
from __future__ import annotations

from decimal import Decimal

TYPES = ('sp', 'sb', 'sd')


def blank():
    return {'spend': Decimal('0'), 'impressions': 0, 'clicks': 0, 'sales': Decimal('0'), 'orders': 0}


def fill_from_snapshots(marketplace, by_date: dict, types) -> int:
    """Add stored PPCCampaignSnapshot totals for `types` into by_date (mutates). Returns dates touched."""
    from django.db.models import Sum
    from apps.dashboard.models import PPCCampaignSnapshot
    if not by_date or not types:
        return 0
    n = 0
    for r in (PPCCampaignSnapshot.objects.filter(marketplace=marketplace, date__in=list(by_date),
                                                 campaign_type__in=list(types))
              .values('date').annotate(s=Sum('spend'), v=Sum('sales_7d'), i=Sum('impressions'), c=Sum('clicks'),
                                       o=Sum('orders_7d'))):
        a = by_date[r['date']]
        a['spend'] += r['s'] or 0
        a['sales'] += r['v'] or 0
        a['impressions'] += int(r['i'] or 0)
        a['clicks'] += int(r['c'] or 0)
        a['orders'] += int(r['o'] or 0)
        n += 1
    return n


def from_snapshots(marketplace, dates) -> dict:
    """by_date built entirely from stored SP/SB/SD campaign snapshots (Full-Funnel added on write)."""
    by_date = {d: blank() for d in dates}
    fill_from_snapshots(marketplace, by_date, TYPES)
    return by_date


def patch_daily_metrics(marketplace, by_date: dict, dry_run: bool = False) -> list[dict]:
    """Write ad totals per day into DailyMetric. Returns [{date, old, new}] for days that changed."""
    from django.conf import settings
    from apps.dashboard.models import DailyMetric
    if getattr(settings, 'AMS_V2_FULL_FUNNEL', False) and by_date:
        # Full-Funnel is not in v3 reports; its cost arrives via AMS v2 (see ams_v2.apply_full_funnel).
        from apps.dashboard.ams_v2 import full_funnel_totals
        for d, ff in full_funnel_totals(marketplace, by_date.keys()).items():
            a = by_date[d]
            a['spend'] += Decimal(str(ff['spend']))
            a['sales'] += Decimal(str(ff['sales']))
            a['impressions'] += int(ff['impressions'])
            a['clicks'] += int(ff['clicks'])
    changes = []
    for d, agg in sorted(by_date.items()):
        dm = DailyMetric.objects.filter(marketplace=marketplace, date=d).first()
        if dm is None:
            continue
        spend, sales = agg['spend'], agg['sales']
        if abs(spend - (dm.ppc_spend or 0)) >= Decimal('0.01') or abs(sales - (dm.ppc_sales or 0)) >= Decimal('0.01'):
            changes.append({'date': d, 'old': float(dm.ppc_spend or 0), 'new': float(spend)})
        if dry_run:
            continue
        cm, rev = float(dm.contribution_margin or 0), float(dm.revenue or 0)
        gm = cm - float(spend)
        rev_dec = Decimal(str(rev))
        DailyMetric.objects.filter(pk=dm.pk).update(
            ppc_spend=spend, ppc_sales=sales, ppc_impressions=agg['impressions'], ppc_clicks=agg['clicks'],
            tacos=(spend / rev_dec) if (spend and rev_dec) else Decimal('0'),
            acos=spend / sales if sales else Decimal('0'), roas=sales / spend if spend else Decimal('0'),
            gross_margin=Decimal(str(round(gm, 2))), gm_pct=Decimal(str(gm / rev if rev else 0)))
    return changes

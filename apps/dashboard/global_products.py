"""
Global view, product-line section: every allowed country's sales per product
line, money in USD at each day's ECB rate.

A product line is product type + pack size, read from the catalog title
("Bath Towel - 4 Pack - White" → Bath Towel · 4 Pack) — the same grouping as
the per-country Product Line Analysis. Lines group under their product type.

Sources (database only, no live Amazon calls):
  • DailySkuSnapshot     units, revenue, contribution margin per SKU per day
  • PPCProductSnapshot   Sponsored Products spend per advertised SKU/ASIN,
                         scaled up to the SP campaign total (the product
                         report only carries part of the spend)
  • PPCCampaignSnapshot  Sponsored Brands / Display spend, assigned to a line
                         by the campaign-name prefix (CampaignPrefixMap)
Ad spend that cannot be tied to a line is reported as "unattributed" so the
lines plus that figure add up to the total PPC.
"""
from __future__ import annotations

import re
from collections import defaultdict

from apps.core.fx import RateBook
from apps.core.markets import MARKETPLACES

from .global_view import (GROUP_CODES, _pct, global_marketplaces, group_of,
                          windows_for)

UNMAPPED = ('__unmapped__', '')


def split_title(title: str):
    parts = [p.strip() for p in (title or '').split(' - ') if p.strip()]
    return (parts[0] if parts else 'Other'), (parts[1] if len(parts) > 1 else '—')


def line_key(pt: str, pack: str):
    """Case- and wording-tolerant key: 'Bath Towel'/'4 Pack' == 'bath towel'/'4PK'."""
    digits = re.search(r'\d+', str(pack or ''))
    return ((pt or '').strip().lower(),
            digits.group(0) if digits else str(pack or '').strip().lower())


class _Catalog:
    """SKU/ASIN → product line, preferring the marketplace's own listing."""

    def __init__(self, mps):
        from .models import Product
        self.by_mp_sku, self.by_sku, self.by_asin = {}, {}, {}
        self.names = {}
        for mp, sku, asin, title in (Product.objects
                                     .values_list('marketplace', 'sku', 'asin', 'title')):
            pt, pack = split_title(title)
            k = line_key(pt, pack)
            self.names.setdefault(k, (pt, pack))
            if sku:
                self.by_mp_sku[(mp, sku.upper())] = k
                self.by_sku.setdefault(sku.upper(), k)
            if asin:
                self.by_asin.setdefault(asin.upper(), k)

    def line(self, mp, sku, asin=''):
        s, a = (sku or '').upper(), (asin or '').upper()
        return (self.by_mp_sku.get((mp, s)) or self.by_sku.get(s)
                or (self.by_asin.get(a) if a else None))


def _blank():
    return {'units': 0, 'revenue_usd': 0.0, 'revenue_net_usd': 0.0, 'ppc_usd': 0.0,
            'cm_usd': 0.0, 'skus': set(), 'mps': set(),
            'rev_by_group': defaultdict(float), 'units_by_group': defaultdict(int),
            'net_by_group': defaultdict(float), 'ppc_by_group': defaultdict(float),
            'cm_by_group': defaultdict(float)}


def build_global_products(allowed, rng='today', *, historical=False, start=None,
                          end=None, show_financials=True) -> dict:
    from django.db.models import Sum

    from .models import (DailyMetric, DailySkuSnapshot, PPCCampaignSnapshot,
                         PPCProductSnapshot)
    from .prefix_map import get_prefix_map
    from .sync import net_factor

    mps = global_marketplaces(allowed)
    if not mps:
        return {'lines': [], 'types': [], 'warnings': []}
    windows = windows_for(mps, rng, historical=historical, start=start, end=end)
    lo = min(w[0] for w in windows.values())
    hi = max(w[1] for w in windows.values())
    book = RateBook({MARKETPLACES[m][2] for m in mps}, lo, hi)
    cat = _Catalog(mps)
    prefix = {p: line_key(*v) for p, v in get_prefix_map().items()}

    def usd(mp, d):
        r = book.rate(MARKETPLACES[mp][2], d)
        return r.rate if r else None

    def inside(mp, d):
        s, e = windows[mp]
        return s <= d <= e

    lines = defaultdict(_blank)
    unmapped_skus = set()

    # ── Sales per SKU per day ───────────────────────────────────────────────
    nf = {m: net_factor(m) for m in mps}
    rows = (DailySkuSnapshot.objects
            .filter(marketplace__in=mps, date__gte=lo, date__lte=hi)
            .values_list('marketplace', 'date', 'sku', 'asin', 'qty', 'revenue', 'cm')
            .iterator(chunk_size=5000))
    for mp, d, sku, asin, qty, rev, cm in rows:
        if not inside(mp, d):
            continue
        k = cat.line(mp, sku, asin)
        if k is None:
            k = UNMAPPED
            unmapped_skus.add(sku)
        L = lines[k]
        g = group_of(mp)
        L['units'] += qty or 0
        L['units_by_group'][g] += qty or 0
        L['skus'].add(sku)
        L['mps'].add(mp)
        k_usd = usd(mp, d)
        if k_usd is None:
            continue
        rev_usd = float(rev or 0) * k_usd
        L['revenue_usd'] += rev_usd
        L['revenue_net_usd'] += rev_usd * nf[mp]
        L['cm_usd'] += float(cm or 0) * k_usd
        L['rev_by_group'][g] += rev_usd
        L['net_by_group'][g] += rev_usd * nf[mp]
        L['cm_by_group'][g] += float(cm or 0) * k_usd

    # ── PPC: SP by advertised SKU/ASIN, scaled to the SP campaign total ────
    ppc_total = 0.0
    unattributed = 0.0
    for mp in mps:
        mp_lines = defaultdict(float)     # this marketplace's PPC per line, USD
        s, e = windows[mp]
        flt = dict(marketplace=mp, date__gte=s, date__lte=e)
        sp_camp = {r['date']: float(r['t'] or 0) for r in
                   PPCCampaignSnapshot.objects.filter(campaign_type='sp', **flt)
                   .values('date').annotate(t=Sum('spend'))}
        prod = list(PPCProductSnapshot.objects.filter(campaign_type='sp', **flt)
                    .values_list('date', 'sku', 'asin', 'spend'))
        prod_total = sum(float(x[3] or 0) for x in prod)
        camp_total = sum(sp_camp.values())
        scale = camp_total / prod_total if prod_total and camp_total > prod_total else 1.0
        for d, sku, asin, spend in prod:
            k_usd = usd(mp, d)
            if k_usd is None:
                continue
            k = cat.line(mp, sku, asin)
            if k is None:
                continue
            mp_lines[k] += float(spend or 0) * scale * k_usd
        for r in (PPCCampaignSnapshot.objects.filter(campaign_type__in=['sb', 'sd'], **flt)
                  .values('date', 'campaign_name').annotate(t=Sum('spend'))):
            k = prefix.get((r['campaign_name'] or '').split('-')[0].strip().upper())
            k_usd = usd(mp, r['date'])
            if k is None or k_usd is None:
                continue
            mp_lines[k] += float(r['t'] or 0) * k_usd
        mp_total = 0.0
        for d, spend in (DailyMetric.objects.filter(**flt)
                         .values_list('date', 'ppc_spend')):
            k_usd = usd(mp, d)
            if k_usd is not None:
                mp_total += float(spend or 0) * k_usd
        # The ad reports and the day's PPC total come from different Amazon
        # reports and can disagree slightly. The day total is what the KPI
        # tiles show, so lines are scaled down if they add up to more, and
        # any shortfall is "unattributed" — the table always reconciles.
        attributed = sum(mp_lines.values())
        fit = mp_total / attributed if attributed > mp_total > 0 else 1.0
        for k, v in mp_lines.items():
            lines[k]['ppc_usd'] += v * fit
            lines[k]['ppc_by_group'][group_of(mp)] += v * fit
        ppc_total += mp_total
        unattributed += max(0.0, mp_total - attributed)

    # ── Shape ───────────────────────────────────────────────────────────────
    tot_rev = sum(L['revenue_usd'] for L in lines.values())
    tot_units = sum(L['units'] for L in lines.values())

    def finish(L, name, ptype, pack, key):
        rev_net = L['revenue_net_usd']
        out = {
            'key': key, 'name': name, 'product_type': ptype, 'pack': pack,
            'units': L['units'], 'revenue_usd': round(L['revenue_usd'], 2),
            'revenue_net_usd': round(rev_net, 2), 'ppc_usd': round(L['ppc_usd'], 2),
            'asp_usd': round(L['revenue_usd'] / L['units'], 2) if L['units'] else None,
            'tacos': _pct(L['ppc_usd'], rev_net),
            'share_revenue': _pct(L['revenue_usd'], tot_rev),
            'share_units': _pct(L['units'], tot_units),
            'skus': len(L['skus']), 'marketplaces': sorted(L['mps'], key=list(MARKETPLACES).index),
            'rev_by_group': {g: round(L['rev_by_group'].get(g, 0.0), 2) for g in GROUP_CODES},
            'units_by_group': {g: L['units_by_group'].get(g, 0) for g in GROUP_CODES},
            # Per region: the same line's ratios, each on that region's own
            # revenue ex-VAT, so a small region with a better margin shows it.
            'tacos_by_group': {g: _pct(L['ppc_by_group'].get(g, 0.0), L['net_by_group'].get(g, 0.0))
                               for g in GROUP_CODES},
        }
        if show_financials:
            gm = L['cm_usd'] - L['ppc_usd']
            out.update(cm_usd=round(L['cm_usd'], 2), cm_pct=_pct(L['cm_usd'], rev_net),
                       gm_usd=round(gm, 2), gm_pct=_pct(gm, rev_net),
                       gm_per_unit_usd=round(gm / L['units'], 2) if L['units'] else None)
            gm_g = {g: L['cm_by_group'].get(g, 0.0) - L['ppc_by_group'].get(g, 0.0)
                    for g in GROUP_CODES}
            out['gm_usd_by_group'] = {g: round(v, 2) for g, v in gm_g.items()}
            out['gm_pct_by_group'] = {g: _pct(gm_g[g], L['net_by_group'].get(g, 0.0))
                                      for g in GROUP_CODES}
        else:
            out.update(cm_usd=None, cm_pct=None, gm_usd=None, gm_pct=None,
                       gm_per_unit_usd=None)
        return out

    out_lines, by_type = [], defaultdict(_blank)
    for k, L in lines.items():
        if k == UNMAPPED:
            continue
        if not L['units'] and not L['revenue_usd'] and not L['ppc_usd']:
            continue
        pt, pack = cat.names.get(k, (k[0].title(), k[1]))
        name = f'{pt} · {pack}' if pack != '—' else pt
        out_lines.append(finish(L, name, pt, pack, '|'.join(k)))
        T = by_type[pt]
        for f in ('units', 'revenue_usd', 'revenue_net_usd', 'ppc_usd', 'cm_usd'):
            T[f] += L[f]
        T['skus'] |= L['skus']
        T['mps'] |= L['mps']
        for g, v in L['rev_by_group'].items():
            T['rev_by_group'][g] += v
        for g, v in L['units_by_group'].items():
            T['units_by_group'][g] += v
        for f in ('net_by_group', 'ppc_by_group', 'cm_by_group'):
            for g, v in L[f].items():
                T[f][g] += v
    out_lines.sort(key=lambda x: -x['revenue_usd'])
    types = sorted((finish(T, pt, pt, '', pt) for pt, T in by_type.items()),
                   key=lambda x: -x['revenue_usd'])
    for t in types:
        t['lines'] = [x['key'] for x in out_lines if x['product_type'] == t['product_type']]

    unmapped = None
    if UNMAPPED in lines:
        U = lines[UNMAPPED]
        unmapped = finish(U, 'SKUs not in the catalog', '', '', 'unmapped')
        unmapped['sku_list'] = sorted(unmapped_skus)[:50]

    warnings = []
    if unmapped and unmapped['units']:
        warnings.append(f'{len(unmapped_skus)} SKU(s) are not in the catalog '
                        f'({unmapped["units"]} units) — shown as their own row.')
    return {
        'start': lo.isoformat(), 'end': hi.isoformat(),
        'lines': out_lines, 'types': types, 'unmapped': unmapped,
        'ppc_total_usd': round(ppc_total, 2),
        'ppc_unattributed_usd': round(unattributed, 2),
        'warnings': warnings, 'show_financials': show_financials,
    }

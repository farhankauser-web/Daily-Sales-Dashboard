"""
Command Center numbers: DailyMetric per marketplace-day, in the scope's
currency, with two corrections the raw table needs for recent days.

1. Ad spend / ad sales. DailyMetric.ppc_* is written by the PPC rollup a day
   late (on 17 Dec, USA 16 Dec showed $266 against $5,134 actually spent), so
   each marketplace-day takes the larger of DailyMetric and the campaign
   snapshots that sync_today_ppc refreshes every 30 minutes. Same rule the
   old widgets used (max of the two live sources).
2. Profit after ads is recomputed as contribution margin - that ad spend,
   because DailyMetric.gross_margin was stored with the late ad spend.

Ratios are recomputed from totals (never averaged across countries) and use
revenue ex-VAT, like the per-country dashboard and the Global view.
"""
from __future__ import annotations

import time
from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Sum

from apps.core.fx import RateBook
from apps.core.markets import MARKETPLACES

SUMS = ('revenue', 'revenue_net', 'units', 'orders', 'ppc', 'ppc_sales', 'cgs', 'amazon_fee', 'fba_fee', 'cm',
        'sessions', 'page_views', 'orders_with_traffic', 'units_with_traffic')
_CACHE: dict = {}
TTL = 60


def _snap_ppc(mps, start, end) -> dict:
    from apps.dashboard.models import PPCCampaignSnapshot as P
    out = {}
    for r in (P.objects.filter(marketplace__in=mps, date__gte=start, date__lte=end)
              .values('marketplace', 'date').annotate(s=Sum('spend'), v=Sum('sales_7d'))):
        out[(r['marketplace'], r['date'])] = (float(r['s'] or 0), float(r['v'] or 0))
    return out


def daily(mps, start, end, usd: bool) -> tuple[list[dict], list[str]]:
    """One dict per (marketplace, date) with money in USD (usd=True) or native currency."""
    key = (tuple(mps), start, end, usd)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1], hit[2]
    from apps.dashboard.models import DailyMetric
    book = RateBook({MARKETPLACES[m][2] for m in mps}, start, end) if usd else None
    snap = _snap_ppc(mps, start, end)
    rows, missing_fx = [], set()
    for r in (DailyMetric.objects.filter(marketplace__in=mps, date__gte=start, date__lte=end)
              .values('marketplace', 'date', 'revenue', 'revenue_net', 'units', 'orders', 'sessions', 'page_views',
                      'ppc_spend', 'ppc_sales', 'cgs', 'amazon_fee', 'fba_fee', 'contribution_margin')):
        m, d = r['marketplace'], r['date']
        k = 1.0
        if usd:
            fx = book.rate(MARKETPLACES[m][2], d)
            if fx is None:
                missing_fx.add(MARKETPLACES[m][2])
                continue
            k = fx.rate
        sp, ss = snap.get((m, d), (0.0, 0.0))
        ppc = max(float(r['ppc_spend'] or 0), sp)
        ppc_sales = max(float(r['ppc_sales'] or 0), ss)
        sess = int(r['sessions'] or 0)
        rows.append({
            'mp': m, 'date': d,
            'revenue': float(r['revenue'] or 0) * k,
            'revenue_net': float(r['revenue_net'] or r['revenue'] or 0) * k,
            'units': int(r['units'] or 0), 'orders': int(r['orders'] or 0),
            'ppc': ppc * k, 'ppc_sales': ppc_sales * k,
            'cgs': float(r['cgs'] or 0) * k, 'amazon_fee': float(r['amazon_fee'] or 0) * k,
            'fba_fee': float(r['fba_fee'] or 0) * k, 'cm': float(r['contribution_margin'] or 0) * k,
            'sessions': sess, 'page_views': int(r['page_views'] or 0),
            'orders_with_traffic': int(r['orders'] or 0) if sess else 0,
            'units_with_traffic': int(r['units'] or 0) if sess else 0,
        })
    warnings = [f'No {c}→USD rate stored: those days are left out of USD totals.' for c in sorted(missing_fx)]
    _CACHE[key] = (time.time(), rows, warnings)
    if len(_CACHE) > 200:
        _CACHE.clear()
    return rows, warnings


def _pct(a, b):
    return round(a / b * 100, 2) if b else None


def totals(rows) -> dict:
    t = {k: 0.0 for k in SUMS}
    days = set()
    for r in rows:
        days.add(r['date'])
        for k in SUMS:
            t[k] += r[k]
    t['days'] = len(days)
    t['gm'] = t['cm'] - t['ppc']                       # profit after ads
    t['tacos'] = _pct(t['ppc'], t['revenue_net'])
    t['acos'] = _pct(t['ppc'], t['ppc_sales'])
    t['roas'] = round(t['ppc_sales'] / t['ppc'], 2) if t['ppc'] else None
    t['cm_pct'] = _pct(t['cm'], t['revenue_net'])
    t['gm_pct'] = _pct(t['gm'], t['revenue_net'])
    t['aov'] = round(t['revenue'] / t['orders'], 2) if t['orders'] else None
    t['organic_sales'] = max(0.0, t['revenue'] - t['ppc_sales'])
    t['paid_share'] = _pct(min(t['ppc_sales'], t['revenue']), t['revenue'])
    t['cvr'] = _pct(t['units_with_traffic'], t['sessions'])     # unit session %, only days with traffic
    t['has_traffic'] = t['sessions'] > 0
    for k, v in list(t.items()):
        if isinstance(v, float):
            t[k] = round(v, 2)
    return t


def by_mp(rows) -> dict:
    g = defaultdict(list)
    for r in rows:
        g[r['mp']].append(r)
    return {m: totals(rs) for m, rs in g.items()}


def series(rows, start: date, end: date) -> dict:
    g = defaultdict(list)
    for r in rows:
        g[r['date']].append(r)
    dates, d = [], start
    while d <= end:
        dates.append(d)
        d += timedelta(days=1)
    tt = [totals(g.get(x, [])) for x in dates]
    return {'dates': [x.isoformat() for x in dates],
            **{k: [t[k] for t in tt] for k in ('revenue', 'units', 'ppc', 'cm', 'gm', 'tacos', 'ppc_sales', 'sessions')}}


def delta(cur, prev, kind='pct'):
    """Change for a badge: % for amounts, percentage points for ratios."""
    if cur is None or prev is None:
        return None
    if kind == 'pt':
        return round(cur - prev, 2)
    return round((cur - prev) / abs(prev) * 100, 1) if prev else None


def summary(scope) -> dict:
    rows, warn = daily(scope.mps, scope.start, scope.end, scope.usd)
    p_rows, _ = daily(scope.mps, *scope.prev, scope.usd)
    l_rows, _ = daily(scope.mps, *scope.ly, scope.usd)
    return {'current': totals(rows), 'previous': totals(p_rows), 'ly': totals(l_rows),
            'by_mp': by_mp(rows), 'by_mp_prev': by_mp(p_rows), 'by_mp_ly': by_mp(l_rows),
            'rows': rows, 'warnings': warn}

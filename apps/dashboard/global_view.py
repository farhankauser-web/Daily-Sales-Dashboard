"""
Global view: every marketplace a user may see, added up in USD.

Reads DailyMetric (one row per marketplace per day, refreshed hourly for
today) and converts each day's money at that day's ECB rate (apps.core.fx).
Units and orders are summed as-is. Ratios — TACoS, ACoS, CM%, GM% — are
recomputed from the USD totals, never averaged across countries, and divide
by revenue ex-VAT (VAT is owed to the tax office, not earned), the same base
the per-country dashboard uses.

Walmart is not included: it has no DailyMetric rows or PPC feed yet.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.core.fx import RateBook
from apps.core.markets import MARKETPLACES

# Chart series. Canada sells from US stock but is reported on its own, so it
# is its own series; the EU marketplaces share one stock pool and one series.
GROUPS = [
    ('usa', 'USA',    '🇺🇸'),
    ('ca',  'Canada', '🇨🇦'),
    ('uk',  'UK',     '🇬🇧'),
    ('eu',  'EU',     '🇪🇺'),
    ('ae',  'UAE',    '🇦🇪'),
    ('sa',  'KSA',    '🇸🇦'),
]
GROUP_CODES = [g[0] for g in GROUPS]

DASHBOARD_RANGES  = ('today', 'yesterday', 'mtd', '7d', '30d', 'custom')
HISTORICAL_RANGES = ('7d', '30d', '90d', 'ytd')

MONEY = ('revenue', 'revenue_net', 'ppc_spend', 'ppc_sales', 'cgs',
         'amazon_fee', 'fba_fee', 'contribution_margin')


def group_of(mp: str) -> str:
    return mp if mp in ('usa', 'ca') else MARKETPLACES[mp][3]


def global_marketplaces(allowed) -> list[str]:
    """The user's allowed marketplaces that Global can add up, in MARKETPLACES
    order (Walmart and anything not in the registry are left out)."""
    allowed = set(allowed)
    return [m for m in MARKETPLACES if m in allowed]


def local_today(mp: str) -> date:
    tz = settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE)
    return datetime.now(tz=ZoneInfo(tz)).date()


def resolve_window(rng: str, today: date, *, historical: bool = False,
                   start: date | None = None, end: date | None = None):
    """(start, end) inclusive for one marketplace whose local date is `today`.
    Dashboard ranges include today; historical ranges end yesterday, exactly
    like the per-country Historical page."""
    if historical:
        end_ = today - timedelta(days=1)
        if rng == 'ytd':
            return end_.replace(month=1, day=1), end_
        n = {'7d': 7, '30d': 30, '90d': 90}.get(rng, 30)
        return end_ - timedelta(days=n - 1), end_
    if rng == 'today':
        return today, today
    if rng == 'yesterday':
        d = today - timedelta(days=1)
        return d, d
    if rng == 'mtd':
        return today.replace(day=1), today
    if rng == '7d':
        return today - timedelta(days=6), today
    if rng == '30d':
        return today - timedelta(days=29), today
    if rng == 'custom' and start and end and start <= end:
        return start, end
    return today, today


def windows_for(mps, rng, *, historical=False, start=None, end=None) -> dict:
    """{marketplace: (start, end)} — each on its own local calendar."""
    if historical:
        t = date.today()
        return {m: resolve_window(rng, t, historical=True) for m in mps}
    return {m: resolve_window(rng, local_today(m), start=start, end=end) for m in mps}


def _pct(num, den):
    return round(num / den * 100, 2) if den else None


def _ratios(t: dict, show_financials: bool) -> dict:
    rev_net = t['revenue_net_usd']
    t['tacos'] = _pct(t['ppc_usd'], rev_net)
    t['acos'] = _pct(t['ppc_usd'], t['ppc_sales_usd'])
    t['asp_usd'] = round(t['revenue_usd'] / t['units'], 2) if t['units'] else None
    t['cpa_usd'] = round(t['ppc_usd'] / t['orders'], 2) if t['orders'] else None
    if show_financials:
        t['gm_usd'] = t['cm_usd'] - t['ppc_usd']
        t['cm_pct'] = _pct(t['cm_usd'], rev_net)
        t['gm_pct'] = _pct(t['gm_usd'], rev_net)
        t['gm_per_unit_usd'] = round(t['gm_usd'] / t['units'], 2) if t['units'] else None
    else:
        t['cm_usd'] = t['gm_usd'] = t['cm_pct'] = t['gm_pct'] = t['gm_per_unit_usd'] = None
    for k, v in list(t.items()):
        if isinstance(v, float) and k.endswith('_usd'):
            t[k] = round(v, 2)
    return t


def _blank():
    return {'revenue_usd': 0.0, 'revenue_net_usd': 0.0, 'ppc_usd': 0.0,
            'ppc_sales_usd': 0.0, 'cm_usd': 0.0, 'units': 0, 'orders': 0,
            'sessions': 0}


def _aggregate(mps, windows, show_financials):
    """Sum DailyMetric rows for each marketplace's own window. Returns
    (per-country dict, per-day-per-group dict, fx info, warnings)."""
    from .models import DailyMetric

    lo = min(w[0] for w in windows.values())
    hi = max(w[1] for w in windows.values())
    currencies = {MARKETPLACES[m][2] for m in mps}
    book = RateBook(currencies, lo, hi)

    rows = (DailyMetric.objects
            .filter(marketplace__in=mps, date__gte=lo, date__lte=hi)
            .values('marketplace', 'date', 'units', 'orders', 'sessions',
                    'synced_at', *MONEY))

    per = {m: dict(_blank(), revenue_native=0.0, days=0, unconverted_days=0,
                   last_synced=None) for m in mps}
    by_day = defaultdict(lambda: defaultdict(_blank))   # date → group → sums
    for r in rows:
        m, d = r['marketplace'], r['date']
        s, e = windows[m]
        if d < s or d > e:
            continue
        c = per[m]
        c['days'] += 1
        c['units'] += r['units'] or 0
        c['orders'] += r['orders'] or 0
        c['sessions'] += r['sessions'] or 0
        if r['synced_at'] and (c['last_synced'] is None or r['synced_at'] > c['last_synced']):
            c['last_synced'] = r['synced_at']
        rev = float(r['revenue'] or 0)
        c['revenue_native'] += rev
        g = by_day[d][group_of(m)]
        g['units'] += r['units'] or 0
        g['orders'] += r['orders'] or 0

        fxr = book.rate(MARKETPLACES[m][2], d)
        if fxr is None:
            if rev or r['ppc_spend']:
                c['unconverted_days'] += 1
            continue
        k = fxr.rate
        usd = {
            'revenue_usd':     rev * k,
            'revenue_net_usd': float(r['revenue_net'] or r['revenue'] or 0) * k,
            'ppc_usd':         float(r['ppc_spend'] or 0) * k,
            'ppc_sales_usd':   float(r['ppc_sales'] or 0) * k,
            'cm_usd':          float(r['contribution_margin'] or 0) * k,
        }
        for f, v in usd.items():
            c[f] += v
            g[f] += v

    # Rate shown per currency: the one used for the latest day in the window.
    fx_info, warnings = [], []
    for cur in sorted(currencies):
        mps_cur = [m for m in mps if MARKETPLACES[m][2] == cur]
        day = max(windows[m][1] for m in mps_cur)
        r = book.rate(cur, day)
        fx_info.append({
            'currency': cur,
            'rate': round(r.rate, 6) if r else None,
            'per_usd': round(1 / r.rate, 4) if r and r.rate else None,
            'as_of': r.as_of.isoformat() if r and r.as_of else None,
            'source': r.source if r else 'missing',
            'stale': bool(r and r.stale),
            'marketplaces': mps_cur,
        })
        if r is None:
            warnings.append(f'No {cur}→USD rate stored — {", ".join(m.upper() for m in mps_cur)} '
                            f'money is left out of the USD totals. Run sync_fx_rates.')
        elif r.stale:
            warnings.append(f'{cur}→USD rate is from {r.as_of} (stale).')
    for m in mps:
        if per[m]['unconverted_days']:
            warnings.append(f'{m.upper()}: {per[m]["unconverted_days"]} day(s) had no FX rate '
                            f'and are missing from USD money totals (units still counted).')
    return per, by_day, fx_info, warnings


def build_global(allowed, rng: str = 'today', *, historical: bool = False,
                 start: date | None = None, end: date | None = None,
                 show_financials: bool = True, compare: bool = True) -> dict:
    mps = global_marketplaces(allowed)
    if not mps:
        return {'marketplaces': [], 'countries': [], 'groups': [], 'totals': None,
                'series': {'dates': [], 'groups': {}}, 'fx': [], 'warnings':
                ['No marketplaces available for the Global view.']}

    windows = windows_for(mps, rng, historical=historical, start=start, end=end)

    per, by_day, fx_info, warnings = _aggregate(mps, windows, show_financials)

    totals = _blank()
    for m in mps:
        for k in totals:
            totals[k] += per[m][k]
    _ratios(totals, show_financials)

    countries = []
    for m in mps:
        label, flag, cur, pool = MARKETPLACES[m]
        c = per[m]
        row = {
            'mp': m, 'label': label, 'flag': flag, 'currency': cur,
            'group': group_of(m), 'pool': pool,
            'start': windows[m][0].isoformat(), 'end': windows[m][1].isoformat(),
            'has_data': c['days'] > 0, 'days': c['days'],
            'revenue_native': round(c['revenue_native'], 2),
            'unconverted_days': c['unconverted_days'],
            'last_synced': c['last_synced'].isoformat() if c['last_synced'] else None,
            **{k: c[k] for k in _blank()},
        }
        _ratios(row, show_financials)
        row['share_revenue'] = _pct(row['revenue_usd'], totals['revenue_usd'])
        row['share_units'] = _pct(row['units'], totals['units'])
        countries.append(row)

    groups = []
    for code, label, flag in GROUPS:
        members = [c for c in countries if c['group'] == code]
        if not members:
            continue
        g = _blank()
        for c in members:
            for k in g:
                g[k] += c[k] or 0
        _ratios(g, show_financials)
        g.update(code=code, label=label, flag=flag,
                 marketplaces=[c['mp'] for c in members],
                 share_revenue=_pct(g['revenue_usd'], totals['revenue_usd']),
                 share_units=_pct(g['units'], totals['units']))
        groups.append(g)

    lo = min(w[0] for w in windows.values())
    hi = max(w[1] for w in windows.values())
    dates, d = [], lo
    while d <= hi:
        dates.append(d)
        d += timedelta(days=1)
    gcodes = [g['code'] for g in groups]
    series = {
        'dates': [x.isoformat() for x in dates],
        'groups': {gc: {'revenue_usd': [round(by_day[x][gc]['revenue_usd'], 2) for x in dates],
                        'units': [by_day[x][gc]['units'] for x in dates]}
                   for gc in gcodes},
        'ppc_usd': [round(sum(by_day[x][gc]['ppc_usd'] for gc in gcodes), 2) for x in dates],
        'revenue_net_usd': [round(sum(by_day[x][gc]['revenue_net_usd'] for gc in gcodes), 2)
                            for x in dates],
    }
    series['tacos'] = [_pct(p, r) for p, r in zip(series['ppc_usd'], series['revenue_net_usd'])]
    series['revenue_usd'] = [round(sum(by_day[x][gc]['revenue_usd'] for gc in gcodes), 2)
                             for x in dates]
    series['units'] = [sum(by_day[x][gc]['units'] for gc in gcodes) for x in dates]
    if show_financials:
        for gc in gcodes:
            cm = [by_day[x][gc]['cm_usd'] for x in dates]
            ppc = [by_day[x][gc]['ppc_usd'] for x in dates]
            series['groups'][gc]['cm_usd'] = [round(v, 2) for v in cm]
            series['groups'][gc]['gm_usd'] = [round(c - p, 2) for c, p in zip(cm, ppc)]
        series['cm_usd'] = [round(sum(by_day[x][gc]['cm_usd'] for gc in gcodes), 2) for x in dates]
        series['gm_usd'] = [round(c - p, 2) for c, p in zip(series['cm_usd'], series['ppc_usd'])]
        series['cm_pct'] = [_pct(c, r) for c, r in zip(series['cm_usd'], series['revenue_net_usd'])]
        series['gm_pct'] = [_pct(g, r) for g, r in zip(series['gm_usd'], series['revenue_net_usd'])]

    from .models import DailyMetric
    first_row = (DailyMetric.objects.filter(marketplace__in=mps)
                 .order_by('date').values_list('date', flat=True).first())
    if first_row and lo < first_row:
        warnings.append(f'Daily figures are kept from {first_row} onward, so this period '
                        f'effectively starts there.')

    no_data = [c['mp'].upper() for c in countries if not c['has_data']]
    if no_data:
        warnings.append('No data yet for ' + ', '.join(no_data) + ' in this period.')

    out = {
        'range': rng, 'historical': historical,
        'start': lo.isoformat(), 'end': hi.isoformat(),
        'marketplaces': mps, 'totals': totals, 'countries': countries,
        'groups': groups, 'series': series, 'fx': fx_info, 'warnings': warnings,
        'show_financials': show_financials,
        'generated_at': datetime.now(tz=ZoneInfo('UTC')).isoformat(),
    }

    # Same-length period immediately before, for the change badges. Skipped
    # for "today": a part-day against a full day is not a fair comparison.
    if compare and rng != 'today':
        prev = {m: (s - (e - s) - timedelta(days=1), s - timedelta(days=1))
                for m, (s, e) in windows.items()}
        p_per, _bd, _fx, _w = _aggregate(mps, prev, show_financials)
        pt = _blank()
        for m in mps:
            for k in pt:
                pt[k] += p_per[m][k]
        _ratios(pt, show_financials)
        out['previous'] = {
            'start': min(w[0] for w in prev.values()).isoformat(),
            'end': max(w[1] for w in prev.values()).isoformat(),
            'totals': pt,
        }
    return out

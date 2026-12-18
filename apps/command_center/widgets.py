"""
Command Center — widget registry + data producers.

Every producer receives the page's Scope (region, date window, comparison,
currency) through cfg['_scope'], so the whole board follows the one filter
bar. Money is USD on 'All' and native currency for a single marketplace (see
metrics.py). Every producer is wrapped so one failing widget degrades to an
error card instead of breaking the page.
"""
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Max, Sum
from django.utils import timezone

from apps.core.markets import MARKETPLACES, POOLS

from . import metrics as M

# ── Catalog ────────────────────────────────────────────────────────────────
# w/h are Gridstack cells (12-col grid). category groups them in the drawer.
WIDGET_CATALOG = {
    'profit_waterfall': {
        'title': 'Profit waterfall', 'category': 'Profit', 'icon': '▥',
        'desc': 'Revenue → fees → COGS → ads → profit', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'period_comparison': {
        'title': 'Period comparison', 'category': 'Profit', 'icon': '⇄',
        'desc': 'KPIs vs previous period and last year', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'top_movers': {
        'title': 'Top movers (SKUs)', 'category': 'Profit', 'icon': '↕',
        'desc': 'Biggest revenue gains and drops', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'organic_paid': {
        'title': 'Organic vs paid', 'category': 'Advertising', 'icon': '◐',
        'desc': 'Share of sales from ads, by region', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'ads_health': {
        'title': 'Ads & dayparting health', 'category': 'Advertising', 'icon': '✚',
        'desc': 'ACoS/TACoS, budget-outs, dayparting', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'traffic': {
        'title': 'Traffic & conversion', 'category': 'Performance', 'icon': '⇢',
        'desc': 'Sessions, page views, conversion', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'todays_pace': {
        'title': "Today's pace", 'category': 'Performance', 'icon': '⏱',
        'desc': 'Sales so far vs a typical day', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'stock_cover': {
        'title': 'Stock cover by pool', 'category': 'Inventory', 'icon': '▧',
        'desc': 'Days of cover vs lead time, at-risk SKUs', 'w': 6, 'h': 4, 'minW': 4, 'minH': 3},
    'kpi': {
        'title': 'KPI tile', 'category': 'Performance', 'icon': '＄',
        'desc': 'One metric + trend + change', 'w': 3, 'h': 2, 'minW': 2, 'minH': 2,
        'config': {'metric': 'revenue'}},   # revenue|gross_margin|tacos|units|ppc
    'revenue_trend': {
        'title': 'Revenue trend', 'category': 'Performance', 'icon': '◠',
        'desc': 'Daily revenue for the selected dates', 'w': 8, 'h': 3, 'minW': 4, 'minH': 3},
    'marketplace_split': {
        'title': 'Marketplace split', 'category': 'Performance', 'icon': '◔',
        'desc': 'Revenue share by marketplace', 'w': 4, 'h': 3, 'minW': 3, 'minH': 3},
    'scorecard': {
        'title': 'Marketplace scorecard', 'category': 'Performance', 'icon': '▤',
        'desc': 'Marketplaces × KPIs', 'w': 8, 'h': 3, 'minW': 5, 'minH': 3},
    'ppc_vs_sales': {
        'title': 'PPC vs sales', 'category': 'Advertising', 'icon': '◎',
        'desc': 'Spend, sales & TACoS by day', 'w': 6, 'h': 3, 'minW': 3, 'minH': 3},
    'top_skus': {
        'title': 'Top SKUs by profit', 'category': 'Profit', 'icon': '▦',
        'desc': 'Best contributors in the period', 'w': 4, 'h': 3, 'minW': 3, 'minH': 3},
    'hourly_heatmap': {
        'title': 'Hourly heatmap', 'category': 'Performance', 'icon': '▩',
        'desc': 'Contribution margin by hour (last day)', 'w': 6, 'h': 3, 'minW': 3, 'minH': 3},
    'profit_alerts': {
        'title': 'Profit alerts', 'category': 'Operations', 'icon': '⚠',
        'desc': 'Open alerts for the region', 'w': 4, 'h': 4, 'minW': 3, 'minH': 3},
    'ai_recs': {
        'title': 'AI recommendations', 'category': 'Operations', 'icon': '◍',
        'desc': 'Daily action list', 'w': 4, 'h': 3, 'minW': 3, 'minH': 2},
    'inventory_risk': {
        'title': 'Inventory risk', 'category': 'Inventory', 'icon': '▧',
        'desc': 'Lowest stock among selling SKUs', 'w': 4, 'h': 3, 'minW': 3, 'minH': 3},
    'cash_runway': {
        'title': 'Payouts', 'category': 'Operations', 'icon': '▰',
        'desc': 'Amazon payouts, last 30 days', 'w': 4, 'h': 3, 'minW': 3, 'minH': 3},
    'walmart_mcf': {
        'title': 'Walmart MCF status', 'category': 'Channels', 'icon': '🛒',
        'desc': 'Order pipeline health', 'w': 4, 'h': 2, 'minW': 3, 'minH': 2},
    'ba_share': {
        'title': 'Brand-Analytics share', 'category': 'Channels', 'icon': '◍',
        'desc': 'Search-query purchase share', 'w': 4, 'h': 3, 'minW': 3, 'minH': 3},
    'container_timeline': {
        'title': 'Container / PO timeline', 'category': 'Inventory', 'icon': '🚢',
        'desc': 'Incoming shipments', 'w': 6, 'h': 3, 'minW': 4, 'minH': 2},
    'data_freshness': {
        'title': 'Data freshness', 'category': 'System', 'icon': '◷',
        'desc': 'Which syncs are current', 'w': 4, 'h': 3, 'minW': 3, 'minH': 2},
}

# The board under the fixed executive strip (KPIs, scorecard and trend live in
# the strip, so they are not repeated here). Bump LAYOUT_VERSION to re-seed
# every user's board once.
LAYOUT_VERSION = 2
DEFAULT_LAYOUT = [
    {'key': 'profit_waterfall',  'x': 0, 'y': 0,  'w': 6, 'h': 4},
    {'key': 'period_comparison', 'x': 6, 'y': 0,  'w': 6, 'h': 4},
    {'key': 'todays_pace',       'x': 0, 'y': 4,  'w': 6, 'h': 4},
    {'key': 'ads_health',        'x': 6, 'y': 4,  'w': 6, 'h': 4},
    {'key': 'top_movers',        'x': 0, 'y': 8,  'w': 6, 'h': 4},
    {'key': 'organic_paid',      'x': 6, 'y': 8,  'w': 6, 'h': 4},
    {'key': 'stock_cover',       'x': 0, 'y': 12, 'w': 6, 'h': 4},
    {'key': 'traffic',           'x': 6, 'y': 12, 'w': 6, 'h': 4},
    {'key': 'ppc_vs_sales',      'x': 0, 'y': 16, 'w': 6, 'h': 3},
    {'key': 'hourly_heatmap',    'x': 6, 'y': 16, 'w': 6, 'h': 3},
    {'key': 'profit_alerts',     'x': 0, 'y': 19, 'w': 4, 'h': 4},
    {'key': 'top_skus',          'x': 4, 'y': 19, 'w': 4, 'h': 4},
    {'key': 'container_timeline', 'x': 8, 'y': 19, 'w': 4, 'h': 4},
    {'key': 'cash_runway',       'x': 0, 'y': 23, 'w': 4, 'h': 3},
    {'key': 'walmart_mcf',       'x': 4, 'y': 23, 'w': 4, 'h': 3},
    {'key': 'data_freshness',    'x': 8, 'y': 23, 'w': 4, 'h': 3},
]


# ── helpers ─────────────────────────────────────────────────────────────────
def _DM():
    from apps.dashboard.models import DailyMetric
    return DailyMetric


def _latest_date():
    d = _DM().objects.aggregate(m=Max('date'))['m']
    return d or timezone.localdate()


def _mp_filter(qs, cfg):
    mp = (cfg or {}).get('marketplace')
    return qs.filter(marketplace=mp) if mp and mp != 'all' else qs


def _sc(cfg):
    return cfg['_scope']


def _rate_book(sc, start, end):
    if not sc.usd:
        return None
    from apps.core.fx import RateBook
    return RateBook({MARKETPLACES[m][2] for m in sc.mps}, start, end)


def _k(book, mp, d):
    """Multiplier into the scope currency (1 for a single marketplace)."""
    if book is None:
        return 1.0
    r = book.rate(MARKETPLACES[mp][2], d)
    return r.rate if r else 0.0


def _context_window(sc, min_days):
    """The selected dates, widened to at least `min_days` ending on the same day (for charts)."""
    if sc.days >= min_days:
        return sc.start, sc.end
    return sc.end - timedelta(days=min_days - 1), sc.end


def _mp_now(mp):
    tz = settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE)
    return datetime.now(ZoneInfo(tz))


# ── performance widgets on the shared scope ──────────────────────────────────
_KPI = {'revenue': ('Revenue', 'revenue', 'currency', 'up'), 'gross_margin': ('Profit after ads', 'gm', 'currency', 'up'),
        'units': ('Units', 'units', 'int', 'up'), 'ppc': ('Ad spend', 'ppc', 'currency', 'down'),
        'tacos': ('TACoS', 'tacos', 'pct', 'down'), 'cm': ('Contribution margin', 'cm', 'currency', 'up')}


def w_kpi(user, cfg):
    sc = _sc(cfg)
    label, f, fmt, good = _KPI.get(cfg.get('metric', 'revenue'), _KPI['revenue'])
    s = M.summary(sc)
    cur, cmp_ = s['current'][f], (s['ly'] if sc.compare == 'ly' else s['previous'])[f]
    kind = 'pt' if fmt == 'pct' else 'pct'
    a, b = _context_window(sc, 14)
    rows, _ = M.daily(sc.mps, a, b, sc.usd)
    return {'label': label, 'value': cur, 'format': fmt, 'delta': M.delta(cur, cmp_, kind),
            'delta_unit': 'pt' if kind == 'pt' else '%', 'delta_good': good,
            'delta_label': 'vs last year' if sc.compare == 'ly' else 'vs previous',
            'spark': M.series(rows, a, b)[f if f in ('revenue', 'units', 'ppc', 'cm', 'gm', 'tacos') else 'revenue']}


def w_revenue_trend(user, cfg):
    sc = _sc(cfg)
    a, b = _context_window(sc, 30)
    rows, _ = M.daily(sc.mps, a, b, sc.usd)
    s = M.series(rows, a, b)
    return {'labels': [d[5:] for d in s['dates']], 'data': s['revenue']}


def w_marketplace_split(user, cfg):
    sc = _sc(cfg)
    rows, _ = M.daily(sc.mps, sc.start, sc.end, True)       # always USD so shares are comparable
    bm = M.by_mp(rows)
    out = [{'mp': m, 'flag': MARKETPLACES[m][1], 'revenue': t['revenue']} for m, t in bm.items() if t['revenue'] > 0]
    out.sort(key=lambda x: -x['revenue'])
    return {'slices': out, 'total': sum(x['revenue'] for x in out), 'currency': 'USD'}


def scorecard_rows(sc, s=None) -> list:
    s = s or M.summary(sc)
    cmp_ = s['by_mp_ly'] if sc.compare == 'ly' else s['by_mp_prev']
    rows = []
    for r in sc.regions:
        if r['code'] not in sc.mps:
            continue
        t = s['by_mp'].get(r['code'])
        if not t:
            rows.append({'mp': r['code'], 'label': r['short'], 'flag': r['flag'], 'has_data': False})
            continue
        p = cmp_.get(r['code']) or {}
        rows.append({'mp': r['code'], 'label': r['short'], 'flag': r['flag'], 'has_data': True,
                     'revenue': t['revenue'], 'units': t['units'], 'orders': t['orders'], 'ppc': t['ppc'],
                     'tacos': t['tacos'], 'acos': t['acos'], 'cm': t['cm'], 'gm': t['gm'], 'gm_pct': t['gm_pct'],
                     'd_revenue': M.delta(t['revenue'], p.get('revenue')), 'd_gm': M.delta(t['gm'], p.get('gm')),
                     'share': M._pct(t['revenue'], s['current']['revenue'])})
    rows.sort(key=lambda r: -(r.get('revenue') or 0))
    return rows


def w_scorecard(user, cfg):
    sc = _sc(cfg)
    return {'rows': scorecard_rows(sc), 'currency': sc.currency, 'symbol': sc.symbol}


def w_ppc_vs_sales(user, cfg):
    sc = _sc(cfg)
    a, b = _context_window(sc, 7)
    rows, _ = M.daily(sc.mps, a, b, sc.usd)
    s = M.series(rows, a, b)
    return {'labels': [d[5:] for d in s['dates']], 'sales': s['revenue'], 'ppc': s['ppc'],
            'tacos': [t or 0 for t in s['tacos']]}


def w_top_skus(user, cfg):
    sc = _sc(cfg)
    from apps.dashboard.models import DailySkuSnapshot as S
    book = _rate_book(sc, sc.end, sc.end)
    agg = defaultdict(lambda: [0.0, 0.0])
    for r in (S.objects.filter(marketplace__in=sc.mps, date__gte=sc.start, date__lte=sc.end)
              .values('marketplace', 'sku').annotate(cm=Sum('cm'), rev=Sum('revenue'))):
        k = _k(book, r['marketplace'], sc.end)
        agg[r['sku']][0] += float(r['cm'] or 0) * k
        agg[r['sku']][1] += float(r['rev'] or 0) * k
    out = sorted(({'sku': s, 'cm': round(v[0], 2), 'rev': round(v[1], 2)} for s, v in agg.items() if v[0] > 0),
                 key=lambda r: -r['cm'])[:6]
    top = out[0]['cm'] if out else 1
    for r in out:
        r['pct'] = r['cm'] / top * 100 if top else 0
    return {'rows': out}


def w_hourly_heatmap(user, cfg):
    sc = _sc(cfg)
    from apps.dashboard.models import HourlyMetricSnapshot as H
    d = sc.end
    book = _rate_book(sc, d, d)
    per, seen = defaultdict(float), set()
    for r in (H.objects.filter(marketplace__in=sc.mps, date=d)
              .values('marketplace', 'hour').annotate(s=Sum('contribution_margin'))):
        per[r['hour']] += float(r['s'] or 0) * _k(book, r['marketplace'], d)
        seen.add(r['hour'])
    last_hour = 23
    if d >= sc.today:
        last_hour = min(_mp_now(m).hour for m in sc.mps)
    hours, gaps = [], 0
    for h in range(24):
        if h > last_hour:
            hours.append(None)
        elif h in seen:
            hours.append(round(per[h], 2))
        else:
            hours.append(None); gaps += 1
    return {'hours': hours, 'elapsed': last_hour + 1, 'covered': (last_hour + 1) - gaps,
            'missing': gaps, 'pending': 23 - last_hour, 'metric': 'Contribution margin', 'date': d.isoformat()}


# ── new widgets ──────────────────────────────────────────────────────────────
def w_profit_waterfall(user, cfg):
    sc = _sc(cfg)
    t = M.summary(sc)['current']
    vat = t['revenue'] - t['revenue_net']
    fees, fba, cogs = abs(t['amazon_fee']), abs(t['fba_fee']), abs(t['cgs'])
    other = t['revenue_net'] - fees - fba - cogs - t['cm']        # refunds, promos, storage etc. - shown, not hidden
    steps = [('Revenue', t['revenue'], 'total')]
    if abs(vat) >= 0.5:
        steps.append(('VAT', -vat, 'step'))
    steps += [('Amazon fees', -fees, 'step'), ('FBA fees', -fba, 'step'), ('COGS', -cogs, 'step')]
    if abs(other) >= 0.5:
        steps.append(('Other', -other, 'step'))
    steps += [('Contribution', t['cm'], 'total'), ('Ad spend', -t['ppc'], 'step'), ('Profit after ads', t['gm'], 'total')]
    return {'steps': [{'label': a, 'value': round(b, 2), 'kind': c} for a, b, c in steps],
            'cm_pct': t['cm_pct'], 'gm_pct': t['gm_pct'], 'tacos': t['tacos']}


_CMP = [('Revenue', 'revenue', 'money', 'up'), ('Units', 'units', 'int', 'up'), ('Orders', 'orders', 'int', 'up'),
        ('Avg order value', 'aov', 'money', 'up'), ('Ad spend', 'ppc', 'money', 'down'),
        ('Ad sales', 'ppc_sales', 'money', 'up'), ('TACoS', 'tacos', 'pct', 'down'), ('ACoS', 'acos', 'pct', 'down'),
        ('Contribution margin', 'cm', 'money', 'up'), ('Profit after ads', 'gm', 'money', 'up'),
        ('Profit margin', 'gm_pct', 'pct', 'up'), ('Sessions', 'sessions', 'int', 'up'), ('Conversion', 'cvr', 'pct', 'up')]


def w_period_comparison(user, cfg):
    sc = _sc(cfg)
    s = M.summary(sc)
    c, p, l = s['current'], s['previous'], s['ly']
    rows = []
    for label, f, fmt, good in _CMP:
        kind = 'pt' if fmt == 'pct' else 'pct'
        rows.append({'label': label, 'fmt': fmt, 'good': good, 'cur': c[f], 'prev': p[f], 'ly': l[f],
                     'd_prev': M.delta(c[f], p[f], kind) if p['days'] else None,
                     'd_ly': M.delta(c[f], l[f], kind) if l['days'] else None, 'kind': kind})
    return {'rows': rows, 'prev': [x.isoformat() for x in sc.prev], 'ly': [x.isoformat() for x in sc.ly],
            'has_prev': bool(p['days']), 'has_ly': bool(l['days'])}


def w_top_movers(user, cfg):
    sc = _sc(cfg)
    from apps.dashboard.models import DailySkuSnapshot as S
    book = _rate_book(sc, sc.end, sc.end)
    a, b = sc.cmp

    def agg(s0, e0):
        out = defaultdict(lambda: [0.0, 0.0, 0])
        for r in (S.objects.filter(marketplace__in=sc.mps, date__gte=s0, date__lte=e0)
                  .values('marketplace', 'sku').annotate(rev=Sum('revenue'), cm=Sum('cm'), q=Sum('qty'))):
            k = _k(book, r['marketplace'], sc.end)
            o = out[r['sku']]
            o[0] += float(r['rev'] or 0) * k; o[1] += float(r['cm'] or 0) * k; o[2] += int(r['q'] or 0)
        return out
    cur, prv = agg(sc.start, sc.end), agg(a, b)
    rows = []
    for sku in set(cur) | set(prv):
        c, p = cur.get(sku, [0, 0, 0]), prv.get(sku, [0, 0, 0])
        if max(c[0], p[0]) < 1:
            continue
        rows.append({'sku': sku, 'rev': round(c[0], 2), 'rev_prev': round(p[0], 2), 'd_rev': round(c[0] - p[0], 2),
                     'd_pct': M.delta(c[0], p[0]), 'cm': round(c[1], 2), 'd_cm': round(c[1] - p[1], 2),
                     'units': c[2], 'units_prev': p[2]})
    up = sorted((r for r in rows if r['d_rev'] > 0), key=lambda r: -r['d_rev'])[:5]
    down = sorted((r for r in rows if r['d_rev'] < 0), key=lambda r: r['d_rev'])[:5]
    return {'up': up, 'down': down, 'vs': 'last year' if sc.compare == 'ly' else 'previous period'}


def w_organic_paid(user, cfg):
    sc = _sc(cfg)
    s = M.summary(sc)
    regions = [{'mp': r['code'], 'label': r['short'], 'flag': r['flag'],
                'paid_share': s['by_mp'][r['code']]['paid_share'], 'revenue': s['by_mp'][r['code']]['revenue'],
                'ppc_sales': s['by_mp'][r['code']]['ppc_sales']}
               for r in sc.regions if r['code'] in s['by_mp'] and s['by_mp'][r['code']]['revenue'] > 0]
    a, b = _context_window(sc, 14)
    rows, _ = M.daily(sc.mps, a, b, sc.usd)
    ser = M.series(rows, a, b)
    share = [round(min(p, r) / r * 100, 1) if r else None for p, r in zip(ser['ppc_sales'], ser['revenue'])]
    t = s['current']
    return {'paid_share': t['paid_share'], 'organic': t['organic_sales'], 'paid': min(t['ppc_sales'], t['revenue']),
            'regions': regions, 'labels': [d[5:] for d in ser['dates']], 'share_series': share}


def w_ads_health(user, cfg):
    sc = _sc(cfg)
    from apps.dayparting.models import AdsBudgetUsage, DaypartChange, DaypartControl, DaypartSchedule
    s = M.summary(sc)
    since = timezone.now() - timedelta(hours=24)
    outs = dict(AdsBudgetUsage.objects.filter(marketplace__in=sc.mps, observed_at__gte=since, usage_pct__gte=100)
                .values('marketplace').annotate(n=Count('campaign_id', distinct=True)).values_list('marketplace', 'n'))
    active = dict(DaypartSchedule.objects.filter(marketplace__in=sc.mps, status='active')
                  .values('marketplace').annotate(n=Count('id')).values_list('marketplace', 'n'))
    failed = dict(DaypartChange.objects.filter(marketplace__in=sc.mps, created_at__gte=since,
                                               status__in=['failed', 'verify_failed'])
                  .values('marketplace').annotate(n=Count('id')).values_list('marketplace', 'n'))
    rows = []
    for r in sc.regions:
        m = r['code']
        if m not in sc.mps:
            continue
        t = s['by_mp'].get(m) or {}
        if not t.get('ppc') and not outs.get(m) and not active.get(m):
            continue
        rows.append({'mp': m, 'label': r['short'], 'flag': r['flag'], 'ppc': t.get('ppc'), 'acos': t.get('acos'),
                     'tacos': t.get('tacos'), 'roas': t.get('roas'), 'budget_out': outs.get(m, 0),
                     'dp_active': active.get(m, 0), 'dp_failed': failed.get(m, 0)})
    ctl = DaypartControl.get()
    return {'rows': rows, 'execution_enabled': ctl.execution_enabled, 'dry_run': ctl.dry_run,
            'by_type': ad_type_split(sc),
            'total': {k: s['current'][k] for k in ('ppc', 'ppc_sales', 'acos', 'tacos', 'roas')}}


AD_TYPES = {'sp': 'Sponsored Products', 'sb': 'Sponsored Brands', 'sd': 'Sponsored Display', 'ff': 'Full-Funnel'}


def ad_type_split(sc) -> list:
    """Spend, sales and ACoS by ad type for the scope (moved here from the retired PPC Analytics page)."""
    from apps.dashboard.models import PPCCampaignSnapshot
    book = _rate_book(sc, sc.start, sc.end)
    acc = defaultdict(lambda: [0.0, 0.0])
    for r in (PPCCampaignSnapshot.objects.filter(marketplace__in=sc.mps, date__gte=sc.start, date__lte=sc.end)
              .values('marketplace', 'date', 'campaign_type').annotate(s=Sum('spend'), v=Sum('sales_7d'))):
        k = _k(book, r['marketplace'], r['date'])
        acc[r['campaign_type']][0] += float(r['s'] or 0) * k
        acc[r['campaign_type']][1] += float(r['v'] or 0) * k
    total = sum(v[0] for v in acc.values())
    out = [{'type': t, 'label': AD_TYPES.get(t, t.upper()), 'spend': round(v[0], 2), 'sales': round(v[1], 2),
            'acos': M._pct(v[0], v[1]), 'share': M._pct(v[0], total)}
           for t, v in acc.items() if v[0] or v[1]]
    return sorted(out, key=lambda r: -r['spend'])


def w_traffic(user, cfg):
    sc = _sc(cfg)
    s = M.summary(sc)
    cmp_ = s['by_mp_ly'] if sc.compare == 'ly' else s['by_mp_prev']
    last = dict(_DM().objects.filter(marketplace__in=sc.mps, sessions__gt=0)
                .values('marketplace').annotate(d=Max('date')).values_list('marketplace', 'd'))
    rows = []
    for r in sc.regions:
        m = r['code']
        if m not in sc.mps or m not in s['by_mp']:
            continue
        t, p = s['by_mp'][m], cmp_.get(m) or {}
        rows.append({'mp': m, 'label': r['short'], 'flag': r['flag'], 'sessions': int(t['sessions']),
                     'page_views': int(t['page_views']), 'cvr': t['cvr'],
                     'd_sessions': M.delta(t['sessions'], p.get('sessions')) if p.get('sessions') else None,
                     'd_cvr': M.delta(t['cvr'], p.get('cvr'), 'pt') if p.get('cvr') is not None else None,
                     'latest': last[m].isoformat() if last.get(m) else None})
    c = s['current']
    return {'rows': rows, 'sessions': int(c['sessions']), 'cvr': c['cvr'], 'has_traffic': c['has_traffic'],
            'note': 'Amazon publishes traffic about 2 days late; days without traffic are left out of conversion.'}


def w_todays_pace(user, cfg):
    """Today so far vs the same hours on the last 4 same weekdays, per marketplace (always live)."""
    sc = _sc(cfg)
    from apps.dashboard.models import HourlyMetricSnapshot as H
    from apps.core.fx import RateBook
    out, tot = [], {'so_far': 0.0, 'typical': 0.0, 'proj': 0.0, 'typ_full': 0.0}
    for r in sc.regions:
        m = r['code']
        if m not in sc.mps:
            continue
        now = _mp_now(m)
        today, h = now.date(), now.hour
        ref = [today - timedelta(days=7 * i) for i in range(1, 5)]
        k = 1.0
        if sc.usd:
            fx = RateBook({MARKETPLACES[m][2]}, today - timedelta(days=7), today).rate(MARKETPLACES[m][2], today)
            k = fx.rate if fx else 0.0
        so_far = float(H.objects.filter(marketplace=m, date=today, hour__lte=h).aggregate(s=Sum('revenue'))['s'] or 0) * k
        by_day = defaultdict(lambda: [0.0, 0.0])
        for x in H.objects.filter(marketplace=m, date__in=ref).values('date', 'hour', 'revenue'):
            v = float(x['revenue'] or 0) * k
            by_day[x['date']][1] += v
            if x['hour'] <= h:
                by_day[x['date']][0] += v
        days = [v for v in by_day.values() if v[1] > 0]
        typ = sum(v[0] for v in days) / len(days) if days else 0.0
        full = sum(v[1] for v in days) / len(days) if days else 0.0
        proj = so_far / (typ / full) if typ and full else None
        if not so_far and not typ:
            continue
        out.append({'mp': m, 'label': r['short'], 'flag': r['flag'], 'hour': h, 'so_far': round(so_far, 2),
                    'typical': round(typ, 2), 'pace': M._pct(so_far, typ), 'projected': round(proj, 2) if proj else None,
                    'typical_full': round(full, 2)})
        tot['so_far'] += so_far; tot['typical'] += typ; tot['typ_full'] += full; tot['proj'] += proj or so_far
    return {'rows': out, 'total': {**{k: round(v, 2) for k, v in tot.items()}, 'pace': M._pct(tot['so_far'], tot['typical'])},
            'basis': 'Same hours on the last 4 same weekdays'}


def _pool_projection(pool):
    key = f'cc_stock_{pool}'
    hit = cache.get(key)
    if hit is not None:
        return hit
    from apps.inventory_planning.planning import build_projection
    res = build_projection(pool)
    slim = {'kpi': res['kpi'], 'lead_days': res['lead_days'], 'ship_lead_days': res.get('ship_lead_days'),
            'rows': [{'sku': r['sku'], 'status': r['status'], 'cov_amazon': r.get('cov_amazon'),
                      'total_cov': r.get('total_cov'), 'stockout_date': r.get('stockout_date'),
                      'order_by': r.get('order_by'), 'order_overdue': r.get('order_overdue'),
                      'has_transit': r.get('has_transit')}
                     for r in res['rows'] if r['status'] in ('critical', 'warning')][:8]}
    cache.set(key, slim, 1800)
    return slim


def w_stock_cover(user, cfg):
    sc = _sc(cfg)
    pools = list(POOLS) if sc.region == 'all' else [MARKETPLACES[sc.region][3]]
    out = []
    for p in pools:
        try:
            res = _pool_projection(p)
        except Exception as e:
            out.append({'pool': p, 'label': POOLS[p][0], 'flag': POOLS[p][1], 'error': str(e)[:120]})
            continue
        out.append({'pool': p, 'label': POOLS[p][0], 'flag': POOLS[p][1], **res['kpi'],
                    'lead_days': res['lead_days'], 'ship_lead_days': res['ship_lead_days'], 'at_risk': res['rows'][:5]})
    return {'pools': out}


def w_profit_alerts(user, cfg):
    sc = _sc(cfg)
    from apps.dashboard.models import Alert
    qs = Alert.objects.filter(is_resolved=False)
    if sc.region != 'all':
        qs = qs.filter(marketplace__in=['', sc.region])
    out = []
    for a in qs.order_by('-id')[:8]:
        sev = str(a.severity or 'info').lower()
        sev = 'crit' if 'crit' in sev else ('warn' if 'warn' in sev else 'good')
        out.append({'severity': sev, 'title': a.title, 'body': (a.message or '')[:140],
                    'mp': a.marketplace})
    return {'alerts': out}


def w_walmart_mcf(user, cfg):
    try:
        from apps.walmart_mcf.models import WalmartOrder as W
    except Exception:
        return {'counts': {}}
    counts = {r['status']: r['n'] for r in W.objects.values('status').annotate(n=Count('id'))}
    return {'counts': counts}


def w_data_freshness(user, cfg):
    try:
        from apps.dashboard.models import AdsDataSyncLog as L
    except Exception:
        return {'sources': []}
    today = timezone.localdate(); out = []
    for src in ('sp_hourly', 'orders'):
        d = L.objects.filter(source=src, status='ok').aggregate(m=Max('date'))['m']
        lag = (today - d).days if d else None
        out.append({'source': src, 'latest': d.isoformat() if d else None,
                    'lag': lag, 'ok': (lag is not None and lag <= 2)})
    return {'sources': out}


def w_ai_recs(user, cfg):
    try:
        from apps.dashboard.models import AIRecommendation as R
    except Exception:
        return {'recs': []}
    out = []
    for r in R.objects.all().order_by('-id')[:6]:
        sev = str(getattr(r, 'severity', '') or 'info').lower()
        tag = 'good' if ('opp' in sev or 'info' in sev or 'low' in sev) else \
              ('crit' if 'crit' in sev or 'high' in sev else 'warn')
        out.append({'tag': tag,
                    'text': (getattr(r, 'title', None) or getattr(r, 'recommendation', None)
                             or getattr(r, 'text', 'Recommendation'))[:120]})
    return {'recs': out}


def w_container_timeline(user, cfg):
    from apps.inventory_planning.models import (InTransitShipment as S,
                                                ACTIVE_STATUS_KEYS)
    today = timezone.localdate(); rows = []
    # Only shipments still in flight. Unfiltered, this listed containers
    # received long ago — the widget was showing 2023 ETAs at "-1209d".
    qs = (S.objects
          .filter(status__in=ACTIVE_STATUS_KEYS,
                  received_date__isnull=True, received_at__isnull=True)
          .order_by('eta_destination', 'eta_port'))
    for s in qs[:8]:
        eta = getattr(s, 'eta_destination', None) or getattr(s, 'eta_port', None)
        name = (getattr(s, 'name', None) or getattr(s, 'reference', None)
                or getattr(s, 'container_no', None) or f'Shipment {s.pk}')
        rows.append({'name': str(name)[:28],
                     'eta': eta.isoformat() if eta else None,
                     'days': (eta - today).days if eta else None,
                     'freight': float(getattr(s, 'freight_cost', 0) or 0)})
    return {'shipments': rows}


def w_inventory_risk(user, cfg):
    from apps.inventory_planning.models import WarehouseStock as W
    # `units` is the real column; `detail` is the raw API payload and is
    # frequently empty. Reading only detail made every SKU render "0 left".
    # WarehouseStock is unique per (warehouse, sku), so summing units across
    # warehouses gives total on-hand per SKU.
    # "Risk" means a SKU we are actively selling that is running out. Ranking
    # the whole catalogue by lowest units just surfaces discontinued lines
    # sitting at zero forever — which is why every row read "0 left".
    from apps.dashboard.models import DailySkuSnapshot as D
    end = _latest_date(); start = end - timedelta(days=30)
    selling = set(_mp_filter(D.objects.filter(date__range=(start, end)), cfg)
                  .values_list('sku', flat=True).distinct())
    agg = {}
    for w in W.objects.all().only('sku', 'units', 'detail').iterator(chunk_size=500):
        sku = (w.sku or '').strip()
        if not sku or (selling and sku not in selling):
            continue
        d = w.detail if isinstance(w.detail, dict) else {}
        avail = max(int(w.units or 0),
                    int(d.get('available') or d.get('sellable') or 0))
        agg[sku] = agg.get(sku, 0) + avail
    rows = sorted(({'sku': k, 'available': v} for k, v in agg.items()),
                  key=lambda x: x['available'])[:6]
    return {'rows': rows, 'tracked': len(agg)}


def w_cash_runway(user, cfg):
    from apps.dashboard.models import AmazonPayout as P
    today = timezone.localdate(); start = today - timedelta(days=30)
    qs = _mp_filter(P.objects.filter(payout_date__range=(start, today)), cfg)
    total = float(qs.aggregate(s=Sum('amount'))['s'] or 0)
    recent = [{'date': p.payout_date.isoformat(), 'amount': float(p.amount),
               'mp': p.marketplace}
              for p in _mp_filter(P.objects.all(), cfg).order_by('-payout_date')[:5]]
    return {'total_30d': total, 'recent': recent}


def w_ba_share(user, cfg):
    from apps.sqp.models import SQPSnapshot as Q
    rows = []
    for s in Q.objects.order_by('-period_start', '-search_query_volume')[:6]:
        q = (getattr(s, 'search_query', None)
             or getattr(getattr(s, 'query', None), 'query_text', None)
             or getattr(getattr(s, 'query', None), 'search_query', None) or '')
        share = float(getattr(s, 'purchases_asin_share', 0) or 0) * 100
        rows.append({'query': str(q)[:34], 'share': round(share, 1),
                     'volume': int(getattr(s, 'search_query_volume', 0) or 0)})
    return {'rows': [r for r in rows if r['query']]}


_PRODUCERS = {
    'kpi': w_kpi, 'revenue_trend': w_revenue_trend, 'marketplace_split': w_marketplace_split,
    'scorecard': w_scorecard, 'profit_alerts': w_profit_alerts,
    'walmart_mcf': w_walmart_mcf, 'data_freshness': w_data_freshness,
    'hourly_heatmap': w_hourly_heatmap, 'top_skus': w_top_skus,
    'ppc_vs_sales': w_ppc_vs_sales, 'ai_recs': w_ai_recs,
    'container_timeline': w_container_timeline, 'inventory_risk': w_inventory_risk,
    'cash_runway': w_cash_runway, 'ba_share': w_ba_share,
    'profit_waterfall': w_profit_waterfall, 'period_comparison': w_period_comparison,
    'top_movers': w_top_movers, 'organic_paid': w_organic_paid, 'ads_health': w_ads_health,
    'traffic': w_traffic, 'todays_pace': w_todays_pace, 'stock_cover': w_stock_cover,
}


def get_widget_data(key, user, config=None, scope=None):
    """Dispatch a widget key → JSON payload. Never raises."""
    if key not in WIDGET_CATALOG:
        return {'error': f'Unknown widget "{key}"'}
    cfg = dict(config or {})
    if scope is None:
        from .scope import parse
        scope = parse(cfg, user)
    cfg['_scope'] = scope
    if scope.region != 'all':
        cfg['marketplace'] = scope.region
    try:
        return _PRODUCERS[key](user, cfg)
    except Exception as e:      # one bad widget must not break the board
        return {'error': f'{type(e).__name__}: {str(e)[:160]}'}

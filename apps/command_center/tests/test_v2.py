"""Command Center v2: one scope for the page, live ad-spend rule, FX, widgets, landing page."""
from datetime import date, datetime, timedelta, timezone as dtz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.command_center import metrics as M
from apps.command_center.models import UserDashboardLayout
from apps.command_center.scope import _window, parse
from apps.command_center.widgets import DEFAULT_LAYOUT, LAYOUT_VERSION, WIDGET_CATALOG, get_widget_data
from apps.dashboard.models import DailyFXRate, DailyMetric, PPCCampaignSnapshot

D = date(2026, 12, 16)


def dm(mp, d, revenue, ppc=0, cm=0, **kw):
    return DailyMetric.objects.create(marketplace=mp, date=d, revenue=Decimal(revenue), revenue_net=Decimal(revenue),
                                      ppc_spend=Decimal(ppc), contribution_margin=Decimal(cm), units=kw.get('units', 10),
                                      orders=kw.get('orders', 8), sessions=kw.get('sessions', 0))


class Base(TestCase):
    def setUp(self):
        self.u = get_user_model().objects.create_superuser(email='ceo@example.com', password='p')
        self.client.force_login(self.u)
        M._CACHE.clear()


class ScopeTests(Base):
    def test_presets(self):
        t = date(2026, 12, 17)
        self.assertEqual(_window('yesterday', t, None, None), (D, D))
        self.assertEqual(_window('7d', t, None, None), (date(2026, 12, 10), D))
        self.assertEqual(_window('mtd', t, None, None), (date(2026, 12, 1), D))
        self.assertEqual(_window('last_month', t, None, None), (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(_window('custom', t, date(2026, 12, 1), date(2027, 1, 5)), (date(2026, 12, 1), t))
        self.assertEqual(_window('custom', t, date(2026, 12, 5), date(2026, 12, 1)), (D, D))   # bad range → yesterday

    def test_defaults_and_regions(self):
        sc = parse({}, self.u)
        self.assertEqual((sc.region, sc.preset, sc.compare, sc.usd, sc.currency), ('all', 'yesterday', 'prev', True, 'USD'))
        self.assertEqual(sc.end, sc.today - timedelta(days=1))
        codes = [r['code'] for r in sc.regions]
        for m in ('usa', 'ca', 'uk', 'de', 'fr', 'it', 'es', 'nl', 'ae', 'sa'):
            self.assertIn(m, codes)                                    # every EU country is its own tab
        de = parse({'region': 'de'}, self.u)
        self.assertEqual((de.mps, de.usd, de.currency, de.symbol), (['de'], False, 'EUR', '€'))
        self.assertEqual(parse({'region': 'zz'}, self.u).region, 'all')
        ly = parse({'compare': 'ly', 'preset': 'custom', 'start': '2026-12-01', 'end': '2026-12-07'}, self.u)
        self.assertEqual(ly.cmp, (date(2025, 12, 2), date(2025, 12, 8)))     # 364 days back: same weekdays


class MetricsTests(Base):
    def test_late_ppc_taken_from_snapshots_and_profit_recomputed(self):
        dm('usa', D, '1000', ppc='26', cm='300')                       # rollup has not caught up yet
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=D, campaign_id='C', campaign_name='C',
                                           campaign_type='sp', spend=Decimal('120'), sales_7d=Decimal('400'))
        t = M.totals(M.daily(['usa'], D, D, False)[0])
        self.assertEqual((t['ppc'], t['ppc_sales'], t['gm'], t['tacos'], t['acos']), (120.0, 400.0, 180.0, 12.0, 30.0))
        self.assertEqual(t['paid_share'], 40.0)

    def test_usd_conversion_per_day(self):
        dm('usa', D, '100'); dm('uk', D, '100'); dm('ae', D, '367.25')
        DailyFXRate.objects.create(date=D, currency='GBP', rate_to_usd=Decimal('1.25'))
        rows, warn = M.daily(['usa', 'uk', 'ae'], D, D, True)
        self.assertAlmostEqual(M.totals(rows)['revenue'], 100 + 125 + 100, places=1)
        self.assertEqual(warn, [])
        M._CACHE.clear()
        dm('de', D, '50')
        rows, warn = M.daily(['usa', 'de'], D, D, True)                  # no EUR rate stored
        self.assertEqual(M.totals(rows)['revenue'], 100.0)
        self.assertTrue(warn and 'EUR' in warn[0])

    def test_conversion_only_over_days_with_traffic(self):
        dm('usa', D, '100', units=10, sessions=200)
        dm('usa', D - timedelta(days=1), '100', units=50, sessions=0)   # traffic not published yet
        t = M.totals(M.daily(['usa'], D - timedelta(days=1), D, False)[0])
        self.assertEqual((t['sessions'], t['cvr']), (200.0, 5.0))


class PageTests(Base):
    def test_landing_after_login(self):
        self.client.logout()
        r = self.client.post('/auth/login/', {'username': 'ceo@example.com', 'password': 'p'})
        self.assertEqual((r.status_code, r['Location']), (302, '/command-center/'))
        self.assertEqual(self.client.get('/', follow=False)['Location'], '/command-center/')
        evil = self.client.post('/auth/login/?next=https://evil.example/', {'username': 'ceo@example.com', 'password': 'p'})
        self.assertEqual((evil.status_code, evil['Location']), (302, '/command-center/'))

    def test_page_and_summary(self):
        dm('usa', D, '1000', ppc='100', cm='300'); dm('usa', D - timedelta(days=1), '800', ppc='80', cm='240')
        page = self.client.get('/command-center/').content.decode()
        for flag in ('data-mp="de"', 'data-mp="fr"', 'data-mp="nl"', 'data-mp="ae"', 'data-p="yesterday"'):
            self.assertIn(flag, page)
        with mock.patch('apps.command_center.scope.local_today', return_value=date(2026, 12, 17)):
            j = self.client.get('/command-center/api/summary/?region=usa').json()
        self.assertEqual((j['scope']['start'], j['scope']['end'], j['scope']['currency']), ('2026-12-16', '2026-12-16', 'USD'))
        k = {x['key']: x for x in j['kpis']}
        self.assertEqual((k['revenue']['value'], k['revenue']['delta'], k['gm']['value']), (1000.0, 25.0, 200.0))
        self.assertEqual(j['scorecard'][0]['mp'], 'usa')

    def test_every_widget_answers(self):
        dm('usa', D, '1000', ppc='100', cm='300')
        for key in WIDGET_CATALOG:
            for q in ({'region': 'usa'}, {'region': 'all', 'preset': '30d'}, {'region': 'de', 'compare': 'ly'}):
                r = self.client.get('/command-center/api/widget/', {'key': key, **q})
                self.assertEqual(r.status_code, 200, key)
                self.assertNotIn('error', r.json(), f'{key} {q}: {r.json().get("error")}')

    def test_old_boards_reseeded_once(self):
        UserDashboardLayout.objects.create(user=self.u, layout=[{'key': 'kpi', 'x': 0, 'y': 0, 'w': 3, 'h': 2}], version=1)
        self.client.get('/command-center/')
        lay = UserDashboardLayout.objects.get(user=self.u)
        self.assertEqual((lay.version, lay.layout), (LAYOUT_VERSION, DEFAULT_LAYOUT))
        self.client.post('/command-center/api/layout/save/', '{"layout":[{"key":"traffic","x":0,"y":0,"w":6,"h":4}]}',
                         content_type='application/json')
        self.client.get('/command-center/')
        self.assertEqual(UserDashboardLayout.objects.get(user=self.u).layout[0]['key'], 'traffic')   # kept


class SalesTrafficTests(Base):
    def test_sync_writes_traffic_only(self):
        from django.core.management import call_command
        from apps.amazon_api.models import AmazonAPIConfig
        dm('usa', D, '1000', ppc='100', cm='300')
        cfg = AmazonAPIConfig.objects.create(marketplace='usa')
        fake = {'status': 'DONE', 'report_id': 'R', 'rows': [
            {'date': D.isoformat(), 'trafficByDate': {'sessions': 1234, 'pageViews': 2000, 'unitSessionPercentage': 8.1}}]}
        with mock.patch.object(AmazonAPIConfig, 'has_sp_api_credentials', return_value=True), \
             mock.patch('apps.amazon_api.services.SPAPIClient.fetch_sales_traffic_by_date', return_value=fake):
            call_command('sync_sales_traffic', '--marketplace', 'usa', stdout=open('/dev/null', 'w'))
        m = DailyMetric.objects.get(marketplace='usa', date=D)
        self.assertEqual((m.sessions, m.page_views, float(m.conversion_rate), float(m.revenue), float(m.ppc_spend)),
                         (1234, 2000, 0.081, 1000.0, 100.0))


class RetirementAndSplitTests(Base):
    def test_ppc_analytics_redirects_to_campaigns(self):
        r = self.client.get('/dashboard/ppc/?mp=uk')
        self.assertEqual((r.status_code, r['Location']), (302, '/dashboard/campaigns/?mp=uk'))
        self.assertNotIn('PPC Analytics', self.client.get('/command-center/').content.decode())

    def test_ad_type_split(self):
        dm('usa', D, '1000', ppc='100', cm='300')
        for t, spend, sales in (('sp', 80, 300), ('sb', 15, 40), ('ff', 5, 0)):
            PPCCampaignSnapshot.objects.create(marketplace='usa', date=D, campaign_id=t, campaign_name=t, campaign_type=t,
                                               spend=Decimal(spend), sales_7d=Decimal(sales))
        with mock.patch('apps.command_center.scope.local_today', return_value=date(2026, 12, 17)):
            j = self.client.get('/command-center/api/widget/', {'key': 'ads_health', 'region': 'usa'}).json()
        bt = {x['type']: x for x in j['by_type']}
        self.assertEqual([x['type'] for x in j['by_type']], ['sp', 'sb', 'ff'])
        self.assertEqual((bt['sp']['share'], bt['sp']['acos'], bt['ff']['acos']), (80.0, 26.67, None))


class BrandAnalyticsScheduleTests(TestCase):
    def test_slot_done_and_publish_lag(self):
        from types import SimpleNamespace as NS
        from apps.amazon_api.ba_reports import n_completed_weeks
        from apps.amazon_api.management.commands.ingest_brand_analytics import slot_done
        t = date(2026, 12, 18)
        self.assertFalse(slot_done(None, date(2026, 12, 12), t))
        self.assertTrue(slot_done(NS(status='ok'), date(2026, 12, 12), t))
        self.assertFalse(slot_done(NS(status='empty_from_amazon'), date(2026, 12, 12), t))   # recent: retry
        self.assertTrue(slot_done(NS(status='empty_from_amazon'), date(2026, 11, 28), t))    # old: accept empty
        self.assertFalse(slot_done(NS(status='pending'), date(2026, 11, 28), t))
        # Sunday 13 Dec: the 6-12 Dec week has only just ended, so with a 3-day lag the newest
        # week requested is 29 Nov - 5 Dec.
        self.assertEqual(n_completed_weeks(date(2026, 12, 13) - timedelta(days=3), 1)[0],
                         (date(2026, 11, 29), date(2026, 12, 5)))

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.dashboard.global_view import build_global, resolve_window
from apps.dashboard.models import DailyFXRate, DailyMetric

D1, D2 = date(2026, 12, 10), date(2026, 12, 11)


def metric(mp, d, rev, units, ppc=0, cm=0, rev_net=None, ppc_sales=0):
    DailyMetric.objects.create(
        marketplace=mp, date=d, revenue=Decimal(rev), units=units, orders=units,
        revenue_net=Decimal(rev_net if rev_net is not None else rev),
        ppc_spend=Decimal(ppc), ppc_sales=Decimal(ppc_sales),
        contribution_margin=Decimal(cm))


class BuildGlobalTests(TestCase):
    def setUp(self):
        for d, gbp, eur in ((D1, '1.25', '1.05'), (D2, '1.30', '1.10')):
            DailyFXRate.objects.create(date=d, currency='GBP', rate_to_usd=Decimal(gbp))
            DailyFXRate.objects.create(date=d, currency='EUR', rate_to_usd=Decimal(eur))
        metric('usa', D1, '1000', 40, ppc='100', cm='300', ppc_sales='400')
        metric('usa', D2, '2000', 80, ppc='200', cm='600', ppc_sales='800')
        metric('uk', D1, '120', 5, ppc='12', cm='30', rev_net='100')      # GBP
        metric('uk', D2, '240', 10, ppc='24', cm='60', rev_net='200')
        metric('de', D2, '119', 4, ppc='10', cm='20', rev_net='100')      # EUR
        metric('fr', D2, '60', 2, rev_net='50')
        metric('ae', D2, '367.25', 3, rev_net='349.76')                    # AED peg

    def g(self, allowed=('usa', 'uk', 'de', 'fr', 'ae', 'ca'), **kw):
        return build_global(list(allowed), 'custom', start=D1, end=D2, compare=False, **kw)

    def test_converts_each_day_at_its_own_rate(self):
        d = self.g()
        uk = next(c for c in d['countries'] if c['mp'] == 'uk')
        self.assertEqual(uk['revenue_native'], 360.0)
        self.assertAlmostEqual(uk['revenue_usd'], 120 * 1.25 + 240 * 1.30, places=2)
        ae = next(c for c in d['countries'] if c['mp'] == 'ae')
        self.assertAlmostEqual(ae['revenue_usd'], 100.0, places=2)
        t = d['totals']
        self.assertEqual(t['units'], 40 + 80 + 5 + 10 + 4 + 2 + 3)
        self.assertAlmostEqual(t['revenue_usd'],
                               3000 + 462 + 119 * 1.10 + 60 * 1.10 + 100, places=1)

    def test_ratios_recomputed_from_usd_totals_ex_vat(self):
        t = self.g()['totals']
        ppc = 300 + 12 * 1.25 + 24 * 1.30 + 10 * 1.10
        rev_net = 3000 + 100 * 1.25 + 200 * 1.30 + 100 * 1.10 + 50 * 1.10 + 349.76 / 3.6725
        self.assertAlmostEqual(t['tacos'], round(ppc / rev_net * 100, 2), places=1)
        cm = 900 + 30 * 1.25 + 60 * 1.30 + 20 * 1.10
        self.assertAlmostEqual(t['gm_usd'], round(cm - ppc, 2), places=1)

    def test_groups_and_series(self):
        d = self.g()
        codes = [g['code'] for g in d['groups']]
        self.assertEqual(codes, ['usa', 'ca', 'uk', 'eu', 'ae'])
        eu = next(g for g in d['groups'] if g['code'] == 'eu')
        self.assertEqual(eu['marketplaces'], ['de', 'fr'])
        self.assertEqual(eu['units'], 6)
        self.assertEqual(d['series']['dates'], [D1.isoformat(), D2.isoformat()])
        self.assertEqual(d['series']['groups']['usa']['units'], [40, 80])
        self.assertEqual(d['series']['groups']['eu']['units'], [0, 6])
        self.assertAlmostEqual(sum(g['share_revenue'] for g in d['groups']), 100, delta=0.1)
        ca = next(c for c in d['countries'] if c['mp'] == 'ca')
        self.assertFalse(ca['has_data'])
        self.assertTrue(any('CA' in w for w in d['warnings']))

    def test_only_allowed_marketplaces_and_never_walmart(self):
        d = self.g(allowed=['usa', 'walmart'])
        self.assertEqual(d['marketplaces'], ['usa'])
        self.assertEqual(d['totals']['units'], 120)

    def test_missing_rate_excludes_money_but_counts_units(self):
        DailyFXRate.objects.filter(currency='EUR').delete()
        d = self.g()
        de = next(c for c in d['countries'] if c['mp'] == 'de')
        self.assertEqual(de['units'], 4)
        self.assertEqual(de['revenue_usd'], 0)
        self.assertTrue(any('No EUR' in w for w in d['warnings']))

    def test_margin_series(self):
        d = self.g()
        usa = d['series']['groups']['usa']
        self.assertEqual(usa['cm_usd'], [300.0, 600.0])
        self.assertEqual(usa['gm_usd'], [200.0, 400.0])
        self.assertAlmostEqual(d['series']['gm_usd'][0], d['series']['cm_usd'][0] - d['series']['ppc_usd'][0], places=2)
        self.assertEqual(len(d['series']['gm_pct']), 2)
        self.assertAlmostEqual(d['groups'][0]['gm_per_unit_usd'], 600 / 120, places=2)
        hidden = self.g(show_financials=False)
        self.assertNotIn('gm_usd', hidden['series'])
        self.assertNotIn('cm_usd', hidden['series']['groups']['usa'])

    def test_financials_hidden(self):
        t = self.g(show_financials=False)['totals']
        self.assertIsNone(t['cm_usd'])
        self.assertIsNone(t['gm_pct'])
        self.assertIsNotNone(t['tacos'])

    def test_previous_period(self):
        d = build_global(['usa'], 'custom', start=D2, end=D2)
        self.assertEqual(d['previous']['start'], D1.isoformat())
        self.assertEqual(d['previous']['totals']['units'], 40)

    def test_resolve_window(self):
        t = date(2026, 12, 15)
        self.assertEqual(resolve_window('today', t), (t, t))
        self.assertEqual(resolve_window('mtd', t), (date(2026, 12, 1), t))
        self.assertEqual(resolve_window('7d', t), (t - timedelta(days=6), t))
        self.assertEqual(resolve_window('30d', t, historical=True),
                         (t - timedelta(days=30), t - timedelta(days=1)))
        self.assertEqual(resolve_window('ytd', t, historical=True),
                         (date(2026, 1, 1), t - timedelta(days=1)))


class GlobalPageTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser('admin@example.com', 'pw', first_name='A', last_name='B')
        self.limited = U.objects.create_user(
            'ops@example.com', 'pw', first_name='O', last_name='P',
            allowed_marketplaces=['usa', 'uk'],
            perm_overrides={'can_view_dashboard': True, 'can_view_historical': True,
                            'can_view_financials': False})
        self.single = U.objects.create_user(
            'uk@example.com', 'pw', first_name='U', last_name='K',
            allowed_marketplaces=['uk'],
            perm_overrides={'can_view_dashboard': True, 'can_view_historical': True})
        metric('usa', D1, '1000', 40)
        metric('de', D1, '500', 20)

    def test_api_for_admin(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse('dashboard:api_global'),
                            {'range': 'custom', 'start': D1.isoformat(), 'end': D1.isoformat()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['totals']['units'], 60)

    def test_api_limited_user_sees_only_their_countries(self):
        self.client.force_login(self.limited)
        r = self.client.get(reverse('dashboard:api_global'),
                            {'range': 'custom', 'start': D1.isoformat(), 'end': D1.isoformat()})
        d = r.json()
        self.assertEqual(d['marketplaces'], ['usa', 'uk'])
        self.assertEqual(d['totals']['units'], 40)
        self.assertIsNone(d['totals']['cm_usd'])

    def test_api_rejects_bad_input(self):
        self.client.force_login(self.admin)
        url = reverse('dashboard:api_global')
        self.assertEqual(self.client.get(url, {'range': 'forever'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'range': 'custom', 'start': 'x'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'view': 'historical', 'range': 'today'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'view': 'historical', 'range': '90d'}).status_code, 200)

    def test_dashboard_has_global_button_not_active(self):
        self.client.force_login(self.admin)
        body = self.client.get(reverse('dashboard:index')).content.decode()
        self.assertIn("setMP('global', this)", body)
        self.assertIn('id="globalView"', body)
        self.assertNotIn('class="mp-btn active" data-mp="global"', body)

    def test_historical_global_page(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse('dashboard:historical'), {'mp': 'global', 'period': '90d'})
        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertIn('id="globalView"', body)
        self.assertIn("range: '90d', historical: true", body)

    def test_single_country_user_gets_no_global(self):
        self.client.force_login(self.single)
        body = self.client.get(reverse('dashboard:index')).content.decode()
        self.assertNotIn("setMP('global', this)", body)
        r = self.client.get(reverse('dashboard:historical'), {'mp': 'global'})
        self.assertEqual(r.status_code, 302)

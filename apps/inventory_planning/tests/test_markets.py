"""
Marketplaces vs stock pools (apps/core/markets.py): the EU pool replaces DE,
Canada sells from US stock, money is never summed across currencies, and
every inventory page renders the same tabs.
"""
from __future__ import annotations

from datetime import date, timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase

from apps.core import markets
from apps.inventory_planning import cashflow, planning
from apps.inventory_planning.models import (CashFlowEntry, DemandInput,
                                            PlanningSku, Warehouse)

mig = import_module('apps.inventory_planning.migrations.0015_region_de_to_eu')


class RegistryTests(SimpleTestCase):

    def test_pools_and_tab_order(self):
        self.assertEqual(markets.pool_codes(), ['usa', 'uk', 'eu', 'ae', 'sa'])

    def test_normalize(self):
        self.assertEqual(markets.normalize_pool('de'), 'eu')     # legacy
        self.assertEqual(markets.normalize_pool('EU'), 'eu')
        self.assertEqual(markets.normalize_pool('ca'), 'usa')    # Pan-American
        self.assertEqual(markets.normalize_pool('nl'), 'eu')
        self.assertEqual(markets.normalize_pool(''), 'usa')
        self.assertEqual(markets.normalize_pool(None), 'usa')
        self.assertEqual(markets.normalize_pool('xx'), 'usa')

    def test_pool_marketplaces(self):
        self.assertEqual(markets.pool_marketplaces('usa'), ['usa', 'ca'])
        eu = markets.pool_marketplaces('eu')
        for m in ('de', 'fr', 'it', 'es', 'nl'):
            self.assertIn(m, eu)
        self.assertNotIn('uk', eu)

    def test_same_currency_excludes_other_currencies(self):
        self.assertEqual(markets.pool_marketplaces('usa', same_currency=True),
                         ['usa'])                                  # no CAD
        eu = markets.pool_marketplaces('eu', same_currency=True)
        self.assertNotIn('se', eu)                                 # SEK
        self.assertNotIn('pl', eu)                                 # PLN
        self.assertIn('de', eu)

    def test_inventory_accounts(self):
        self.assertEqual(markets.inventory_marketplace('eu'), 'de')
        self.assertEqual(markets.inventory_marketplace('de'), 'de')
        self.assertEqual(markets.pool_for_inventory_marketplace('de'), 'eu')
        self.assertIsNone(markets.pool_for_inventory_marketplace('ca'))
        self.assertEqual(markets.pool_currency('eu'), 'EUR')

    def test_region_tabs_tag(self):
        html = Template('{% load ix_tags %}{% region_tabs %}').render(Context())
        self.assertEqual(html.count('<button'), 5)
        self.assertIn("setRegion('eu',this)", html)
        self.assertIn('🇪🇺 EU', html)
        self.assertNotIn("setRegion('de'", html)
        self.assertEqual(html.count(' active"'), 1)
        self.assertIn('id="regionSel"', html)


class PooledDemandTests(TestCase):

    def _sale(self, mp, qty, days_ago=1):
        from apps.dashboard.models import DailySkuSnapshot
        DailySkuSnapshot.objects.create(
            marketplace=mp, date=date.today() - timedelta(days=days_ago),
            sku='TWL-1', qty=qty)

    def test_eu_demand_sums_every_eu_marketplace(self):
        self._sale('de', 7)
        self._sale('fr', 7)
        self._sale('uk', 70)                     # not EU stock
        avg7 = planning._ads_windows('eu')['TWL-1'][0]
        self.assertAlmostEqual(avg7, 2.0)

    def test_canada_demand_draws_on_usa_pool(self):
        self._sale('usa', 14)
        self._sale('ca', 7)
        self.assertAlmostEqual(planning._ads_windows('usa')['TWL-1'][0], 3.0)

    def test_eu_has_a_lead_time_lane(self):
        self.assertIn('eu', planning.LEAD_LEGS)

    def test_cashflow_never_mixes_currencies(self):
        from apps.dashboard.models import AmazonPayout
        d = date.today() - timedelta(days=30)
        AmazonPayout.objects.create(marketplace='usa', month=d.replace(day=1),
                                    payout_date=d, amount=100)
        AmazonPayout.objects.create(marketplace='ca', month=d.replace(day=1),
                                    payout_date=d, amount=999)
        events = cashflow._settlement_events('usa')
        self.assertEqual([float(a) for _d, a in events], [100.0])


class MigrationTests(TestCase):

    def test_de_moves_to_eu_and_back(self):
        Warehouse.objects.create(code='FBA-DE', name='Amazon FBA DE',
                                 region='de', kind='fba')
        PlanningSku.objects.create(sku='TWL-1', region='de')
        DemandInput.objects.create(sku='TWL-1', region='de', pds=3,
                                   effective_from=date.today())
        CashFlowEntry.objects.create(region='de', date=date.today(),
                                     direction='out', amount=1,
                                     description='x')
        mig.forwards(django_apps, None)
        wh = Warehouse.objects.get()
        self.assertEqual((wh.code, wh.region, wh.name),
                         ('FBA-EU', 'eu', 'Amazon FBA EU'))
        self.assertEqual(PlanningSku.objects.get().region, 'eu')
        self.assertEqual(DemandInput.objects.get().region, 'eu')
        self.assertEqual(CashFlowEntry.objects.get().region, 'eu')
        mig.backwards(django_apps, None)
        self.assertEqual(Warehouse.objects.get().code, 'FBA-DE')
        self.assertEqual(PlanningSku.objects.get().region, 'de')

    def test_existing_eu_sku_is_not_duplicated(self):
        PlanningSku.objects.create(sku='TWL-1', region='de')
        PlanningSku.objects.create(sku='TWL-1', region='eu')
        mig.forwards(django_apps, None)                 # no IntegrityError
        self.assertEqual(PlanningSku.objects.filter(region='eu').count(), 1)


class PageTests(TestCase):
    """Every inventory page renders the five pool tabs, and an API asked for
    the legacy 'de' region answers for the EU pool."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        u = get_user_model().objects.create_superuser(
            'admin@example.com', 'pw', first_name='A', last_name='B')
        self.client.force_login(u)

    def test_pages_show_eu_tab(self):
        from django.urls import reverse
        for name in ('planner', 'runway', 'loading_plan', 'containers',
                     'receiving', 'container_history', 'cashflow',
                     'fba_transfers'):
            r = self.client.get(reverse(f'inventory_planning:{name}'))
            self.assertEqual(r.status_code, 200, name)
            body = r.content.decode()
            self.assertIn("setRegion('eu',this)", body, name)
            self.assertNotIn("setRegion('de'", body, name)
            self.assertEqual(body.count('id="regionSel"'), 1, name)

    def test_legacy_de_request_is_served_as_eu(self):
        from django.urls import reverse
        r = self.client.get(reverse('inventory_planning:api_container_history'),
                            {'region': 'de'})
        self.assertEqual(r.json()['region'], 'eu')

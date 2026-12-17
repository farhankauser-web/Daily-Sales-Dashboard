from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.dashboard.cogs_source import cogs_entries, cogs_marketplace, fx_factor
from apps.dashboard.cogs_recalc import month_cogs_unit_map
from apps.dashboard.models import COGSEntry, DailyFXRate, Product

M = date(2026, 11, 1)


class CogsSourceTests(TestCase):
    def setUp(self):
        for d, cad in ((date(2026, 11, 3), '0.70'), (date(2026, 11, 20), '0.72')):
            DailyFXRate.objects.create(date=d, currency='CAD', rate_to_usd=Decimal(cad))
        us = Product.objects.create(marketplace='usa', sku='BT4-WHT', asin='A1', title='Bath Towel - 4 Pack - White')
        de = Product.objects.create(marketplace='de', sku='BT4-WHT', asin='B1', title='Bath Towel - 4 Pack - White')
        Product.objects.create(marketplace='ca', sku='BT4-WHT', asin='A1', title='Bath Towel - 4 Pack - White')
        fr = Product.objects.create(marketplace='fr', sku='BT4-WHT', asin='B1', title='Bath Towel - 4 Pack - White')
        COGSEntry.objects.create(product=us, month=M, unit_cost=Decimal('7.10'), shipping_cost=Decimal('5.00'))
        COGSEntry.objects.create(product=de, month=M, unit_cost=Decimal('6.00'))
        COGSEntry.objects.create(product=fr, month=M, unit_cost=Decimal('99'))   # ignored by design

    def test_pool_source(self):
        self.assertEqual(cogs_marketplace('ca'), 'usa')
        self.assertEqual([cogs_marketplace(m) for m in ('fr', 'it', 'es', 'nl')], ['de'] * 4)
        for m in ('usa', 'uk', 'de', 'ae', 'sa'):
            self.assertEqual(cogs_marketplace(m), m)

    def test_canada_uses_usa_cogs_in_cad(self):
        k = fx_factor('usa', 'ca', M)                       # 1 / avg(0.70, 0.72)
        self.assertAlmostEqual(k, 1 / 0.71, places=6)
        (e,) = cogs_entries('ca', month=M)
        self.assertEqual(e.product.marketplace, 'usa')
        self.assertAlmostEqual(float(e.unit_cost), 7.10 / 0.71, places=3)
        self.assertAlmostEqual(float(e.shipping_cost), 5.00 / 0.71, places=3)
        self.assertAlmostEqual(month_cogs_unit_map('ca', M)['BT4-WHT'], 7.10 / 0.71, places=3)

    def test_eu_uses_de_cogs_unconverted(self):
        (e,) = cogs_entries('fr', month=M)
        self.assertEqual(e.product.marketplace, 'de')
        self.assertEqual(float(e.unit_cost), 6.0)
        self.assertEqual(month_cogs_unit_map('fr', M)['BT4-WHT'], 6.0)

    def test_home_marketplaces_unchanged(self):
        (e,) = cogs_entries('usa', month=M)
        self.assertIsInstance(e, COGSEntry)
        self.assertEqual(float(e.unit_cost), 7.10)

    def test_no_fx_rate_means_no_cost_not_wrong_currency(self):
        DailyFXRate.objects.all().delete()
        self.assertEqual(cogs_entries('ca', month=M), [])

    def test_form_rejects_entry_on_sourced_marketplace(self):
        from apps.dashboard.forms import COGSEntryForm
        ca = Product.objects.get(marketplace='ca')
        f = COGSEntryForm(data={'product': ca.pk, 'month': '2026-12-01', 'unit_cost': '5'})
        self.assertFalse(f.is_valid())
        self.assertIn('USA', str(f.errors['product']))


class GradeAndResellCogsTests(TestCase):
    """AMZN.GR.<parent>-<hash>-<cond> costs the same as <parent>."""

    def test_map_resolves_parent(self):
        from apps.dashboard.cogs_source import SkuCostMap, gr_parent_sku
        m = SkuCostMap({'WSH-CLT-WHT-12': 4.2, 'WSH-CLT': 1.0})
        gr = 'AMZN.GR.WSH-CLT-WHT-12-5FPIYFKB7IF1JA-LN'
        self.assertEqual(gr_parent_sku(gr, m), 'WSH-CLT-WHT-12')      # longest match wins
        self.assertEqual(m.get(gr), 4.2)
        self.assertEqual(m[gr], 4.2)
        self.assertIn(gr, m)
        self.assertNotIn('AMZN.GR.NOPE-X-LN', m)
        self.assertIsNone(m.get('OTHER'))
        self.assertEqual(m.get('OTHER', 0.0), 0.0)

    def test_month_map_and_canada(self):
        DailyFXRate.objects.create(date=date(2026, 11, 3), currency='CAD', rate_to_usd=Decimal('0.70'))
        us = Product.objects.create(marketplace='usa', sku='BT4-WHT', asin='A1', title='Bath Towel - 4 Pack - White')
        COGSEntry.objects.create(product=us, month=M, unit_cost=Decimal('7.00'))
        gr = 'AMZN.GR.BT4-WHT-8H2KQ-VG'
        self.assertAlmostEqual(month_cogs_unit_map('usa', M)[gr], 7.0)
        self.assertAlmostEqual(month_cogs_unit_map('ca', M).get(gr), 10.0, places=4)

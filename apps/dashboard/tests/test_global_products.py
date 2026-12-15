from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.dashboard.global_products import build_global_products, line_key, split_title
from apps.dashboard.models import (CampaignPrefixMap, DailyFXRate, DailyMetric,
                                   DailySkuSnapshot, PPCCampaignSnapshot,
                                   PPCProductSnapshot, Product)

D1, D2 = date(2026, 12, 10), date(2026, 12, 11)


def sku_row(mp, d, sku, qty, rev, cm, asin=''):
    DailySkuSnapshot.objects.create(marketplace=mp, date=d, sku=sku, asin=asin, qty=qty,
                                    revenue=Decimal(rev), cm=Decimal(cm))


class ProductLineTests(TestCase):
    def setUp(self):
        for d, gbp in ((D1, '1.25'), (D2, '1.30')):
            DailyFXRate.objects.create(date=d, currency='GBP', rate_to_usd=Decimal(gbp))
        Product.objects.create(marketplace='usa', sku='BT4-WHT', asin='A1', title='Bath Towel - 4 Pack - White')
        Product.objects.create(marketplace='usa', sku='BT4-GRY', asin='A2', title='Bath Towel - 4 Pack - Grey')
        Product.objects.create(marketplace='usa', sku='HT6-WHT', asin='A3', title='Hand Towel - 6 Pack - White')
        Product.objects.create(marketplace='uk', sku='UK-BT4-WHT', asin='B1', title='Bath Towel - 4 PK - White')
        sku_row('usa', D1, 'BT4-WHT', 10, '300', '90')
        sku_row('usa', D2, 'BT4-GRY', 5, '150', '45')
        sku_row('usa', D2, 'HT6-WHT', 4, '80', '20')
        sku_row('uk', D1, 'UK-BT4-WHT', 2, '60', '15')      # GBP, VAT 20%
        sku_row('usa', D2, 'MYSTERY-1', 1, '25', '5')
        # PPC: SP product report covers 50 of 100 SP campaign spend → scale ×2
        PPCProductSnapshot.objects.create(marketplace='usa', date=D1, asin='A1', sku='BT4-WHT',
                                          campaign_type='sp', spend=Decimal('30'))
        PPCProductSnapshot.objects.create(marketplace='usa', date=D2, asin='A3', sku='HT6-WHT',
                                          campaign_type='sp', spend=Decimal('20'))
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=D1, campaign_id='1',
                                           campaign_name='BT4 - exact', campaign_type='sp',
                                           spend=Decimal('100'))
        CampaignPrefixMap.objects.create(prefix='HT6', product_type='Hand Towel', pack='6 Pack')
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=D2, campaign_id='2',
                                           campaign_name='HT6-SB video', campaign_type='sb',
                                           spend=Decimal('15'))
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=D2, campaign_id='3',
                                           campaign_name='ZZZ-SD', campaign_type='sd',
                                           spend=Decimal('7'))
        DailyMetric.objects.create(marketplace='usa', date=D1, ppc_spend=Decimal('100'))
        DailyMetric.objects.create(marketplace='usa', date=D2, ppc_spend=Decimal('22'))

    def build(self, **kw):
        return build_global_products(['usa', 'uk'], 'custom', start=D1, end=D2, **kw)

    def test_title_parsing(self):
        self.assertEqual(split_title('Bath Towel - 4 Pack - White'), ('Bath Towel', '4 Pack'))
        self.assertEqual(line_key('Bath Towel', '4 Pack'), line_key('bath towel ', '4 PK'))

    def test_lines_combine_countries_in_usd(self):
        d = self.build()
        bt = next(l for l in d['lines'] if l['name'].startswith('Bath Towel'))
        self.assertEqual(bt['units'], 17)
        self.assertAlmostEqual(bt['revenue_usd'], 300 + 150 + 60 * 1.25, places=2)
        self.assertEqual(bt['marketplaces'], ['usa', 'uk'])
        self.assertAlmostEqual(bt['rev_by_group']['uk'], 75.0, places=2)
        self.assertEqual(bt['skus'], 3)
        self.assertAlmostEqual(bt['cm_usd'], 90 + 45 + 15 * 1.25, places=2)

    def test_ppc_attribution_reconciles(self):
        d = self.build()
        bt = next(l for l in d['lines'] if l['name'].startswith('Bath Towel'))
        ht = next(l for l in d['lines'] if l['name'].startswith('Hand Towel'))
        self.assertAlmostEqual(bt['ppc_usd'], 60.0, places=2)          # 30 × scale 2
        self.assertAlmostEqual(ht['ppc_usd'], 40.0 + 15.0, places=2)   # SP×2 + SB prefix
        self.assertAlmostEqual(d['ppc_total_usd'], 122.0, places=2)
        self.assertAlmostEqual(d['ppc_unattributed_usd'], 122 - 115, places=2)
        self.assertAlmostEqual(bt['gm_usd'], bt['cm_usd'] - 60, places=2)
        self.assertAlmostEqual(bt['gm_per_unit_usd'], round((bt['cm_usd'] - 60) / 17, 2), places=2)

    def test_ratios_per_region(self):
        d = self.build()
        bt = next(l for l in d['lines'] if l['name'].startswith('Bath Towel'))
        # USA: PPC 60 on revenue 450 → 13.33%; UK: no PPC on £60 → 0%
        self.assertAlmostEqual(bt['tacos_by_group']['usa'], 13.33, places=2)
        self.assertEqual(bt['tacos_by_group']['uk'], 0.0)
        self.assertIsNone(bt['tacos_by_group']['ae'])                # no sales there
        # UK GM% = CM £15 / revenue ex-VAT £50 (VAT 20%) = 30%
        self.assertAlmostEqual(bt['gm_pct_by_group']['uk'], 30.0, places=2)
        self.assertAlmostEqual(bt['gm_pct_by_group']['usa'], (135 - 60) / 450 * 100, places=2)
        self.assertAlmostEqual(bt['gm_usd_by_group']['uk'], 15 * 1.25, places=2)
        hidden = self.build(show_financials=False)
        self.assertNotIn('gm_pct_by_group', hidden['lines'][0])

    def test_lines_never_exceed_the_day_total(self):
        DailyMetric.objects.filter(date=D1).update(ppc_spend=Decimal('30'))   # total 52 < 115 attributed
        d = self.build()
        self.assertAlmostEqual(sum(l['ppc_usd'] for l in d['lines']), 52.0, places=1)
        self.assertEqual(d['ppc_unattributed_usd'], 0)

    def test_types_unmapped_and_financials(self):
        d = self.build(show_financials=False)
        self.assertEqual([t['product_type'] for t in d['types']], ['Bath Towel', 'Hand Towel'])
        self.assertEqual(d['unmapped']['units'], 1)
        self.assertIn('MYSTERY-1', d['unmapped']['sku_list'])
        self.assertTrue(d['warnings'])
        self.assertIsNone(d['lines'][0]['cm_usd'])

    def test_api_respects_allowed_countries(self):
        U = get_user_model()
        u = U.objects.create_user('uk@example.com', 'pw', first_name='U', last_name='K',
                                  allowed_marketplaces=['uk', 'ae'],
                                  perm_overrides={'can_view_dashboard': True})
        self.client.force_login(u)
        r = self.client.get(reverse('dashboard:api_global_products'),
                            {'range': 'custom', 'start': D1.isoformat(), 'end': D2.isoformat()})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual([l['units'] for l in d['lines']], [2])
        self.assertEqual(self.client.get(reverse('dashboard:api_global_products'),
                                         {'range': 'nope'}).status_code, 400)

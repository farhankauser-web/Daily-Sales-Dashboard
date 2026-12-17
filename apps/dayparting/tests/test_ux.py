"""Account-pattern fallback, custom date ranges, and page tweaks."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.dashboard.models import AmsV2CampaignHourly
from apps.dayparting import insights as ins
from apps.dayparting import recommend as rc
from apps.dayparting.recommend import recommend

from .test_phase2 import TODAY, camp, hourly


def account(cid='BIG', days=28, clicks=40):
    """A large sister campaign: midnight-2am poor (ROAS 1.5), 6-8am strong (ROAS 4.5), else 3.0."""
    end = TODAY - timedelta(days=3)
    rows = []
    for i in range(days):
        d = end - timedelta(days=i)
        for h in range(24):
            cost = Decimal(clicks)
            roas = Decimal('1.5') if h <= 2 else (Decimal('4.5') if 6 <= h <= 8 else Decimal('3'))
            rows.append(AmsV2CampaignHourly(marketplace='usa', date=d, hour=h, campaign_id=cid, ad_product='sp',
                                            clicks=clicks, impressions=500, cost=cost, sales=cost * roas, purchases=2, units=2))
    AmsV2CampaignHourly.objects.bulk_create(rows)


def thin(cid='C1', days=28):
    """1 click an hour (28 per hour-of-day, under 30), flat ROAS 2: nothing of its own to go on."""
    end = TODAY - timedelta(days=3)
    AmsV2CampaignHourly.objects.bulk_create([
        AmsV2CampaignHourly(marketplace='usa', date=end - timedelta(days=i), hour=h, campaign_id=cid, ad_product='sp',
                            clicks=1, impressions=40, cost=Decimal("1"), sales=Decimal("2"), purchases=0, units=0)
        for i in range(days) for h in range(24)])


class AccountPatternTests(TestCase):
    def setUp(self):
        rc._PATTERN_CACHE.clear()

    def test_thin_campaign_follows_account_shape(self):
        camp(); thin(); account()
        rec = recommend('usa', 'C1', days=28, today=TODAY)
        g, ev = rec['bid_grid'], rec['bid_evidence']
        self.assertIn('pattern', ev)
        self.assertEqual(ev['hours_with_evidence'], 0)              # its own hours are all thin
        self.assertLess(g[0][1], 1.0)                               # account's weak night pulls bids down
        self.assertGreater(g[0][7], g[0][12])                       # account's strong morning ranks above midday
        self.assertTrue(all(0.5 <= v <= 1.5 for r in g for v in r))

    def test_own_campaign_excluded_from_its_prior(self):
        camp(); hourly()                                            # C1 alone: no sister campaigns
        rec = recommend('usa', 'C1', days=28, today=TODAY)
        self.assertNotIn('pattern', rec['bid_evidence'])            # falls back to the original campaign-only engine
        self.assertLess(rec['bid_grid'][0][2], 1.0)

    def test_strong_own_data_outweighs_account(self):
        camp(); hourly(); account(clicks=40)
        rec = recommend('usa', 'C1', days=28, today=TODAY)
        g = rec['bid_grid']
        self.assertIn('pattern', rec['bid_evidence'])
        self.assertGreater(g[0][19], 1.0)                           # its own strong evening still wins
        self.assertLess(g[0][3], 1.0)                               # and its own dead night

    def test_opt_out(self):
        camp(); thin(); account()
        rec = recommend('usa', 'C1', days=28, today=TODAY, use_pattern=False)
        self.assertTrue(all(v == 1.0 for r in rec['bid_grid'] for v in r))


class RangeTests(TestCase):
    def test_parse_range(self):
        t = date(2026, 12, 17)
        self.assertEqual(ins.parse_range('2026-11-01', '2026-11-30', t), (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(ins.parse_range('2026-12-01', '2027-01-30', t), (date(2026, 12, 1), t))   # end clamped to today
        self.assertIsNone(ins.parse_range('2026-11-30', '2026-11-01', t))
        self.assertIsNone(ins.parse_range('2024-01-01', '2026-11-01', t))                          # over 400 days
        self.assertIsNone(ins.parse_range('', None, t))
        self.assertIsNone(ins.parse_range('junk', '2026-11-01', t))

    def test_recent_budget_window(self):
        self.assertEqual(ins.recent_budget_window(date(2026, 12, 17)), (date(2026, 12, 4), date(2026, 12, 17)))


class PageTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_superuser(email='a@example.com', password='p'))

    def test_custom_range_label_and_placements(self):
        camp(campaign_id='C', name='Camp')
        d = date(2026, 12, 10)
        for p, cost, sales in (('top', 10, 40), ('other', 1, 30)):
            AmsV2CampaignHourly.objects.create(marketplace='usa', date=d, hour=9, campaign_id='C', ad_product='sp',
                                               placement=p, cost=Decimal(cost), clicks=5, sales=Decimal(sales), purchases=1)
        j = self.client.get('/dayparting/api/campaign/usa/C/?start=2026-12-09&end=2026-12-11').json()
        self.assertEqual((j['start'], j['end'], j['custom']), ('2026-12-09', '2026-12-11', True))
        self.assertEqual(j['totals']['cost'], 11.0)
        self.assertEqual({x['p'] for x in j['placements']}, {'top'})                  # 'other' left out of the chart
        self.assertEqual(j['settings']['strategy_label'], 'Dynamic bids – down only')
        self.assertEqual(len(j['budget_out']['window']), 2)
        o = self.client.get('/dayparting/api/overview/?mp=usa&start=2026-12-09&end=2026-12-11').json()
        self.assertTrue(o['custom']); self.assertNotIn('other', o['placements'])
        # bad range falls back to the preset
        j = self.client.get('/dayparting/api/campaign/usa/C/?start=2026-12-11&end=2026-12-01&days=14').json()
        self.assertFalse(j['custom'])
        page = self.client.get('/dayparting/campaign/usa/C/?start=2026-12-09&end=2026-12-11').content.decode()
        self.assertIn('start=2026-12-09&amp;end=2026-12-11', page)                   # range kept in the back link
        self.assertLess(page.index('id="scCard"'), page.index('id="dpPlc"'))           # schedule above placements
        self.assertLess(page.index('id="dpHeat"'), page.index('id="scCard"'))          # and below performance

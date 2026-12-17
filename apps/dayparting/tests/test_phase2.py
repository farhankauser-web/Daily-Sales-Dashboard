import json
from datetime import date, datetime, timedelta, timezone as dtz
from decimal import Decimal

from django.test import TestCase

from apps.dashboard.models import AmsV2CampaignHourly, CampaignProfitDaily
from apps.dayparting import exposure as ex
from apps.dayparting.conflicts import blocking, check
from apps.dayparting.models import AdsBidEntity, AdsBudgetRule, AdsCampaign, DaypartSchedule
from apps.dayparting.recommend import recommend, save_recommendation
from apps.dayparting.schedules import ScheduleError, as_json, next_change, save_draft

NOW = datetime(2026, 12, 17, tzinfo=dtz.utc)
TODAY = date(2026, 12, 20)


def camp(**kw):
    base = dict(marketplace='usa', ad_product='sp', campaign_id='C1', name='SP Bath', state='enabled',
                budget=Decimal('100'), bidding_strategy='LEGACY_FOR_SALES', placement_top=50, placement_rest=0,
                placement_product=0, synced_at=NOW)
    base.update(kw)
    return AdsCampaign.objects.create(**base)


def hourly(days=28, cid='C1'):
    """Evening hours (18-21) convert well, night hours (1-4) waste spend, everything else average."""
    end = TODAY - timedelta(days=3)
    rows = []
    for i in range(days):
        d = end - timedelta(days=i)
        for h in range(24):
            clicks, cost = 10, Decimal('10')
            sales = Decimal('60') if 18 <= h <= 21 else (Decimal('0') if 1 <= h <= 4 else Decimal('30'))
            orders = 2 if sales == 60 else (0 if not sales else 1)
            rows.append(AmsV2CampaignHourly(marketplace='usa', date=d, hour=h, campaign_id=cid, ad_product='sp',
                                            clicks=clicks, impressions=200, cost=cost, sales=sales, purchases=orders, units=orders))
    AmsV2CampaignHourly.objects.bulk_create(rows)


class ExposureTests(TestCase):
    def test_down_only_vs_up_and_down(self):
        c = camp(audience_adjustments=[{'percentage': 20}])
        x = ex.exposure(c, Decimal('1.00'), 1.2)
        self.assertEqual(x['pulse_bid'], 1.2)                       # base x multiplier, never compounding
        top = next(r for r in x['by_placement'] if r['placement'] == 'top')
        self.assertEqual(top['ceiling'], 2.16)                      # 1.20 x 1.5 x 1.2 x 1.0
        c.bidding_strategy = 'AUTO_FOR_SALES'
        top = next(r for r in ex.exposure(c, Decimal('1.00'), 1.2)['by_placement'] if r['placement'] == 'top')
        self.assertEqual(top['ceiling'], 4.32)                      # x 2.0 dynamic headroom
        c.bidding_strategy = 'RULE_BASED'
        self.assertIsNone(ex.exposure(c, Decimal('1.00'), 1.2)['max_ceiling'])


class RecommendTests(TestCase):
    def test_grid_shape_and_direction(self):
        camp(); hourly()
        CampaignProfitDaily.objects.create(marketplace='usa', date=TODAY - timedelta(days=5), campaign_id='C1',
                                           source_ad_type='sp', spend=Decimal('100'), ad_revenue=Decimal('1000'),
                                           contribution_margin=Decimal('300'), gross_profit=Decimal('200'))
        rec = recommend('usa', 'C1', days=28, today=TODAY)
        g = rec['bid_grid']
        self.assertEqual((len(g), len(g[0])), (7, 24))
        self.assertGreater(g[0][19], 1.0)                           # strong evening hour goes up
        self.assertLess(g[0][2], 1.0)                               # dead night hour goes down
        self.assertTrue(all(0.5 <= v <= 1.5 for r in g for v in r))
        self.assertEqual(rec['pause_hours'], [1, 2, 3, 4])          # 40 clicks, 0 orders, 4% of spend each
        self.assertEqual(rec['profit']['break_even_acos'], 30.0)
        # spend-neutral: spend-weighted average multiplier ~1
        avg = sum(v for r in g for v in r) / 168
        self.assertAlmostEqual(avg, 1.0, delta=0.05)
        s = save_recommendation('usa', 'C1', rec)
        self.assertEqual((s.status, s.version, s.use_bids, s.use_pause), ('recommended', 1, True, False))
        s2 = save_recommendation('usa', 'C1', rec)
        s.refresh_from_db()
        self.assertEqual((s.status, s2.version), ('superseded', 2))

    def test_thin_data_stays_neutral(self):
        camp()
        AmsV2CampaignHourly.objects.create(marketplace='usa', date=TODAY - timedelta(days=5), hour=20, campaign_id='C1',
                                           ad_product='sp', clicks=5, cost=Decimal('5'), sales=Decimal('50'), purchases=1)
        rec = recommend('usa', 'C1', days=28, today=TODAY)
        self.assertTrue(all(v == 1.0 for r in rec['bid_grid'] for v in r))
        self.assertTrue(rec['warnings'])


class ConflictTests(TestCase):
    def test_blocks_and_warnings(self):
        c = camp(bidding_strategy='RULE_BASED')
        AdsBidEntity.objects.create(marketplace='usa', ad_product='sp', entity_type='keyword', entity_id='K', campaign_id='C1',
                                    state='enabled', bid=Decimal('1'), synced_at=NOW)
        AdsBudgetRule.objects.create(marketplace='usa', ad_product='sp', campaign_id='C1', rule_id='R', name='KT rule',
                                     rule_type='PERFORMANCE', status='ACTIVE', increase_pct=Decimal('100'), synced_at=NOW)
        s = DaypartSchedule(marketplace='usa', ad_product='sp', campaign_id='C1', use_bids=True, use_budget=True)
        codes = {f['code']: f['level'] for f in check(s)}
        self.assertEqual(codes['rule_based_bidding'], 'block')
        self.assertEqual(codes['budget_rule'], 'block')
        self.assertTrue(blocking(check(s)))
        c.bidding_strategy, c.end_date = 'AUTO_FOR_SALES', date(2026, 1, 1); c.save()
        s.use_budget = False
        codes = {f['code']: f['level'] for f in check(s, today=TODAY)}
        self.assertEqual((codes['dynamic_up'], codes['budget_rule_present'], codes['ended']), ('warn', 'warn', 'block'))


class DraftTests(TestCase):
    def setUp(self):
        camp()
        AdsBidEntity.objects.create(marketplace='usa', ad_product='sp', entity_type='keyword', entity_id='K', campaign_id='C1',
                                    label='bath towels', state='enabled', bid=Decimal('1.00'), synced_at=NOW)

    def data(self, **kw):
        d = {'use_bids': True, 'bid_grid': [[1.0] * 24 for _ in range(7)], 'min_multiplier': 0.5, 'max_multiplier': 1.5}
        d.update(kw)
        return d

    def test_validation(self):
        bad = [[1.0] * 24 for _ in range(7)]; bad[2][3] = 1.8
        with self.assertRaises(ScheduleError):
            save_draft('usa', 'C1', self.data(bid_grid=bad), 'f@x')
        with self.assertRaises(ScheduleError):
            save_draft('usa', 'C1', self.data(use_budget=True, topup_plan=[{'from_hour': 15, 'amount': 20}] * 7), 'f@x')
        with self.assertRaises(ScheduleError):
            save_draft('usa', 'C1', self.data(bid_grid=[[1.0] * 23] * 7), 'f@x')
        s = save_draft('usa', 'C1', self.data(use_budget=True, topup_plan=[{'from_hour': 15, 'amount': 20}] * 7,
                                              topup_daily_cap=30, topup_monthly_cap=400), 'f@x')
        self.assertEqual((s.status, s.created_by, float(s.topup_daily_cap)), ('draft', 'f@x', 30.0))

    def test_next_change_and_api(self):
        g = [[1.0] * 24 for _ in range(7)]; g[3][20] = 1.3                 # Thu 20:00
        s = save_draft('usa', 'C1', self.data(bid_grid=g), 'f@x')
        nc = next_change(s, now=datetime(2026, 12, 17, 18, 0, tzinfo=dtz.utc))  # Thu 10:00 PST
        self.assertEqual((nc['weekday'], nc['hour'], nc['in_hours'], nc['multiplier']), (3, 20, 10, 1.3))
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_superuser(email='a@x.com', password='p'))
        j = self.client.get('/dayparting/api/schedule/usa/C1/').json()
        self.assertEqual(j['schedule']['status'], 'draft')
        self.assertEqual(j['exposure']['rows'][0]['base_bid'], 1.0)
        self.assertFalse(j['execution_enabled'])
        r = self.client.post('/dayparting/api/schedule/usa/C1/save/', data=json.dumps(self.data(min_multiplier=2)),
                             content_type='application/json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get('/dayparting/campaign/usa/C1/').status_code, 200)

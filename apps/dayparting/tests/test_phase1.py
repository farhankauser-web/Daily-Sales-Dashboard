from datetime import date, datetime, timezone as dtz
from decimal import Decimal

from django.test import TestCase, override_settings

from apps.dashboard.models import AmsV2CampaignHourly, PPCCampaignHourlySnapshot
from apps.dayparting import ads_cm, insights as ins
from apps.dayparting.models import AdsBidEntity, AdsBudgetUsage, AdsCampaign, AdsSettingChange
from apps.dayparting.sync import poll_budget_usage, sync_settings

# Shapes as returned by the live API on 2026-12-17
SP_CAMP = {"budget": {"budget": 200.0, "budgetType": "DAILY"}, "campaignId": "3688209233003", "name": "SP Bath",
           "dynamicBidding": {"placementBidding": [{"percentage": 30, "placement": "PLACEMENT_REST_OF_SEARCH"}],
                              "shopperCohortBidding": [{"percentage": 55, "shopperCohortType": "AUDIENCE_SEGMENT"}],
                              "strategy": "LEGACY_FOR_SALES"}, "state": "ENABLED", "startDate": "2025-01-02"}
SB_CAMP = {"bidding": {"bidOptimization": True, "bidOptimizationStrategy": "MAXIMIZE_IMMEDIATE_SALES"}, "budget": 60.0,
           "budgetType": "DAILY", "campaignId": "11120001823731", "name": "4BTH-TWL-VDO-WHT", "state": "ENABLED",
           "startDate": "2022-09-03", "portfolioId": "214307256337081"}
SD_CAMP = {"campaignId": 261740738857299, "name": "6HNDTWL-SD", "state": "enabled", "costType": "vcpm",
           "budget": 30.0, "budgetType": "daily", "startDate": "20260505"}


class FakeClient:
    def __init__(self, camps, ents=(), errors=(), usage=None):
        self._c, self._e, self._err, self._u = camps, list(ents), list(errors), usage or {}

    def campaigns(self):
        return [dict(c) for c in self._c], list(getattr(self, 'camp_errors', []))

    def bid_entities(self):
        return [dict(e) for e in self._e], list(self._err)

    def budget_usage(self, ap, ids):
        return [u for u in self._u.get(ap, []) if u['campaign_id'] in ids]


class NormaliseTests(TestCase):
    def test_campaigns(self):
        sp, sb, sd = ads_cm.norm_sp_campaign(SP_CAMP), ads_cm.norm_sb_campaign(SB_CAMP), ads_cm.norm_sd_campaign(SD_CAMP)
        self.assertEqual((sp['state'], sp['budget'], sp['placement_rest'], sp['placement_top']), ('enabled', Decimal('200.00'), 30, 0))
        self.assertEqual(sp['audience_adjustments'][0]['percentage'], 55)
        self.assertEqual((sb['ad_product'], sb['bidding_strategy'], sb['portfolio_id']), ('sb', 'MAXIMIZE_IMMEDIATE_SALES', '214307256337081'))
        self.assertEqual((sd['campaign_id'], sd['start_date']), ('261740738857299', date(2026, 5, 5)))

    def test_bids(self):
        k = ads_cm.norm_sp_keyword({"adGroupId": "1", "bid": 2.0, "campaignId": "9", "keywordId": "5",
                                    "keywordText": "bath towels", "matchType": "EXACT", "state": "ENABLED"})
        t = ads_cm.norm_sd_target({"adGroupId": 3, "bid": 1.0, "expression": [{"type": "asinCategorySameAs", "value": "37"}],
                                   "resolvedExpression": [{"type": "asinCategorySameAs", "value": "Bath Towel Sets"}],
                                   "state": "enabled", "targetId": 20, "campaignId": 28})
        self.assertEqual((k['entity_type'], k['bid'], k['match_type']), ('keyword', Decimal('2.00'), 'exact'))
        self.assertEqual((t['entity_id'], t['label']), ('20', 'asinCategorySameAs=Bath Towel Sets'))


class SyncTests(TestCase):
    def test_first_sync_then_changes(self):
        kw = ads_cm.norm_sp_keyword({"adGroupId": "1", "bid": 1.0, "campaignId": "3688209233003", "keywordId": "5",
                                     "keywordText": "x", "matchType": "EXACT", "state": "ENABLED"})
        camps = [ads_cm.norm_sp_campaign(SP_CAMP), ads_cm.norm_sd_campaign(SD_CAMP)]
        sync_settings('usa', FakeClient(camps, [kw]))
        self.assertEqual(AdsCampaign.objects.count(), 2)
        self.assertEqual(AdsSettingChange.objects.count(), 0)          # first sight is not a change
        self.assertEqual(AdsCampaign.objects.get(campaign_id='3688209233003').last_change_source, 'first_seen')

        sp2 = ads_cm.norm_sp_campaign({**SP_CAMP, 'budget': {'budget': 250.0, 'budgetType': 'DAILY'}})
        kw2 = dict(kw, bid=Decimal('1.20'))
        r = sync_settings('usa', FakeClient([sp2], [kw2]))            # SD campaign gone -> archived
        ch = {(c.entity_type, c.field): c for c in AdsSettingChange.objects.all()}
        self.assertEqual((ch[('campaign', 'budget')].old_value, ch[('campaign', 'budget')].new_value), ('200.00', '250.00'))
        self.assertEqual(ch[('campaign', 'budget')].source, 'manual')
        self.assertEqual(ch[('keyword', 'bid')].new_value, '1.20')
        self.assertEqual(AdsCampaign.objects.get(campaign_id='261740738857299').state, 'archived')
        self.assertEqual(r['campaigns']['changes'], 2)
        sync_settings('usa', FakeClient([sp2], [kw2]))                 # no change -> no rows
        self.assertEqual(AdsSettingChange.objects.count(), 3)

    def test_failed_family_is_not_archived(self):
        kw = ads_cm.norm_sp_keyword({"adGroupId": "1", "bid": 1.0, "campaignId": "c", "keywordId": "5",
                                     "keywordText": "x", "matchType": "EXACT", "state": "ENABLED"})
        sync_settings('usa', FakeClient([], [kw]))
        sync_settings('usa', FakeClient([], [], errors=['sp keywords: 500']))
        self.assertEqual(AdsBidEntity.objects.get().state, 'enabled')

    def test_budget_usage_and_out_hour(self):
        sync_settings('usa', FakeClient([ads_cm.norm_sp_campaign(SP_CAMP)]))
        u = {'sp': [{'campaign_id': '3688209233003', 'budget': Decimal('200'), 'usage_pct': Decimal('101.5'), 'usage_updated_at': None}]}
        n = poll_budget_usage('usa', FakeClient([], usage=u), now=datetime(2026, 12, 10, 3, 0, tzinfo=dtz.utc))  # 19:00 PST on 9 Dec
        self.assertEqual(n, 1)
        bo = ins.budget_out('usa', date(2026, 12, 9), date(2026, 12, 10))
        self.assertEqual(bo['3688209233003']['median_out_hour'], 19)


@override_settings(AMS_V2_HOURLY_FROM='2026-12-09')
class InsightTests(TestCase):
    def test_v1_before_cutover_v2_after_and_confidence(self):
        PPCCampaignHourlySnapshot.objects.create(marketplace='usa', date=date(2026, 12, 7), hour=20, campaign_id='C',
                                                 campaign_type='sp', spend=Decimal('10'), clicks=40, sales_7d=Decimal('50'),
                                                 orders_7d=2, source='ams')
        AmsV2CampaignHourly.objects.create(marketplace='usa', date=date(2026, 12, 7), hour=20, campaign_id='C',
                                           ad_product='sp', cost=Decimal('9'), clicks=39)          # ignored: v1 covers the day
        AmsV2CampaignHourly.objects.create(marketplace='usa', date=date(2026, 12, 10), hour=20, campaign_id='C',
                                           ad_product='sp', placement='top', cost=Decimal('5'), clicks=10,
                                           sales=Decimal('40'), purchases=1)
        rows = list(ins.hourly_rows('usa', date(2026, 12, 1), date(2026, 12, 14)))
        self.assertEqual(sorted(float(r['cost']) for r in rows), [5.0, 10.0])
        g = ins.grid(rows, by_weekday=False)[(None, 20)]
        self.assertEqual((g['cost'], g['clicks'], g['confidence'], g['roas']), (15.0, 50, 'medium', 6.0))
        plc = list(ins.hourly_rows('usa', date(2026, 12, 1), date(2026, 12, 14), by_placement=True))
        self.assertEqual([(r['placement'], float(r['cost'])) for r in plc], [('top', 5.0)])


class ViewTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        U = get_user_model()
        self.u = U.objects.create_superuser(email='a@example.com', password='p')
        self.client.force_login(self.u)

    def test_pages_render(self):
        AdsCampaign.objects.create(marketplace='usa', ad_product='sp', campaign_id='C', name='Camp', state='enabled',
                                   synced_at=datetime(2026, 12, 17, tzinfo=dtz.utc))
        for url in ('/dayparting/?mp=usa', '/dayparting/api/overview/?mp=usa&days=14',
                    '/dayparting/campaign/usa/C/', '/dayparting/api/campaign/usa/C/?days=28'):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        self.assertEqual(self.client.get('/dayparting/?mp=de').status_code, 404)


class CampaignFamilyFailureTests(TestCase):
    def test_failed_type_left_alone(self):
        sb = ads_cm.norm_sb_campaign(SB_CAMP)
        sync_settings('usa', FakeClient([sb, ads_cm.norm_sp_campaign(SP_CAMP)]))
        fc = FakeClient([ads_cm.norm_sp_campaign(SP_CAMP)])
        fc.camp_errors = ['sb: POST /sb/v4/campaigns/list -> 400']
        r = sync_settings('usa', fc)
        self.assertEqual(AdsCampaign.objects.get(campaign_id=SB_CAMP['campaignId']).state, 'enabled')
        self.assertEqual(r['campaign_errors'], fc.camp_errors)
        self.assertEqual(AdsSettingChange.objects.count(), 0)

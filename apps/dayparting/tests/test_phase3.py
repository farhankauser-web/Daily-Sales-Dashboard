import copy
from datetime import date, datetime, timedelta, timezone as dtz
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from apps.dashboard.models import Alert, AmsV2CampaignHourly
from apps.dayparting import executor as ex
from apps.dayparting.ads_cm import campaign_payload
from apps.dayparting.models import (AdsBidEntity, AdsCampaign, AdsSettingChange, DaypartBase, DaypartChange,
                                    DaypartControl, DaypartSchedule, DaypartTopup)

ex.VERIFY_WAIT = 0
THU_10 = datetime(2026, 12, 17, 18, 0, tzinfo=dtz.utc)       # Thu 10:00 PST
H = timedelta(hours=1)


class FakeAmazon:
    """A tiny in-memory Amazon: campaigns and bids, with optional rejections."""
    def __init__(self):
        self.camp = {'C1': {'ad_product': 'sp', 'campaign_id': 'C1', 'name': 'SP Bath', 'state': 'enabled',
                            'budget': Decimal('100.00'), 'budget_type': 'daily', 'bidding_strategy': 'LEGACY_FOR_SALES',
                            'placement_top': 50, 'placement_rest': 0, 'placement_product': 0, 'end_date': None,
                            'raw': {'dynamicBidding': {'strategy': 'LEGACY_FOR_SALES',
                                                       'placementBidding': [{'placement': 'PLACEMENT_TOP', 'percentage': 50}],
                                                       'shopperCohortBidding': [{'percentage': 20}]}}}}
        self.bids = {'K1': {'ad_product': 'sp', 'entity_type': 'keyword', 'entity_id': 'K1', 'campaign_id': 'C1',
                            'ad_group_id': 'G', 'label': 'bath towels', 'match_type': 'exact', 'state': 'enabled',
                            'bid': Decimal('1.00')}}
        self.reject = set()            # ids to reject
        self.silent = set()            # ids Amazon "accepts" but doesn't change
        self.calls = []

    def campaigns_by_id(self, ap, ids):
        return [copy.deepcopy(self.camp[i]) for i in ids if i in self.camp]

    def bids_by_campaign(self, ap, ids):
        return [copy.deepcopy(b) for b in self.bids.values() if b['campaign_id'] in ids]

    def update(self, ap, et, items):
        self.calls.append((ap, et, copy.deepcopy(items)))
        out = {}
        for it in items:
            i = str(it['id'])
            if i in self.reject:
                out[i] = (False, 'INVALID_ARGUMENT: bid too high'); continue
            if i not in self.silent:
                if et == 'campaign':
                    c = self.camp[i]
                    if 'budget' in it: c['budget'] = Decimal(str(it['budget']['budget']))
                    if 'state' in it: c['state'] = it['state'].lower()
                    if 'dynamicBidding' in it:
                        c['raw']['dynamicBidding'] = it['dynamicBidding']
                        m = {x['placement']: x['percentage'] for x in it['dynamicBidding']['placementBidding']}
                        c['placement_top'] = m.get('PLACEMENT_TOP', 0); c['placement_rest'] = m.get('PLACEMENT_REST_OF_SEARCH', 0)
                        c['placement_product'] = m.get('PLACEMENT_PRODUCT_PAGE', 0)
                else:
                    self.bids[i]['bid'] = Decimal(str(it['bid']))
            out[i] = (True, '')
        return out


def grid(v=1.0):
    return [[v] * 24 for _ in range(7)]


class ExecutorBase(TestCase):
    def setUp(self):
        self.amz = FakeAmazon()
        AdsCampaign.objects.create(marketplace='usa', ad_product='sp', campaign_id='C1', name='SP Bath', state='enabled',
                                   budget=Decimal('100'), bidding_strategy='LEGACY_FOR_SALES', synced_at=THU_10)
        AdsBidEntity.objects.create(marketplace='usa', ad_product='sp', entity_type='keyword', entity_id='K1',
                                    campaign_id='C1', state='enabled', bid=Decimal('1.00'), synced_at=THU_10)
        ctl = DaypartControl.get(); ctl.execution_enabled, ctl.dry_run = True, False; ctl.save()
        g = grid(); g[3][10] = 1.2; g[3][11] = 1.5; g[3][12] = 0.8
        self.s = DaypartSchedule.objects.create(marketplace='usa', ad_product='sp', campaign_id='C1', status='draft',
                                                use_bids=True, bid_grid=g)

    def activate(self, now=THU_10):
        return ex.activate(self.s, 'farhan@x', self.amz, now=now)

    def tick(self, now, force=True):
        r = ex.run_marketplace('usa', self.amz, now=now, force=force)
        self.s.refresh_from_db()
        return r


class BidTests(ExecutorBase):
    def test_base_times_multiplier_never_compounds(self):
        r = self.activate()
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.20'))           # 1.00 x 1.2
        self.assertEqual(r['first_run'], {'applied': 1})
        ch = DaypartChange.objects.get()
        self.assertEqual((ch.before_value, ch.target_value, ch.confirmed_value, ch.status), ('1.00', '1.20', '1.20', 'applied'))
        self.assertEqual(AdsBidEntity.objects.get().last_change_source, 'pulse')
        self.assertTrue(AdsSettingChange.objects.filter(source='pulse', new_value='1.20').exists())
        self.tick(THU_10)                                                      # same hour again: nothing to do
        self.assertEqual(DaypartChange.objects.count(), 1)
        self.tick(THU_10 + H)                                                  # 11:00 -> 1.5 x BASE, not 1.5 x 1.2
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.50'))
        self.tick(THU_10 + 2 * H)                                              # 12:00 -> 0.8
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('0.80'))

    def test_manual_edit_becomes_new_base(self):
        self.activate()
        self.amz.bids['K1']['bid'] = Decimal('2.00')                          # edited in Amazon at 1.2x hour
        self.tick(THU_10 + H)                                                  # 1.5x of new base 2.00
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('3.00'))
        b = DaypartBase.objects.get(entity_id='K1')
        self.assertEqual((b.base_value, b.updated_from), ('2.00', 'manual_edit'))

    def test_duplicate_run_skipped(self):
        self.activate()
        self.assertEqual(ex.run_marketplace('usa', self.amz, now=THU_10 + H)['applied'], 1)
        self.assertEqual(ex.run_marketplace('usa', self.amz, now=THU_10 + H + timedelta(minutes=20)),
                         {'skipped': 'already ran this hour'})

    def test_failures_alert_then_pause_and_restore(self):
        self.activate()
        self.amz.reject.add('K1')
        self.tick(THU_10 + H)
        self.assertEqual(DaypartChange.objects.filter(status='failed').count(), 1)
        self.assertEqual((self.s.status, self.s.fail_streak), ('active', 1))
        self.assertTrue(Alert.objects.filter(title__startswith='Dayparting change failed').exists())
        self.tick(THU_10 + 2 * H)
        self.assertEqual((self.s.status, self.s.restore_pending), ('paused', True))
        self.assertTrue(Alert.objects.filter(title__startswith='Dayparting schedule paused').exists())
        self.amz.reject.clear()
        self.tick(THU_10 + 3 * H)                                              # restore to base
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.00'))
        self.assertFalse(self.s.restore_pending)

    def test_verify_catches_silent_rejection(self):
        self.amz.silent.add('K1')
        self.activate()
        self.assertEqual(DaypartChange.objects.get().status, 'verify_failed')

    def test_kill_switch_restores(self):
        self.activate()
        ctl = DaypartControl.get(); ctl.execution_enabled = False; ctl.save()
        self.tick(THU_10 + H)
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.00'))
        self.assertEqual(DaypartChange.objects.order_by('-id').first().lever, 'restore')

    def test_dry_run_sends_nothing(self):
        ctl = DaypartControl.get(); ctl.dry_run = True; ctl.save()
        self.activate()
        self.assertEqual(self.amz.calls, [])
        self.assertEqual(DaypartChange.objects.get().status, 'dry_run')
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.00'))

    def test_spend_ceiling_pauses(self):
        self.activate()
        ctl = DaypartControl.get(); ctl.daily_spend_ceiling = {'usa': 50}; ctl.save()
        AmsV2CampaignHourly.objects.create(marketplace='usa', date=date(2026, 12, 17), hour=9, campaign_id='C1',
                                           ad_product='sp', cost=Decimal('60'))
        self.tick(THU_10 + H)
        self.assertEqual(self.s.status, 'paused')
        self.assertEqual(self.amz.bids['K1']['bid'], Decimal('1.00'))


class PauseTests(ExecutorBase):
    def setUp(self):
        super().setUp()
        p = [[False] * 24 for _ in range(7)]; p[3][11] = True; p[3][12] = True
        self.s.use_pause, self.s.pause_grid = True, p
        self.s.save()

    def test_pulse_pauses_and_reenables_only_its_own(self):
        self.activate()
        self.tick(THU_10 + H)
        self.assertEqual((self.amz.camp['C1']['state'], self.s.pulse_paused_campaign), ('paused', True))
        self.tick(THU_10 + 3 * H)                                              # 13:00 window over
        self.assertEqual((self.amz.camp['C1']['state'], self.s.pulse_paused_campaign), ('enabled', False))

    def test_manual_pause_wins(self):
        self.activate()
        self.amz.camp['C1']['state'] = 'paused'                               # paused in Amazon, not by Pulse
        self.tick(THU_10 + 3 * H)
        self.assertEqual(self.amz.camp['C1']['state'], 'paused')              # never re-enabled
        self.assertIn('paused outside Pulse', self.s.last_run_note)

    def test_manual_enable_during_window_not_repaused(self):
        self.activate()
        self.tick(THU_10 + H)                                                  # Pulse pauses at 11:00
        self.amz.camp['C1']['state'] = 'enabled'                              # someone switches it back on
        self.tick(THU_10 + 2 * H)                                              # 12:00 still in window
        self.assertEqual(self.amz.camp['C1']['state'], 'enabled')
        self.assertTrue(self.s.pause_suppressed)

    def test_archived_never_enabled(self):
        self.activate()
        self.tick(THU_10 + H)
        self.amz.camp['C1']['state'] = 'archived'
        self.tick(THU_10 + 3 * H)
        self.assertEqual(self.amz.camp['C1']['state'], 'archived')


class TopupTests(ExecutorBase):
    def setUp(self):
        super().setUp()
        self.s.use_bids = False
        self.s.use_budget = True
        self.s.topup_plan = [{'from_hour': 11, 'amount': 40}] * 7
        self.s.topup_daily_cap, self.s.topup_monthly_cap = Decimal('50'), Decimal('70')
        self.s.save()

    def test_once_per_day_no_stacking_and_reset(self):
        self.activate()
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('100.00'))   # 10:00: before from_hour
        self.tick(THU_10 + H)
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('140.00'))
        self.tick(THU_10 + 2 * H)
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('140.00'))   # not 180
        self.assertEqual(DaypartTopup.objects.count(), 1)
        self.tick(THU_10 + 15 * H)                                            # Fri 01:00 PST: new ads day, before 11
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('100.00'))
        self.tick(THU_10 + 25 * H)                                            # Fri 11:00: monthly cap 70 leaves 30
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('130.00'))

    def test_manual_budget_edit_cancels_topup(self):
        self.activate()
        self.tick(THU_10 + H)
        self.amz.camp['C1']['budget'] = Decimal('120.00')
        self.tick(THU_10 + 2 * H)
        self.assertEqual(self.amz.camp['C1']['budget'], Decimal('120.00'))
        self.assertEqual(DaypartBase.objects.get(field='budget').base_value, '120.00')


class PayloadTests(TestCase):
    def test_placement_update_keeps_strategy_and_audiences(self):
        raw = FakeAmazon().camp['C1']['raw']
        p = campaign_payload('sp', raw, {'placement_top': 80, 'budget': '120.00', 'state': 'paused'})
        self.assertEqual(p['budget'], {'budget': 120.0, 'budgetType': 'DAILY'})
        self.assertEqual(p['state'], 'PAUSED')
        self.assertEqual(p['dynamicBidding']['strategy'], 'LEGACY_FOR_SALES')
        self.assertEqual(p['dynamicBidding']['shopperCohortBidding'], [{'percentage': 20}])
        self.assertEqual(p['dynamicBidding']['placementBidding'], [{'placement': 'PLACEMENT_TOP', 'percentage': 80}])
        self.assertEqual(raw['dynamicBidding']['placementBidding'][0]['percentage'], 50)     # input not mutated

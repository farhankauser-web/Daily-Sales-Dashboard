from datetime import date
from io import StringIO
from types import SimpleNamespace as NS

from django.test import TestCase

from apps.amazon_api.management.commands import ingest_brand_analytics as iba
from apps.dashboard.completeness import log_sync
from apps.dashboard.models import AdsDataSyncLog

NA, EU = 'https://na', 'https://eu'
WS, WE = date(2026, 11, 29), date(2026, 12, 5)


class FakeClock:
    def __init__(self):
        self.t, self.slept = 0.0, []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 1))
        self.t += s


class PacerTests(TestCase):
    def test_spacing_is_per_region(self):
        c = FakeClock()
        p = iba.Pacer(65, 61, clock=c.clock, sleep=c.sleep)
        p.before_download(NA)
        p.before_download(EU)          # other region: no wait
        self.assertEqual(c.slept, [])
        p.before_download(NA)          # same region: waits the full gap
        self.assertEqual(c.slept, [61.0])
        c.t += 100
        p.before_submit(NA)
        p.before_submit(NA)
        self.assertEqual(c.slept, [61.0, 65.0])

    def test_rate_limit_detection(self):
        self.assertTrue(iba.is_rate_limited(Exception('429 Client Error: Too Many Requests')))
        self.assertTrue(iba.is_rate_limited('download failed: QuotaExceeded'))
        self.assertFalse(iba.is_rate_limited(Exception('400 Bad Request')))


class OrderTests(TestCase):
    def test_built_reports_first_then_newest_week_interleaved_by_region(self):
        old, new = date(2026, 11, 22), date(2026, 11, 29)
        t = lambda mp, asin, sun, pos: (mp, 'ba_search_query', asin, sun, sun, pos)
        tasks = [t('usa', 'A', old, 0), t('usa', 'B', new, 1), t('uk', 'C', new, 0),
                 t('de', 'D', new, 0), t('uk', 'E', old, 1)]
        pending = {('uk', 'ba_search_query', 'E', old)}
        region = {'usa': NA, 'uk': EU, 'de': EU}
        out = [x[2] for x in iba.order_tasks(tasks, pending, region_of=region.get)]
        self.assertEqual(out[0], 'E')                 # built report collected first
        self.assertEqual(out[1:3], ['D', 'B'])        # EU and NA alternate, newest week first
        self.assertEqual(out[-1], 'A')                # oldest new request last

    def test_resumable_report_id(self):
        r = iba.resumable_report_id
        self.assertEqual(r(NS(status='pending', report_id='9', error_message='')), '9')
        self.assertEqual(r(NS(status='failed', report_id='9',
                              error_message='download failed: 429 Client Error')), '9')
        self.assertIsNone(r(NS(status='failed', report_id='9', error_message='FATAL')))
        self.assertIsNone(r(NS(status='pending', report_id='', error_message='')))
        self.assertIsNone(r(None))


class FakeClient:
    class BAQuotaExceeded(Exception):
        pass

    def __init__(self, status='DONE', download_exc=None, submit_exc=None):
        self.status, self.download_exc, self.submit_exc = status, download_exc, submit_exc
        self.submits = 0

    def get_report_status(self, rid):
        return {'processingStatus': self.status, 'reportDocumentId': 'doc1'}

    def submit_ba_report(self, **kw):
        self.submits += 1
        if self.submit_exc:
            raise self.submit_exc
        return 'rid-new'

    def download_ba_report(self, doc_id):
        if self.download_exc:
            raise self.download_exc
        return {'dataByAsin': []}


class ProcessOneTests(TestCase):
    def run_one(self, client, state):
        from apps.amazon_api.ba_reports import BA_REPORT_CONFIGS
        from apps.dashboard import models as dm
        from unittest import mock
        cmd = iba.Command(stdout=StringIO(), stderr=StringIO())
        with mock.patch('apps.amazon_api.services.SPAPIClient.BAQuotaExceeded',
                        FakeClient.BAQuotaExceeded), mock.patch.object(iba.time, 'sleep'):
            cmd._process_one(client=client, mp='uk', kind='ba_search_query', asin='B0TEST0001',
                             week_start=WS, week_end=WE, BA_REPORT_CONFIGS=BA_REPORT_CONFIGS,
                             dm=dm, AdsDataSyncLog=AdsDataSyncLog, log_sync=log_sync,
                             submit_spacing=0, state=state)
        return AdsDataSyncLog.objects.get(marketplace='uk', date=WS, asin='B0TEST0001')

    def src(self):
        from apps.amazon_api.ba_reports import BA_REPORT_CONFIGS
        return BA_REPORT_CONFIGS['ba_search_query']['sync_source']

    def pacer(self):
        c = FakeClock()
        return iba.Pacer(65, 61, clock=c.clock, sleep=c.sleep)

    def test_throttled_download_keeps_report_pending(self):
        log_sync('uk', WS, self.src(), 'pending', report_id='rid-1', asin='B0TEST0001')
        state = {'pacer': self.pacer(), 'region': EU, 'may_submit': True}
        row = self.run_one(FakeClient(download_exc=Exception('429 Client Error')), state)
        self.assertEqual((row.status, row.report_id), ('pending', 'rid-1'))
        self.assertEqual(state['outcome'], 'throttled')

    def test_old_download_429_failure_is_collected_not_resubmitted(self):
        log_sync('uk', WS, self.src(), 'failed', report_id='rid-2', asin='B0TEST0001',
                 error_message='download failed: 429 Client Error: Too Many Requests')
        client = FakeClient()
        row = self.run_one(client, {'pacer': self.pacer(), 'region': EU, 'may_submit': True})
        self.assertEqual(client.submits, 0)
        self.assertEqual((row.status, row.report_id), ('empty_from_amazon', 'rid-2'))

    def test_quota_blocks_region_without_stopping_run(self):
        pacer = self.pacer()
        state = {'pacer': pacer, 'region': EU, 'may_submit': True}
        row = self.run_one(FakeClient(submit_exc=FakeClient.BAQuotaExceeded('429')), state)
        self.assertIn(EU, pacer.blocked)
        self.assertEqual((row.status, state['outcome']), ('pending', 'held'))

    def test_held_when_region_blocked(self):
        client = FakeClient()
        state = {'pacer': self.pacer(), 'region': EU, 'may_submit': False}
        cmd = iba.Command(stdout=StringIO(), stderr=StringIO())
        from apps.amazon_api.ba_reports import BA_REPORT_CONFIGS
        from apps.dashboard import models as dm
        cmd._process_one(client=client, mp='uk', kind='ba_search_query', asin='B0TEST0001',
                         week_start=WS, week_end=WE, BA_REPORT_CONFIGS=BA_REPORT_CONFIGS,
                         dm=dm, AdsDataSyncLog=AdsDataSyncLog, log_sync=log_sync,
                         submit_spacing=0, state=state)
        self.assertEqual((client.submits, state['outcome']), (0, 'held'))

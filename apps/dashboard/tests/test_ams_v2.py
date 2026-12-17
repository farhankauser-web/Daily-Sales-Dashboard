import json
import os
import tempfile
from datetime import date
from decimal import Decimal
from io import StringIO

import pyarrow as pa
import pyarrow.parquet as pq
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.amazon_api.models import AmazonAPIConfig
from apps.dashboard import ams_v2
from apps.dashboard.models import (AmsV2CampaignDaily, AmsV2Record, DailyMetric,
                                   PPCCampaignHourlySnapshot as H, PPCCampaignSnapshot)

US, UK = '1444431642706338', '3877460731568539'
DEC = pa.decimal128(18, 8)


def write_parquet(rows, version):
    """rows: list of dicts with short keys → a v2-shaped Parquet file."""
    cols = {
        'streamSubscription.id': pa.string(), 'streamDataset.id': pa.string(),
        'streamBatch.version': pa.int64(),
        'advertiserAccountAlternateProfileId.value': pa.string(),
        'date.value': pa.string(), 'hour.value': pa.int64(), 'timeZone.value': pa.string(),
        'adProduct.value': pa.string(), 'campaign.id': pa.string(), 'adGroup.id': pa.string(),
        'searchTerm.value': pa.string(), 'placement.name': pa.string(),
        'metric.impressions': pa.int64(), 'metric.clicks': pa.int64(),
        'metric.totalCost': DEC, 'metric.sales': DEC, 'metric.purchases': pa.int64(),
        'metric.unitsSold': pa.int64(), 'metric.supplyCost': DEC,
    }
    short = {'profile': 'advertiserAccountAlternateProfileId.value', 'date': 'date.value',
             'hour': 'hour.value', 'tz': 'timeZone.value', 'product': 'adProduct.value',
             'campaign': 'campaign.id', 'ad_group': 'adGroup.id', 'term': 'searchTerm.value',
             'cost': 'metric.totalCost', 'sales': 'metric.sales', 'impr': 'metric.impressions',
             'clicks': 'metric.clicks', 'orders': 'metric.purchases', 'units': 'metric.unitsSold'}
    data = {c: [] for c in cols}
    for r in rows:
        full = {short[k]: v for k, v in r.items()}
        full.setdefault('streamSubscription.id', 'sub1')
        full.setdefault('streamDataset.id', 'ads-performance-v1')
        full.setdefault('streamBatch.version', version)
        for c, t in cols.items():
            v = full.get(c)
            if v is not None and t == DEC:
                v = Decimal(str(v))
            data[c].append(v)
    table = pa.table({c: pa.array(v, type=cols[c]) for c, v in data.items()})
    fd, path = tempfile.mkstemp(suffix='.parquet')
    os.close(fd)
    pq.write_table(table, path)
    return path


def row(**kw):
    base = dict(profile=US, date='2026-12-10', hour=9, tz='America/Los_Angeles',
                product='Sponsored Products', campaign='C1', ad_group='G1', term='towel',
                cost=1.5, sales=10, impr=100, clicks=3, orders=1, units=1)
    base.update(kw)
    return base


class PureTests(TestCase):
    def test_key_is_order_free_and_ignores_batch_fields(self):
        a = ams_v2.record_key([('b', 1), ('a', 'x')])
        self.assertEqual(a, ams_v2.record_key([('a', 'x'), ('b', 1)]))
        self.assertEqual(len(a), 32)

    def test_parse_message(self):
        body = json.dumps({'payload': {'batchedS3DataUris': {
            'streamBatch': {'version': 179740706229956790},
            's3Uris': ['s3://bkt/streamDatasetId=ads-performance-v1/x%3D1.parquet']}}})
        v, uris = ams_v2.parse_message(body)
        self.assertEqual(v, 179740706229956790)
        self.assertEqual(ams_v2.parse_s3_uri(uris[0]), ('bkt', 'streamDatasetId=ads-performance-v1/x=1.parquet'))


class LedgerTests(TestCase):
    def setUp(self):
        AmazonAPIConfig.objects.create(marketplace='usa', label='US', ads_profile_id=US)
        AmazonAPIConfig.objects.create(marketplace='uk', label='UK', ads_profile_id=UK)
        self.profiles = ams_v2.profile_marketplace_map()

    def rows(self, path):
        st = ams_v2.FileStats()
        return list(ams_v2.iter_ledger_rows(path, self.profiles, stats=st)), st

    def test_parse_unknown_profile_tz_and_delete(self):
        p = write_parquet([
            row(),
            row(profile='999', campaign='EU1'),
            row(profile=UK, tz='UTC', date='2026-07-01', hour=23),      # BST → next local day 00h
            row(term='sheets', cost=None, sales=None, impr=None, clicks=None, orders=None, units=None),
        ], version=5)
        rows, st = self.rows(p)
        self.assertEqual(st.rows, 4)
        self.assertEqual(dict(st.unknown_profile), {'999': 1})
        self.assertEqual(len(rows), 3)
        uk = next(r for r in rows if r['marketplace'] == 'uk')
        self.assertEqual((uk['ad_date'], uk['local_date'], uk['local_hour']),
                         (date(2026, 7, 1), date(2026, 7, 2), 0))
        self.assertEqual(sum(r['deleted'] for r in rows), 1)
        self.assertEqual(rows[0]['cost'], Decimal('1.5'))

    def test_version_wins_and_replaces_not_adds(self):
        r5, _ = self.rows(write_parquet([row(cost=2)], version=5))
        r9, _ = self.rows(write_parquet([row(cost=7)], version=9))
        r3, _ = self.rows(write_parquet([row(cost=100)], version=3))
        ams_v2.upsert_ledger(r5)
        ams_v2.upsert_ledger(r9)
        ams_v2.upsert_ledger(r3)                 # stale: ignored
        ams_v2.upsert_ledger(r9)                 # replay: no-op
        (rec,) = AmsV2Record.objects.all()
        self.assertEqual((rec.version, rec.cost), (9, Decimal('7')))

    def test_same_key_twice_in_one_call(self):
        a, _ = self.rows(write_parquet([row(cost=2)], version=5))
        b, _ = self.rows(write_parquet([row(cost=4)], version=6))
        n, _, _ = ams_v2.upsert_ledger(a + b)
        self.assertEqual(n, 1)
        self.assertEqual(AmsV2Record.objects.get().cost, Decimal('4'))


@override_settings(AMS_V2_FULL_FUNNEL=True, AMS_V2_HOURLY_MARKETPLACES={'usa'},
                   AMS_V2_LEDGER_DAYS=100000)
class PipelineTests(TestCase):
    D = date(2026, 12, 10)

    def setUp(self):
        AmazonAPIConfig.objects.create(marketplace='usa', label='US', ads_profile_id=US)
        AmazonAPIConfig.objects.create(marketplace='uk', label='UK', ads_profile_id=UK)
        # Pulse today: SP from v3 = 50, DailyMetric matches it
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=self.D, campaign_id='C1',
                                           campaign_name='SP Bath Towels', campaign_type='sp',
                                           spend=Decimal('50'))
        DailyMetric.objects.create(marketplace='usa', date=self.D, revenue=Decimal('1000'),
                                   contribution_margin=Decimal('300'), ppc_spend=Decimal('50'),
                                   ppc_sales=Decimal('200'))
        # a stale v1 row for the day (to be replaced) and a manual day (to be kept)
        H.objects.create(marketplace='usa', date=self.D, hour=1, campaign_id='OLD',
                         spend=Decimal('9'), source='ams')
        H.objects.create(marketplace='usa', date=date(2026, 12, 11), hour=1, campaign_id='M',
                         spend=Decimal('4'), source='manual')

    def ingest(self, *paths):
        out = StringIO()
        call_command('ingest_ams_v2', *sum((['--file', p] for p in paths), []), stdout=out)
        return out.getvalue()

    def test_end_to_end(self):
        p1 = write_parquet([
            row(cost=30, hour=9), row(cost=20, hour=10, term='sheets'),
            row(product='Sponsored Brands', campaign='B1', cost=5),
            row(product='Full-Funnel', campaign='F1', cost=12.345, sales=40, impr=1000, clicks=7),
            row(date='2026-12-11', hour=3, cost=1),        # manual day: hourly untouched
        ], version=10)
        out = self.ingest(p1)
        self.assertIn('kept=5', out)

        daily = {(r.campaign_id, r.ad_product): r for r in AmsV2CampaignDaily.objects.filter(date=self.D)}
        self.assertEqual(daily[('C1', 'sp')].cost, Decimal('50'))
        self.assertEqual(daily[('C1', 'sp')].hours, 2)
        self.assertEqual(daily[('F1', 'ff')].cost, Decimal('12.345'))

        hourly = H.objects.filter(marketplace='usa', date=self.D)
        self.assertFalse(hourly.filter(source='ams').exists())
        self.assertEqual({(h.hour, h.campaign_id, h.campaign_type) for h in hourly},
                         {(9, 'C1', 'sp'), (10, 'C1', 'sp'), (9, 'B1', 'sb'), (9, 'F1', 'ff')})
        self.assertEqual(hourly.get(campaign_id='C1', hour=9).campaign_name, 'SP Bath Towels')
        self.assertEqual(H.objects.filter(date=date(2026, 12, 11)).count(), 1)   # manual only

        ff = PPCCampaignSnapshot.objects.get(campaign_id='F1')
        self.assertEqual((ff.campaign_type, ff.spend, ff.campaign_name),
                         ('ff', Decimal('12.35'), 'Full-Funnel F1'))
        dm = DailyMetric.objects.get(marketplace='usa', date=self.D)
        self.assertEqual(dm.ppc_spend, Decimal('62.35'))
        self.assertEqual(dm.ppc_sales, Decimal('240.00'))
        self.assertEqual(dm.gross_margin, Decimal('237.65'))

        # replay: nothing moves
        self.ingest(p1)
        self.assertEqual(DailyMetric.objects.get(pk=dm.pk).ppc_spend, Decimal('62.35'))

        # restatement: Full-Funnel cost revised down → DailyMetric follows the delta
        self.ingest(write_parquet([row(product='Full-Funnel', campaign='F1', cost=10,
                                       sales=40, impr=1000, clicks=7)], version=11))
        self.assertEqual(DailyMetric.objects.get(pk=dm.pk).ppc_spend, Decimal('60.00'))

        # delete record (all metrics null) → zero
        self.ingest(write_parquet([row(product='Full-Funnel', campaign='F1', cost=None, sales=None,
                                       impr=None, clicks=None, orders=None, units=None)], version=12))
        self.assertEqual(DailyMetric.objects.get(pk=dm.pk).ppc_spend, Decimal('50.00'))
        self.assertFalse(H.objects.filter(campaign_id='F1').exists())

        rec = {(r['date'], r['type']): r for r in ams_v2.reconcile('usa', self.D, self.D)}
        self.assertEqual(rec[(self.D, 'sp')]['diff'], Decimal('0'))
        self.assertEqual(rec[(self.D, 'sb')]['pulse'], Decimal('0'))

    @override_settings(AMS_V2_FULL_FUNNEL=False, AMS_V2_HOURLY_MARKETPLACES=set())
    def test_flags_off_touch_nothing_outside_v2_tables(self):
        self.ingest(write_parquet([row(product='Full-Funnel', campaign='F1', cost=12)], version=1))
        self.assertTrue(AmsV2CampaignDaily.objects.filter(campaign_id='F1').exists())
        self.assertFalse(PPCCampaignSnapshot.objects.filter(campaign_type='ff').exists())
        self.assertEqual(DailyMetric.objects.get(date=self.D).ppc_spend, Decimal('50'))
        self.assertTrue(H.objects.filter(source='ams').exists())

    def test_full_funnel_totals_for_backfill(self):
        PPCCampaignSnapshot.objects.create(marketplace='usa', date=self.D, campaign_id='F9',
                                           campaign_name='x', campaign_type='ff', spend=Decimal('7'),
                                           clicks=2)
        t = ams_v2.full_funnel_totals('usa', [self.D])
        self.assertEqual((t[self.D]['spend'], t[self.D]['clicks']), (Decimal('7'), 2))


@override_settings(AMS_V2_HOURLY_MARKETPLACES={'uk'}, AMS_V2_HOURLY_FROM='2026-12-09',
                   AMS_V2_HOURLY_FROM_BY_MP={}, AMS_V2_LEDGER_DAYS=100000)
class HourlyFloorTests(TestCase):
    def test_floor_skips_and_purges(self):
        AmazonAPIConfig.objects.create(marketplace='uk', label='UK', ads_profile_id=UK)
        p = write_parquet([row(profile=UK, tz='UTC', date='2026-12-01', hour=5),
                           row(profile=UK, tz='UTC', date='2026-12-10', hour=5)], version=1)
        call_command('ingest_ams_v2', '--file', p, stdout=StringIO())
        self.assertEqual(sorted(H.objects.values_list('date', flat=True)), [date(2026, 12, 10)])
        H.objects.create(marketplace='uk', date=date(2026, 11, 2), hour=1, campaign_id='X', source='ams_v2')
        H.objects.create(marketplace='uk', date=date(2026, 11, 2), hour=1, campaign_id='M', source='manual')
        self.assertEqual(ams_v2.purge_hourly_before_floor(), 1)
        self.assertTrue(H.objects.filter(campaign_id='M').exists())


@override_settings(AMS_V2_HOURLY_MARKETPLACES={'uk', 'usa'}, AMS_V2_HOURLY_FROM='2026-12-09',
                   AMS_V2_HOURLY_FROM_BY_MP={'uk': '2026-10-01'}, AMS_V2_LEDGER_DAYS=100000)
class PerMarketplaceFloorTests(TestCase):
    def test_uk_history_and_complete_flag(self):
        from apps.dashboard.models import AdsDataSyncLog
        AmazonAPIConfig.objects.create(marketplace='uk', label='UK', ads_profile_id=UK)
        AmazonAPIConfig.objects.create(marketplace='usa', label='US', ads_profile_id=US)
        p = write_parquet([row(profile=UK, tz='UTC', date='2026-11-01', hour=5),
                           row(profile=US, date='2026-11-01', hour=5)], version=1)
        call_command('ingest_ams_v2', '--file', p, stdout=StringIO())
        # UK opens from 1 Oct (no v1 history); USA keeps the 9 Dec floor (v1 covers it).
        self.assertEqual(list(H.objects.values_list('marketplace', 'date')), [('uk', date(2026, 11, 1))])
        log = AdsDataSyncLog.objects.get(marketplace='uk', date=date(2026, 11, 1), source='sp_hourly')
        self.assertEqual((log.status, log.report_id), ('ok', 'ams_v2'))
        H.objects.create(marketplace='uk', date=date(2026, 9, 2), hour=1, campaign_id='X', source='ams_v2')
        H.objects.create(marketplace='usa', date=date(2026, 11, 2), hour=1, campaign_id='Y', source='ams_v2')
        self.assertEqual(ams_v2.purge_hourly_before_floor(), 2)
        self.assertTrue(H.objects.filter(marketplace='uk', date=date(2026, 11, 1)).exists())

    def test_today_is_never_marked(self):
        self.assertFalse(ams_v2.mark_hourly_complete('uk', ams_v2._local_today('uk'), 5))


class DailyPpcTests(TestCase):
    D = date(2026, 12, 15)

    def _snap(self, t, spend, sales='0'):
        PPCCampaignSnapshot.objects.create(marketplace='ae', date=self.D, campaign_id=t + '1', campaign_name=t,
                                           campaign_type=t, spend=Decimal(spend), sales_7d=Decimal(sales))

    def test_skipped_sb_keeps_stored_figures_and_reconcile(self):
        from apps.amazon_api.management.commands.backfill_ppc import Command
        DailyMetric.objects.create(marketplace='ae', date=self.D, revenue=Decimal('10000'), revenue_net=Decimal('10000'),
                                   contribution_margin=Decimal('4000'), ppc_spend=Decimal('1731'))
        self._snap('sp', '1191', '3000'); self._snap('sb', '540', '1000')
        cmd = Command(stdout=StringIO())
        sp_rows = [{'date': '2026-12-15', 'cost': '1191', 'sales7d': '3000', 'clicks': 10}]
        cmd._update_daily_metrics(sp_rows, 'ae', ['sb'])           # SB report hit 429 this run
        m = DailyMetric.objects.get(marketplace='ae', date=self.D)
        self.assertEqual((m.ppc_spend, m.ppc_sales, m.gross_margin), (Decimal('1731'), Decimal('4000'), Decimal('2269')))
        cmd._update_daily_metrics(sp_rows, 'ae')                    # the old behaviour, for the record: SB lost
        self.assertEqual(DailyMetric.objects.get(pk=m.pk).ppc_spend, Decimal('1191'))
        out = StringIO()
        call_command('reconcile_daily_ppc', '--marketplace', 'ae', '--since', '2026-12-01', stdout=out)
        self.assertIn('DRY RUN ae: 1 days checked, 1 change', out.getvalue())
        self.assertEqual(DailyMetric.objects.get(pk=m.pk).ppc_spend, Decimal('1191'))
        call_command('reconcile_daily_ppc', '--marketplace', 'ae', '--since', '2026-12-01', '--apply', stdout=StringIO())
        m.refresh_from_db()
        self.assertEqual((m.ppc_spend, float(m.tacos)), (Decimal('1731'), 0.1731))

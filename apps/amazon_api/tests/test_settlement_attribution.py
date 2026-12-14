"""Each settlement is counted under the marketplace named inside it, never
under whichever connection happened to list it (Canada's under USA, FR/NL/ES
under DE, the UK account's Amazon.de under UK)."""
from __future__ import annotations

from datetime import date
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from apps.amazon_api.models import AmazonAPIConfig
from apps.amazon_api.settlements import settlement_owner
from apps.dashboard.models import SettlementReport, SkuFeeActual


def fee_row(mkt, sku='TWL-1', day='2026-11-20', fee='-5.00', qty='1'):
    return {'marketplace-name': mkt, 'amount-description':
            'FBAPerUnitFulfillmentFee', 'sku': sku, 'amount': fee,
            'quantity-purchased': qty, 'posted-date': day,
            'transaction-type': 'Order', 'amount-type': 'ItemFees'}


TOTAL_ROW = {'marketplace-name': '', 'currency': 'USD', 'total-amount': '100'}


class OwnerTests(TestCase):

    def test_owner_is_the_named_marketplace(self):
        self.assertEqual(settlement_owner([TOTAL_ROW, fee_row('Amazon.ca')]), 'ca')
        self.assertEqual(settlement_owner([fee_row('Amazon.fr')] * 3
                                          + [fee_row('Amazon.de')]), 'fr')

    def test_mcf_and_blank_rows_do_not_decide(self):
        rows = [fee_row('Non-Amazon US')] * 5 + [fee_row('Amazon.com')]
        self.assertEqual(settlement_owner(rows), 'usa')
        self.assertIsNone(settlement_owner([TOTAL_ROW]))


def make_cfg(mp='usa'):
    return AmazonAPIConfig.objects.create(
        marketplace=mp, label=mp, lwa_client_id='a', lwa_client_secret='b',
        refresh_token='c')


class IngestTests(TestCase):

    def run_ingest(self, reports, docs):
        out = StringIO()
        with mock.patch('apps.amazon_api.services.SPAPIClient.list_settlement_reports',
                        return_value=reports), \
             mock.patch('apps.amazon_api.services.SPAPIClient.download_settlement_report',
                        side_effect=lambda doc: docs[doc]), \
             mock.patch('apps.dashboard.management.commands.'
                        'rebuild_settlement_month.Command.handle',
                        return_value=None) as rebuild:
            call_command('ingest_settlement_reports', marketplace='usa', stdout=out)
        return out.getvalue(), rebuild

    def test_canada_settlement_listed_for_usa_is_not_counted(self):
        make_cfg('usa')
        reports = [
            {'reportId': 'R-US', 'reportDocumentId': 'D-US',
             'dataStartTime': '2026-11-10T00:00:00Z', 'dataEndTime': '2026-11-24T00:00:00Z'},
            {'reportId': 'R-CA', 'reportDocumentId': 'D-CA',
             'dataStartTime': '2026-11-10T00:00:00Z', 'dataEndTime': '2026-11-24T00:00:00Z'}]
        docs = {'D-US': [fee_row('Amazon.com', sku='US-SKU')],
                'D-CA': [fee_row('Amazon.ca', sku='CA-SKU')]}
        out, _ = self.run_ingest(reports, docs)
        self.assertEqual(SettlementReport.objects.get(report_id='R-CA').status, 'foreign')
        self.assertEqual(SettlementReport.objects.get(report_id='R-US').status, 'ok')
        self.assertEqual(list(SkuFeeActual.objects.values_list('sku', flat=True)),
                         ['US-SKU'])
        self.assertIn('foreign=1', out)
        # a foreign settlement is not downloaded again on the next run
        out2, _ = self.run_ingest(reports, {})
        self.assertIn('skipped=2', out2)


class ReclassifyTests(TestCase):

    def setUp(self):
        make_cfg('usa')
        self.own = SettlementReport.objects.create(
            marketplace='usa', report_id='R-US', document_id='D-US', status='ok',
            start_date=date(2026, 11, 10), end_date=date(2026, 11, 24))
        self.ca = SettlementReport.objects.create(
            marketplace='usa', report_id='R-CA', document_id='D-CA', status='ok',
            start_date=date(2026, 10, 27), end_date=date(2026, 11, 10))
        # the CA settlement overwrote the USA fee row for the same sku/day
        SkuFeeActual.objects.create(marketplace='usa', sku='TWL-1',
                                    date=date(2026, 11, 20), units=1,
                                    fba_fee_total=9, fee_per_unit=9,
                                    source_settlement=self.ca)
        self.docs = {'D-US': [fee_row('Amazon.com', fee='-5.00')],
                     'D-CA': [fee_row('Amazon.ca', fee='-9.00')]}

    def run_cmd(self, *args):
        out = StringIO()
        with mock.patch('apps.amazon_api.services.SPAPIClient.download_settlement_report',
                        side_effect=lambda doc: self.docs[doc]), \
             mock.patch('apps.dashboard.management.commands.'
                        'reclassify_settlements.call_command') as rebuild:
            call_command('reclassify_settlements', '--marketplace', 'usa',
                         '--sleep', '0', *args, stdout=out)
        return out.getvalue(), rebuild

    def test_dry_run_changes_nothing(self):
        out, rebuild = self.run_cmd()
        self.assertIn('foreign: 1', out)
        self.assertIn('dry run', out)
        self.ca.refresh_from_db()
        self.assertEqual(self.ca.status, 'ok')
        rebuild.assert_not_called()

    def test_apply_marks_foreign_restores_fees_and_rebuilds(self):
        out, rebuild = self.run_cmd('--apply')
        self.ca.refresh_from_db()
        self.assertEqual(self.ca.status, 'foreign')
        fee = SkuFeeActual.objects.get(marketplace='usa', sku='TWL-1')
        self.assertEqual(float(fee.fba_fee_total), 5.0)     # USA's own fee
        self.assertEqual(fee.source_settlement_id, self.own.id)
        months = sorted(c.kwargs['month'] for c in rebuild.call_args_list)
        self.assertEqual(months, ['2026-11'])
        # October is touched only by the Canada settlement: no USA settlement
        # covers it, so it is flagged for a human, never blindly rebuilt.
        self.assertIn('2026-10: no own settlement covers it', out)

    def test_unreadable_settlement_left_alone(self):
        def boom(doc):
            if doc == 'D-CA':
                raise RuntimeError('expired')
            return self.docs[doc]
        out = StringIO()
        with mock.patch('apps.amazon_api.services.SPAPIClient.download_settlement_report',
                        side_effect=boom), \
             mock.patch('apps.dashboard.management.commands.'
                        'reclassify_settlements.call_command'):
            call_command('reclassify_settlements', '--marketplace', 'usa',
                         '--sleep', '0', '--apply', stdout=out)
        self.assertIn('UNREADABLE R-CA', out.getvalue())
        self.ca.refresh_from_db()
        self.assertEqual(self.ca.status, 'ok')

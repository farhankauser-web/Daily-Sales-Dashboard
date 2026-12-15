from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.core import fx

XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
                 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <gesmes:subject>Reference rates</gesmes:subject>
  <Cube>
    <Cube time="2026-12-11">
      <Cube currency="USD" rate="1.0500"/><Cube currency="GBP" rate="0.8400"/>
      <Cube currency="CAD" rate="1.4700"/><Cube currency="SEK" rate="11.50"/>
      <Cube currency="PLN" rate="4.2500"/>
    </Cube>
    <Cube time="2026-12-14">
      <Cube currency="USD" rate="1.0600"/><Cube currency="GBP" rate="0.8480"/>
      <Cube currency="CAD" rate="1.4840"/><Cube currency="SEK" rate="11.60"/>
      <Cube currency="PLN" rate="4.2400"/>
    </Cube>
  </Cube>
</gesmes:Envelope>"""


class ParseTests(SimpleTestCase):
    def test_xml(self):
        days = fx.parse_ecb_xml(XML)
        self.assertEqual(sorted(days), [date(2026, 12, 11), date(2026, 12, 14)])
        self.assertEqual(days[date(2026, 12, 14)]['GBP'], Decimal('0.8480'))

    def test_csv_handles_na_and_trailing_comma(self):
        text = 'Date,USD,JPY,GBP,\n2026-12-14,1.06,N/A,0.848,\n2026-12-11,1.05,160.1,0.84,\n'
        days = fx.parse_ecb_csv(text)
        self.assertEqual(days[date(2026, 12, 14)], {'USD': Decimal('1.06'), 'GBP': Decimal('0.848')})
        self.assertIn('JPY', days[date(2026, 12, 11)])

    def test_cross_rates(self):
        r = fx.usd_rates({'USD': Decimal('1.06'), 'GBP': Decimal('0.848')}, ['EUR', 'GBP', 'CAD'])
        self.assertEqual(r['EUR'], Decimal('1.06'))
        self.assertAlmostEqual(float(r['GBP']), 1.25, places=6)   # 1.06 / 0.848
        self.assertNotIn('CAD', r)                                 # not quoted that day
        self.assertEqual(fx.usd_rates({'GBP': Decimal('0.8')}, ['GBP']), {})

    def test_ecb_currencies_excludes_usd_and_pegs(self):
        cur = fx.ecb_currencies()
        self.assertIn('EUR', cur)
        self.assertIn('GBP', cur)
        self.assertIn('CAD', cur)
        for c in ('USD', 'AED', 'SAR'):
            self.assertNotIn(c, cur)


class RateBookTests(TestCase):
    def setUp(self):
        from apps.dashboard.models import DailyFXRate
        DailyFXRate.objects.create(date=date(2026, 12, 4), currency='GBP', rate_to_usd=Decimal('1.20'))
        DailyFXRate.objects.create(date=date(2026, 12, 11), currency='GBP', rate_to_usd=Decimal('1.25'))
        DailyFXRate.objects.create(date=date(2026, 12, 14), currency='GBP', rate_to_usd=Decimal('1.26'))

    def test_weekend_carries_friday_rate(self):
        b = fx.RateBook(['GBP'], date(2026, 12, 12), date(2026, 12, 14))
        sat = b.rate('GBP', date(2026, 12, 13))
        self.assertEqual((sat.rate, sat.as_of, sat.stale), (1.25, date(2026, 12, 11), False))
        self.assertEqual(b.rate('GBP', date(2026, 12, 14)).rate, 1.26)

    def test_stale_and_missing(self):
        b = fx.RateBook(['GBP', 'CAD'], date(2026, 12, 1), date(2026, 12, 25))
        self.assertTrue(b.rate('GBP', date(2026, 12, 25)).stale)      # 11 days after 14 Dec
        self.assertIsNone(b.rate('GBP', date(2026, 12, 1)))           # before any rate
        self.assertIsNone(b.rate('CAD', date(2026, 12, 14)))          # never synced

    def test_usd_and_pegs(self):
        b = fx.RateBook(['USD', 'AED', 'SAR'], date(2026, 12, 1), date(2026, 12, 2))
        self.assertEqual(b.rate('USD', date(2026, 12, 1)).rate, 1.0)
        self.assertAlmostEqual(b.rate('AED', date(2026, 12, 1)).rate, 1 / 3.6725)
        self.assertAlmostEqual(b.rate('SAR', date(2026, 12, 1)).rate, 1 / 3.75)
        self.assertEqual(b.rate('SAR', date(2026, 12, 1)).source, 'peg')


class SyncCommandTests(TestCase):
    def run_cmd(self, *args):
        out = StringIO()
        with mock.patch('apps.core.fx.fetch', return_value=XML):
            call_command('sync_fx_rates', *args, stdout=out)
        return out.getvalue()

    def test_stores_and_is_idempotent(self):
        from apps.dashboard.models import DailyFXRate
        out = self.run_cmd()
        self.assertIn('Stored', out)
        n = DailyFXRate.objects.count()
        self.assertEqual(n, 2 * len(fx.ecb_currencies()))
        eur = DailyFXRate.objects.get(date=date(2026, 12, 14), currency='EUR')
        self.assertEqual(eur.rate_to_usd, Decimal('1.06'))
        gbp = DailyFXRate.objects.get(date=date(2026, 12, 14), currency='GBP')
        self.assertAlmostEqual(float(gbp.rate_to_usd), 1.06 / 0.848, places=6)
        self.run_cmd()
        self.assertEqual(DailyFXRate.objects.count(), n)

    def test_since_and_dry_run(self):
        from apps.dashboard.models import DailyFXRate
        self.run_cmd('--dry-run')
        self.assertEqual(DailyFXRate.objects.count(), 0)
        self.run_cmd('--since', '2026-12-14')
        self.assertEqual(set(DailyFXRate.objects.values_list('date', flat=True)),
                         {date(2026, 12, 14)})

    def test_fetch_failure_alerts(self):
        from django.core.management.base import CommandError
        from apps.dashboard.models import Alert
        with mock.patch('apps.core.fx.fetch', side_effect=OSError('down')):
            with self.assertRaises(CommandError):
                call_command('sync_fx_rates', stdout=StringIO())
        self.assertTrue(Alert.objects.filter(title__icontains='FX rates').exists())

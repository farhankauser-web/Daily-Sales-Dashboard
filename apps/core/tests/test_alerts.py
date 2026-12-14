"""Alerts reach the Pulse Alerts page, repeat alerts are suppressed, email is
sent only when configured, and the disk / API-log commands behave."""
from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core.alerts import raise_alert
from apps.dashboard.models import Alert


@override_settings(EMAIL_HOST='', ALERT_EMAILS=[], WALMART_MCF_ALERT_EMAILS=[],
                   ADMINS=[])
class AlertTests(TestCase):

    def test_alert_lands_on_alerts_page(self):
        self.assertTrue(raise_alert('Disk 90% full', 'details'))
        a = Alert.objects.get()
        self.assertEqual((a.title, a.category, a.is_resolved),
                         ('Disk 90% full', 'system', False))

    def test_repeat_within_window_is_suppressed(self):
        raise_alert('Same', 'one')
        self.assertFalse(raise_alert('Same', 'two'))
        self.assertEqual(Alert.objects.count(), 1)

    def test_resolved_or_old_alert_raises_again(self):
        raise_alert('Same', 'one')
        Alert.objects.update(created_at=timezone.now() - timedelta(hours=7))
        self.assertTrue(raise_alert('Same', 'two'))
        Alert.objects.update(is_resolved=True)
        self.assertTrue(raise_alert('Same', 'three'))

    def test_no_email_without_smtp(self):
        with override_settings(ALERT_EMAILS=['ops@example.com']):
            raise_alert('X', 'y')
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EMAIL_HOST='smtp.example.com',
                       ALERT_EMAILS=['ops@example.com'],
                       EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_email_when_configured(self):
        raise_alert('X', 'y')
        self.assertEqual(mail.outbox[0].to, ['ops@example.com'])
        raise_alert('X', 'y')                       # deduped: no 2nd email
        self.assertEqual(len(mail.outbox), 1)

    def test_walmart_notify_admin_uses_alerts(self):
        from apps.walmart_mcf.core import notify_admin
        notify_admin('Walmart inventory sync needs attention', 'body')
        self.assertEqual(Alert.objects.get().marketplace, 'usa')


class DiskCheckTests(TestCase):

    def _usage(self, pct):
        total = 100 * 1024 ** 3
        used = int(total * pct / 100)
        return mock.Mock(total=total, used=used, free=total - used)

    def test_below_threshold_no_alert(self):
        with mock.patch('shutil.disk_usage', return_value=self._usage(53)):
            call_command('check_disk', stdout=StringIO())
        self.assertFalse(Alert.objects.exists())

    def test_above_threshold_alerts(self):
        with mock.patch('shutil.disk_usage', return_value=self._usage(88)):
            call_command('check_disk', stdout=StringIO())
        a = Alert.objects.get()
        self.assertEqual(a.severity, 'warning')
        self.assertIn('88%', a.title)

    def test_near_full_is_critical(self):
        with mock.patch('shutil.disk_usage', return_value=self._usage(97)):
            call_command('check_disk', stdout=StringIO())
        self.assertEqual(Alert.objects.get().severity, 'critical')


class PruneApiLogTests(TestCase):

    def setUp(self):
        from apps.walmart_mcf.models import APILog
        self.APILog = APILog
        for age in (10, 89, 91, 400):
            row = APILog.objects.create(direction='walmart', endpoint='/x',
                                        method='GET')
            APILog.objects.filter(pk=row.pk).update(
                created_at=timezone.now() - timedelta(days=age))

    def test_dry_run_deletes_nothing(self):
        out = StringIO()
        call_command('prune_api_logs', dry_run=True, stdout=out)
        self.assertIn('2 API log rows', out.getvalue())
        self.assertEqual(self.APILog.objects.count(), 4)

    def test_deletes_only_older_than_cutoff(self):
        call_command('prune_api_logs', days=90, batch=1, stdout=StringIO())
        self.assertEqual(self.APILog.objects.count(), 2)

    def test_refuses_short_retention(self):
        call_command('prune_api_logs', days=7, stdout=StringIO(),
                     stderr=StringIO())
        self.assertEqual(self.APILog.objects.count(), 4)

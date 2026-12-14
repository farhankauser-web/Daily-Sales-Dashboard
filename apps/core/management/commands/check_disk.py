"""Alert when the server disk passes a threshold (cron: hourly).

On 13 Dec 2026 the root disk filled to 100%, PostgreSQL could not write its
WAL and shut down, and Pulse returned 500s for ~24 h with nobody told."""
import shutil

from django.core.management.base import BaseCommand

from apps.core.alerts import raise_alert


class Command(BaseCommand):
    help = 'Raise a Pulse alert when a filesystem is fuller than --threshold %.'

    def add_arguments(self, parser):
        parser.add_argument('--path', default='/')
        parser.add_argument('--threshold', type=float, default=85.0)

    def handle(self, path, threshold, **_):
        u = shutil.disk_usage(path)
        pct = u.used / u.total * 100
        free_gb = u.free / 1024 ** 3
        line = f'{path}: {pct:.0f}% used, {free_gb:.1f} GB free'
        self.stdout.write(line)
        if pct >= threshold:
            critical = pct >= 95
            raise_alert(
                f'Server disk {pct:.0f}% full',
                f'{line} (alert threshold {threshold:.0f}%).\n\n'
                f'At 100% PostgreSQL stops and Pulse goes down. Free space '
                f'(journald, apt cache, old logs) or grow the EBS volume.',
                severity='critical' if critical else 'warning')

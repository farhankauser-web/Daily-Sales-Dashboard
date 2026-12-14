"""Delete Walmart/Amazon API call logs older than --days (cron: weekly).

wm_api_logs keeps every request/response body and was never pruned (138 MB,
204K rows on 14 Dec 2026). Order state, audit events and error logs are NOT
touched; only this raw call log."""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.walmart_mcf.models import APILog


class Command(BaseCommand):
    help = 'Delete wm_api_logs rows older than --days (default 90).'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=90)
        parser.add_argument('--batch', type=int, default=5000)
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, days, batch, dry_run, **_):
        if days < 30:
            self.stderr.write('Refusing to keep less than 30 days of API logs.')
            return
        cutoff = timezone.now() - timedelta(days=days)
        old = APILog.objects.filter(created_at__lt=cutoff)
        total = old.count()
        self.stdout.write(f'{total} API log rows older than {cutoff:%Y-%m-%d}'
                          f' ({days} days)')
        if dry_run or not total:
            return
        deleted = 0
        while True:
            ids = list(old.values_list('id', flat=True)[:batch])
            if not ids:
                break
            deleted += APILog.objects.filter(id__in=ids).delete()[0]
        self.stdout.write(f'deleted {deleted}')

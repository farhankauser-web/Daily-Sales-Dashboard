"""
run_dayparting — apply every active dayparting schedule for the current local
hour (cron: minutes 2, 22 and 42). A run that succeeded this hour is not
repeated; a failed or partial one is retried, always from Amazon's current
state and the current hour's targets (missed hours are never replayed).

    python manage.py run_dayparting                 # all marketplaces
    python manage.py run_dayparting --marketplace usa --force
"""
from django.core.management.base import BaseCommand

from apps.dayparting.ads_cm import CMWriter
from apps.dayparting.executor import run_marketplace
from apps.dayparting.models import DaypartSchedule

from ._common import ads_configs, single_instance


class Command(BaseCommand):
    help = 'Execute active dayparting schedules for the current hour.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)
        parser.add_argument('--force', action='store_true', help='Run even if this hour already succeeded')

    def handle(self, *args, **o):
        with single_instance('run_dayparting') as ok:
            if not ok:
                self.stdout.write('another run_dayparting is running — skipped')
                return
            mps = set(DaypartSchedule.objects.filter(status='active').values_list('marketplace', flat=True)) | \
                set(DaypartSchedule.objects.filter(restore_pending=True).values_list('marketplace', flat=True))
            for cfg in ads_configs(o['marketplace']):
                if cfg.marketplace not in mps:
                    continue
                r = run_marketplace(cfg.marketplace, CMWriter(cfg), force=o['force'])
                self.stdout.write(f'{cfg.marketplace}: {r}')

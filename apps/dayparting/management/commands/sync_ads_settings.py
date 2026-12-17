"""
sync_ads_settings — mirror campaign settings and bids from Amazon (read-only).

    python manage.py sync_ads_settings                    # every marketplace with Ads access
    python manage.py sync_ads_settings --marketplace usa --no-bids
"""
from django.core.management.base import BaseCommand

from apps.dayparting.ads_cm import CMClient, CMError
from apps.dayparting.sync import sync_settings

from ._common import ads_configs, single_instance


class Command(BaseCommand):
    help = 'Mirror Amazon Ads campaign settings and bids into Pulse (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)
        parser.add_argument('--no-bids', action='store_true')

    def handle(self, *args, **o):
        with single_instance('sync_ads_settings') as ok:
            if not ok:
                self.stdout.write('another sync_ads_settings is running — skipped')
                return
            for cfg in ads_configs(o['marketplace']):
                try:
                    r = sync_settings(cfg.marketplace, CMClient(cfg), bids=not o['no_bids'])
                    self.stdout.write(f'✓ {cfg.marketplace}: {r}')
                except CMError as e:
                    self.stderr.write(f'✗ {cfg.marketplace}: {e}')

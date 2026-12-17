"""sync_budget_rules — mirror Amazon budget rules for enabled campaigns (read-only, daily)."""
from django.core.management.base import BaseCommand

from apps.dayparting.ads_cm import CMClient
from apps.dayparting.sync import sync_budget_rules

from ._common import ads_configs, single_instance


class Command(BaseCommand):
    help = 'Mirror Amazon budget rules attached to enabled campaigns.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)

    def handle(self, *args, **o):
        with single_instance('sync_budget_rules') as ok:
            if not ok:
                return
            for cfg in ads_configs(o['marketplace']):
                self.stdout.write(f'✓ {cfg.marketplace}: {sync_budget_rules(cfg.marketplace, CMClient(cfg))}')

"""poll_budget_usage — record Amazon's budget usage for enabled campaigns (read-only)."""
from django.core.management.base import BaseCommand

from apps.dayparting.ads_cm import CMClient, CMError
from apps.dayparting.sync import poll_budget_usage

from ._common import ads_configs, single_instance


class Command(BaseCommand):
    help = 'Record budget usage % for every enabled campaign.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)

    def handle(self, *args, **o):
        with single_instance('poll_budget_usage') as ok:
            if not ok:
                return
            for cfg in ads_configs(o['marketplace']):
                try:
                    n = poll_budget_usage(cfg.marketplace, CMClient(cfg))
                    self.stdout.write(f'✓ {cfg.marketplace}: {n} readings')
                except CMError as e:
                    self.stderr.write(f'✗ {cfg.marketplace}: {e}')

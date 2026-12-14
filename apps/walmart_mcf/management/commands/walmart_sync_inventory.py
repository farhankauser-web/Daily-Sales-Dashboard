"""Amazon → Walmart inventory sync (cron: every 2 h, plus a daily report run).

Only SKUs whose Walmart quantity differs from Amazon are pushed, so frequent
runs are cheap. --report-gaps adds the daily blank-box gap report.
"""
import json

from django.core.management.base import BaseCommand

from apps.walmart_mcf.core import JobAlreadyRunning, job_lock
from apps.walmart_mcf.pipeline import sync_inventory


class Command(BaseCommand):
    help = ('Push Amazon blank-box-fulfillable stock to Walmart for every '
            'enabled SKU mapping.')

    def add_arguments(self, parser):
        parser.add_argument('--buffer', type=int, default=0,
                            help='Percent held back, e.g. 10 → push 90%% of stock')
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--report-gaps', action='store_true',
                            help='Also report FBA stock that cannot ship '
                                 'blank-box, and ambiguous duplicate mappings.')
        parser.add_argument('--all-items', action='store_true',
                            help='Print every SKU, not only the ones that '
                                 'changed or need attention.')

    def handle(self, buffer, dry_run, report_gaps, all_items, **_):
        try:
            with job_lock('sync_inventory'):
                res = sync_inventory(buffer_pct=buffer, dry_run=dry_run,
                                     report_gaps=report_gaps)
        except JobAlreadyRunning:
            self.stdout.write('Another inventory sync is active — skipping.')
            return
        if not all_items:      # keep the cron log small: unchanged SKUs omitted
            res['items'] = [i for i in res['items']
                            if i.get('action') != 'unchanged']
        self.stdout.write(json.dumps(res, indent=1))

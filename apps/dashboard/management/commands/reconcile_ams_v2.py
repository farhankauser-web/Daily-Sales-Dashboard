"""
reconcile_ams_v2 — compare AMS v2 daily cost with Pulse (v3 reports) per ad type.

    python manage.py reconcile_ams_v2 --marketplace usa --start 2026-12-09 --end 2026-12-14
    python manage.py reconcile_ams_v2 --all --days 14

'hours' = most hours any campaign had that day (24 means the stream covered the
whole day). Full-Funnel ('ff') is v2-only: v3 reports don't include it.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.dashboard import ams_v2


class Command(BaseCommand):
    help = 'Daily v2-vs-Pulse ad spend reconciliation.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)
        parser.add_argument('--all', action='store_true', help='Every mapped marketplace.')
        parser.add_argument('--start', default=None)
        parser.add_argument('--end', default=None)
        parser.add_argument('--days', type=int, default=7)
        parser.add_argument('--totals-only', action='store_true')

    def handle(self, *args, **o):
        end = date.fromisoformat(o['end']) if o['end'] else timezone.now().date() - timedelta(days=2)
        start = date.fromisoformat(o['start']) if o['start'] else end - timedelta(days=o['days'] - 1)
        mps = (sorted(set(ams_v2.profile_marketplace_map().values())) if o['all']
               else [o['marketplace'] or 'usa'])
        for mp in mps:
            rows = ams_v2.reconcile(mp, start, end)
            self.stdout.write(self.style.MIGRATE_HEADING(f'\n{mp.upper()}  {start} → {end}'))
            if not o['totals_only']:
                self.stdout.write(f"{'date':<11}{'type':<5}{'v2':>12}{'pulse':>12}{'diff':>11}{'%':>8}{'hrs':>5}")
                for r in rows:
                    pct = f"{r['pct']:+.1f}" if r['pct'] is not None else '  n/a'
                    self.stdout.write(f"{r['date']!s:<11}{r['type']:<5}{r['v2']:>12.2f}"
                                      f"{r['pulse']:>12.2f}{r['diff']:>11.2f}{pct:>8}{r['hours']:>5}")
            by_t = {}
            for r in rows:
                a = by_t.setdefault(r['type'], [Decimal('0'), Decimal('0')])
                a[0] += r['v2']; a[1] += r['pulse']
            tv2 = sum(a[0] for a in by_t.values()); tp = sum(a[1] for a in by_t.values())
            for t, (a, b) in sorted(by_t.items()):
                pct = f'{(a - b) / b * 100:+.2f}%' if b else 'v2-only'
                self.stdout.write(f'  {t:<4} v2 {a:>12.2f}  pulse {b:>12.2f}  {pct}')
            self.stdout.write(self.style.SUCCESS(
                f'  ALL  v2 {tv2:>12.2f}  pulse {tp:>12.2f}  diff {tv2 - tp:>+.2f}'))

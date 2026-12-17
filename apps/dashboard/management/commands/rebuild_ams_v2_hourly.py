"""
rebuild_ams_v2_hourly — (re)write v2 hourly rows (PPCCampaignHourlySnapshot,
source='ams_v2') from the AMS v2 ledger for a date range, and mark finished
days complete for Hourly Patterns.

    python manage.py rebuild_ams_v2_hourly --marketplace uk,ae,sa --since 2026-10-01
    python manage.py rebuild_ams_v2_hourly --since 2026-12-09            # all hourly marketplaces

Respects AMS_V2_HOURLY_MARKETPLACES, the per-marketplace hourly floor and the
ledger window (older days are no longer in the ledger and are skipped).
"""
from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Rebuild AMS v2 hourly rows from the ledger for a date range.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default='')
        parser.add_argument('--since', required=True)
        parser.add_argument('--until', default='')

    def handle(self, *args, **o):
        from apps.dashboard.ams_v2 import rebuild_hourly
        from apps.dashboard.models import AmsV2Record
        mps = [m.strip() for m in o['marketplace'].split(',') if m.strip()] or sorted(settings.AMS_V2_HOURLY_MARKETPLACES)
        since = date.fromisoformat(o['since'])
        until = date.fromisoformat(o['until']) if o['until'] else date.today()
        pairs = set(AmsV2Record.objects.filter(marketplace__in=mps, local_date__gte=since, local_date__lte=until)
                    .values_list('marketplace', 'local_date').distinct())
        total = {'written': 0, 'skipped_old': 0, 'marked_complete': 0, 'skipped_manual': 0}
        for mp in mps:
            mine = sorted(p for p in pairs if p[0] == mp)
            r = rebuild_hourly(mine)
            for k in total:
                total[k] += len(r[k]) if k == 'skipped_manual' else r[k]
            self.stdout.write(f'✓ {mp}: {len(mine)} days, {r["written"]} rows, {r["marked_complete"]} marked complete, '
                              f'{r["skipped_old"]} before floor/ledger, {len(r["skipped_manual"])} manual')
        self.stdout.write(f'Total: {total}')

"""
reconcile_daily_ppc — rebuild DailyMetric ad totals from the stored per-campaign
snapshots (SP + SB + SD, plus Full-Funnel), for days where a run dropped an ad
type (e.g. Sponsored Brands skipped on a 429 — UAE Dec 2026).

    python manage.py reconcile_daily_ppc --marketplace ae --since 2026-09-13           # dry run
    python manage.py reconcile_daily_ppc --marketplace ae --since 2026-09-13 --apply

Only days that have snapshot rows are touched; finalized revenue/COGS are not.
"""
from datetime import date

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Rebuild DailyMetric ad spend/sales from PPCCampaignSnapshot (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', required=True)
        parser.add_argument('--since', required=True)
        parser.add_argument('--until', default='')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **o):
        from apps.amazon_api import daily_ppc
        from apps.dashboard.models import PPCCampaignSnapshot
        for mp in [m.strip() for m in o['marketplace'].split(',') if m.strip()]:
            qs = PPCCampaignSnapshot.objects.filter(marketplace=mp, date__gte=date.fromisoformat(o['since']),
                                                    campaign_type__in=daily_ppc.TYPES)
            if o['until']:
                qs = qs.filter(date__lte=date.fromisoformat(o['until']))
            dates = sorted(set(qs.values_list('date', flat=True)))
            changes = daily_ppc.patch_daily_metrics(mp, daily_ppc.from_snapshots(mp, dates), dry_run=not o['apply'])
            moved = sum(c['new'] - c['old'] for c in changes)
            self.stdout.write(f'{"APPLIED" if o["apply"] else "DRY RUN"} {mp}: {len(dates)} days checked, '
                              f'{len(changes)} change, ad spend {moved:+,.2f} in total')
            for c in changes[:60]:
                self.stdout.write(f'   {c["date"]}  {c["old"]:>10,.2f} → {c["new"]:>10,.2f}  ({c["new"] - c["old"]:+,.2f})')

"""
Re-attribute settlements already ingested under the wrong marketplace.

Before 14 Dec 2026 every settlement a connection could list was filed under
that connection: Canada's under USA (CAD in the USD P&L), the UK account's
Amazon.de/.fr/.es settlements under UK (EUR in the GBP P&L), and the EU
account's FR/NL/ES/IT settlements under DE. This reads each stored settlement,
finds its real marketplace from the rows (apps/amazon_api/settlements.py) and,
with --apply:

  1. marks the foreign ones status='foreign' (kept for audit, never counted);
  2. deletes the per-SKU fee rows they wrote, then rewrites fee rows from the
     marketplace's OWN settlements (a foreign row may have overwritten one);
  3. rebuilds the P&L months they touched (rebuild_settlement_month).

    manage.py reclassify_settlements --marketplace usa            # dry run
    manage.py reclassify_settlements --marketplace usa --apply

A settlement whose document Amazon no longer serves cannot be classified; it
is listed and left untouched, and so are the months that need it.
"""
from __future__ import annotations

import gc
import time
from collections import Counter
from datetime import date, timedelta

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError


def _months(start: date, end: date) -> set[date]:
    out, cur = set(), date(start.year, start.month, 1)
    while cur <= end:
        out.add(cur)
        cur = (cur + timedelta(days=32)).replace(day=1)
    return out


class Command(BaseCommand):
    help = 'Find settlements filed under the wrong marketplace; --apply fixes them.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--sleep', type=float, default=1.0,
                            help='Seconds between downloads (API politeness).')

    def handle(self, marketplace, apply, sleep, **_):
        from apps.amazon_api.models import AmazonAPIConfig
        from apps.amazon_api.services import SPAPIClient
        from apps.amazon_api.settlements import (fee_aggregates,
                                                 settlement_owner,
                                                 write_fee_aggregates)
        from apps.dashboard.models import SettlementReport, SkuFeeActual

        mp = marketplace.lower()
        cfg = AmazonAPIConfig.objects.filter(marketplace=mp, is_active=True).first()
        if not cfg:
            raise CommandError(f'No active config for "{mp}".')
        client = SPAPIClient(cfg)
        reports = list(SettlementReport.objects.filter(
            marketplace=mp, status='ok').order_by('start_date'))
        self.stdout.write(f'[{mp.upper()}] {len(reports)} stored settlement(s)')

        foreign, own, unreadable = [], [], []
        for i, rep in enumerate(reports):
            if i and sleep:
                time.sleep(sleep)
            try:
                rows = client.download_settlement_report(rep.document_id)
            except Exception as exc:
                unreadable.append((rep, f'{type(exc).__name__}'))
                continue
            owner = settlement_owner(rows)
            if owner and owner != mp:
                foreign.append((rep, owner))
            else:
                # keep the small fee totals, never the rows: the server has
                # under 1 GB of RAM and holding every USA settlement's rows
                # got this command OOM-killed (14 Dec 2026)
                own.append((rep, fee_aggregates(rows)))
            del rows
            gc.collect()

        by_owner = Counter(o for _r, o in foreign)
        self.stdout.write(f'  own: {len(own)}   foreign: {len(foreign)} '
                          f'{dict(by_owner)}   unreadable: {len(unreadable)}')
        for rep, owner in foreign:
            n = SkuFeeActual.objects.filter(source_settlement=rep).count()
            self.stdout.write(f'    {rep.report_id} {rep.start_date}→{rep.end_date}'
                              f' belongs to {owner.upper()} ({n} fee rows)')
        for rep, why in unreadable:
            self.stdout.write(f'    UNREADABLE {rep.report_id} '
                              f'{rep.start_date}→{rep.end_date} ({why})')

        months = set()
        for rep, _o in foreign:
            if rep.start_date and rep.end_date:
                months |= _months(rep.start_date, rep.end_date)
        if not apply:
            self.stdout.write(f'dry run: {len(foreign)} settlement(s) would be '
                              f'marked foreign; months to rebuild: '
                              f'{", ".join(sorted(m.strftime("%Y-%m") for m in months)) or "none"}')
            return

        deleted = 0
        for rep, owner in foreign:
            linked = SkuFeeActual.objects.filter(source_settlement=rep)
            for d in linked.values_list('date', flat=True).distinct():
                months.add(date(d.year, d.month, 1))
            deleted += linked.delete()[0]
            rep.status = 'foreign'
            rep.fee_rows = 0
            rep.error_message = (f'Settlement for {owner.upper()}; not counted '
                                 f'under {mp.upper()} (reclassified).')
            rep.save(update_fields=['status', 'fee_rows', 'error_message',
                                    'synced_at'])
        rewritten = 0
        for rep, agg in own:                      # restore overwritten fee rows
            rewritten += write_fee_aggregates(mp, rep, agg)
        self.stdout.write(f'  marked {len(foreign)} foreign, deleted {deleted} '
                          f'fee rows, rewrote {rewritten} from own settlements')

        own_months = set()
        for rep, _agg in own:
            if rep.start_date and rep.end_date:
                own_months |= _months(rep.start_date, rep.end_date)
        for m in sorted(months):
            tag = m.strftime('%Y-%m')
            if m not in own_months:
                self.stdout.write(self.style.WARNING(
                    f'  {tag}: no own settlement covers it; stored P&L lines '
                    f'left as they are, check them'))
                continue
            try:
                call_command('rebuild_settlement_month', marketplace=mp,
                             month=tag, verbosity=0)
                self.stdout.write(f'  rebuilt {tag}')
            except Exception as exc:
                self.stdout.write(self.style.ERROR(
                    f'  {tag}: rebuild failed ({type(exc).__name__}: {exc})'))

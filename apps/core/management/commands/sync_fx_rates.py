"""Store ECB daily reference rates as USD rates (cron: weekday afternoons).

    python manage.py sync_fx_rates                     # last 90 days (default)
    python manage.py sync_fx_rates --history --since 2025-01-01
    python manage.py sync_fx_rates --dry-run

Rates for days already stored are overwritten with ECB's figure (ECB does not
revise, so this is a no-op in practice). Raises a Pulse alert when the newest
stored rate is too old, so the Global view never silently converts at a
week-old rate."""
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core import fx
from apps.core.alerts import raise_alert


class Command(BaseCommand):
    help = 'Fetch ECB euro reference rates and store each currency → USD per day.'

    def add_arguments(self, parser):
        parser.add_argument('--history', action='store_true',
                            help='Use the full ECB history file instead of the last 90 days.')
        parser.add_argument('--since', type=date.fromisoformat,
                            help='Only store days on or after this date (YYYY-MM-DD).')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, history, since, dry_run, **_):
        from apps.dashboard.models import DailyFXRate

        url = fx.ECB_HISTORY_URL if history else fx.ECB_DAILY_URL
        try:
            content = fx.fetch(url)
            days = fx.parse_ecb_zip(content) if history else fx.parse_ecb_xml(content)
        except Exception as e:
            raise_alert('FX rates could not be fetched from ECB',
                        f'{url}\n{type(e).__name__}: {e}\n\nThe Global view keeps '
                        f'using the last stored rate and marks it stale after '
                        f'{fx.STALE_AFTER_DAYS} days.',
                        severity='warning', category='system')
            raise CommandError(f'ECB fetch failed: {e}')

        currencies = fx.ecb_currencies()
        rows = []
        for d, per_eur in sorted(days.items()):
            if since and d < since:
                continue
            for cur, r in fx.usd_rates(per_eur, currencies).items():
                rows.append((d, cur, r.quantize(Decimal('0.00000001'))))

        if not rows:
            raise CommandError('ECB file parsed but held no usable rates.')

        first, last = rows[0][0], rows[-1][0]
        self.stdout.write(f'{len(rows)} rates for {", ".join(currencies)} '
                          f'from {first} to {last} ({url.rsplit("/", 1)[-1]})')
        latest = {}
        for d, cur, r in rows:
            latest[cur] = (d, r)
        for cur, (d, r) in sorted(latest.items()):
            self.stdout.write(f'  {cur}→USD {d}: {r}')

        if dry_run:
            self.stdout.write('Dry run — nothing written.')
            return

        with transaction.atomic():
            existing = {(o.date, o.currency): o for o in DailyFXRate.objects.filter(
                date__gte=first, date__lte=last, currency__in=currencies)}
            new, changed = [], []
            for d, cur, r in rows:
                o = existing.get((d, cur))
                if o is None:
                    new.append(DailyFXRate(date=d, currency=cur, rate_to_usd=r, source='ecb'))
                elif o.rate_to_usd != r:
                    o.rate_to_usd = r
                    changed.append(o)
            DailyFXRate.objects.bulk_create(new, batch_size=1000)
            if changed:
                DailyFXRate.objects.bulk_update(changed, ['rate_to_usd'], batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f'Stored {len(new)} new, updated {len(changed)}, unchanged '
            f'{len(rows) - len(new) - len(changed)}.'))

        newest = DailyFXRate.objects.order_by('-date').values_list('date', flat=True).first()
        if newest and (date.today() - newest) > timedelta(days=fx.STALE_AFTER_DAYS):
            raise_alert('FX rates are stale',
                        f'Newest stored ECB rate is {newest}. The Global view is '
                        f'converting at an old rate.', severity='warning',
                        category='system')

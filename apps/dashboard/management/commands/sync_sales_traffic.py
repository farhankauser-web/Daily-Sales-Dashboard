"""
sync_sales_traffic — Business Reports traffic (sessions, page views, unit
session %) into DailyMetric for each marketplace.

    python manage.py sync_sales_traffic                 # all marketplaces, last 10 days
    python manage.py sync_sales_traffic --marketplace usa --days 60

Only the traffic columns are written (sessions, page_views, conversion_rate);
revenue, PPC and margins stay with their own syncs. Amazon publishes traffic
about two days late and restates it, so every run re-pulls a trailing window.
"""
from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Pull Business Reports sessions / page views into DailyMetric.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default='all')
        parser.add_argument('--days', type=int, default=10)

    def handle(self, *args, **o):
        from apps.amazon_api.models import AmazonAPIConfig
        from apps.amazon_api.services import SPAPIClient
        from apps.dashboard.models import DailyMetric
        qs = AmazonAPIConfig.objects.filter(is_active=True)
        if o['marketplace'] != 'all':
            qs = qs.filter(marketplace=o['marketplace'])
        for cfg in qs.order_by('marketplace'):
            if cfg.marketplace not in settings.AMAZON_MARKETPLACES or not cfg.has_sp_api_credentials():
                continue
            tz = ZoneInfo(settings.AMAZON_MARKETPLACES[cfg.marketplace].get('timezone', settings.TIME_ZONE))
            end = datetime.now(tz).date() - timedelta(days=1)
            start = end - timedelta(days=o['days'] - 1)
            try:
                res = SPAPIClient(cfg).fetch_sales_traffic_by_date(start.isoformat(), end.isoformat())
            except Exception as e:                       # one marketplace failing must not stop the rest
                self.stderr.write(f'✗ {cfg.marketplace}: {type(e).__name__}: {e}')
                continue
            n = 0
            for r in res['rows']:
                t = r.get('trafficByDate') or {}
                try:
                    d = date.fromisoformat(r['date'])
                except (KeyError, ValueError):
                    continue
                sessions = int(t.get('sessions') or 0)
                n += DailyMetric.objects.filter(marketplace=cfg.marketplace, date=d).update(
                    sessions=sessions, page_views=int(t.get('pageViews') or 0),
                    conversion_rate=Decimal(str(t.get('unitSessionPercentage') or 0)) / 100)
            self.stdout.write(f'✓ {cfg.marketplace}: {res["status"]}, {len(res["rows"])} days returned, {n} updated '
                              f'({start} → {end})')

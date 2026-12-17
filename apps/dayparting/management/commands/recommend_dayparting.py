"""
recommend_dayparting — write a recommended schedule for every campaign with
enough spend (read-only towards Amazon). Never touches drafts or active schedules.

    python manage.py recommend_dayparting --marketplace usa --min-spend 100
"""
from django.core.management.base import BaseCommand

from apps.dayparting import insights as ins
from apps.dayparting.recommend import recommend, save_recommendation

from ._common import ads_configs, single_instance


class Command(BaseCommand):
    help = 'Recommend dayparting schedules from hourly data.'

    def add_arguments(self, parser):
        parser.add_argument('--marketplace', default=None)
        parser.add_argument('--days', type=int, default=56)
        parser.add_argument('--min-spend', type=float, default=50.0, help='Campaign spend in the window')

    def handle(self, *args, **o):
        with single_instance('recommend_dayparting') as ok:
            if not ok:
                return
            for cfg in ads_configs(o['marketplace']):
                mp = cfg.marketplace
                start, end = ins.window(o['days'])
                made = skipped = 0
                for row in ins.campaign_table(mp, start, end, ['sp', 'sb', 'sd']):
                    if row['cost'] < o['min_spend'] or row['state'] == 'archived':
                        skipped += 1
                        continue
                    rec = recommend(mp, row['campaign_id'], days=o['days'])
                    made += save_recommendation(mp, row['campaign_id'], rec) is not None
                self.stdout.write(f'✓ {mp}: {made} recommendations, {skipped} campaigns below threshold')

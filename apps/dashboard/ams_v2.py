"""
Amazon Marketing Stream v2 — `ads-performance` dataset.

Pure parsing, the per-record ledger, and the rollups built from it. The
management command `ingest_ams_v2` does the SQS/S3 I/O and calls in here.

How v2 differs from the v1 stream (ingest_ams_s3):
  * Files are Parquet, one row per (hour × campaign × ad group × target ×
    search term × placement × ...). Every row carries ALL its dimensions.
  * Metrics are TOTALS for that record, not deltas. A later batch for the same
    record replaces the earlier one, but only if its streamBatch.version is
    higher: delivery is at-least-once and unordered.
  * A row whose metrics are all null deletes the record.
  * Amazon restates up to 70 days back.

So we keep one ledger row per record (AmsV2Record), upsert it only when the
incoming version is newer, and rebuild the rollups for every date a batch
touched. Re-processing the same file is a no-op.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Iterator
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

AD_PRODUCT_CODES = {
    'Sponsored Products':   'sp',
    'Sponsored Brands':     'sb',
    'Sponsored Display':    'sd',
    'Full-Funnel':          'ff',
    'Sponsored Television': 'stv',
}
# Types that also exist in PPCCampaignSnapshot / the hourly pages.
HOURLY_TYPES = ('sp', 'sb', 'sd', 'ff')

# Batch metadata: not part of a record's identity.
KEY_EXCLUDE = frozenset({'streamBatch.version', 'streamSubscription.id', 'streamDataset.id'})

COL_PROFILE    = 'advertiserAccountAlternateProfileId.value'
COL_DATE       = 'date.value'
COL_HOUR       = 'hour.value'
COL_TZ         = 'timeZone.value'
COL_AD_PRODUCT = 'adProduct.value'
COL_CAMPAIGN   = 'campaign.id'
COL_AD_GROUP   = 'adGroup.id'
COL_VERSION    = 'streamBatch.version'
COL_PLACEMENT  = 'placementClassification.value'

PLACEMENT_CODES = {
    'Top of Search on-Amazon': 'top',
    'Other on-Amazon':         'rest',
    'Detail Page on-Amazon':   'product',
}

METRIC_COLS = {
    'impressions': 'metric.impressions',
    'clicks':      'metric.clicks',
    'cost':        'metric.totalCost',
    'sales':       'metric.sales',
    'purchases':   'metric.purchases',
    'units':       'metric.unitsSold',
}
INT_METRICS = ('impressions', 'clicks', 'purchases', 'units')

UPSERT_CHUNK = 500


# ── parsing ──────────────────────────────────────────────────────────────────

def placement_code(value) -> str:
    if not value:
        return ''
    return PLACEMENT_CODES.get(value, 'other')


def ad_product_code(value) -> str:
    return AD_PRODUCT_CODES.get(value or '', 'oth')


def record_key(pairs: Iterable[tuple[str, object]]) -> str:
    """128-bit hash of the record's non-null dimension values (order-free)."""
    h = hashlib.blake2b(digest_size=16)
    h.update('\x1f'.join(f'{n}={v}' for n, v in sorted(pairs)).encode())
    return h.hexdigest()


def parse_message(body: str) -> tuple[int | None, list[str]]:
    """SQS body → (streamBatch.version, [s3 uris]). Accepts an SNS envelope too."""
    d = json.loads(body)
    if isinstance(d, dict) and 'Message' in d and 'payload' not in d:
        d = json.loads(d['Message'])
    p = d['payload']['batchedS3DataUris']
    version = (p.get('streamBatch') or {}).get('version')
    return (int(version) if version is not None else None), list(p.get('s3Uris') or [])


def parse_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith('s3://'):
        raise ValueError(f'not an s3 uri: {uri}')
    bucket, _, key = uri[5:].partition('/')
    return bucket, unquote(key)


def profile_marketplace_map() -> dict[str, str]:
    from apps.amazon_api.models import AmazonAPIConfig
    out = {}
    for mp, pid in AmazonAPIConfig.objects.exclude(ads_profile_id='').values_list(
            'marketplace', 'ads_profile_id'):
        if pid:
            out[str(pid).strip()] = mp
    return out


class _Clock:
    """Ads-account (date, hour, tz) → marketplace-local (date, hour), memoised."""

    def __init__(self):
        self._memo = {}

    def __call__(self, date_str: str, hour: int, tz: str | None, mp: str):
        k = (date_str, hour, tz, mp)
        hit = self._memo.get(k)
        if hit is None:
            ad_d = date.fromisoformat(date_str[:10])
            mp_tz = settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE)
            if tz and tz != mp_tz:
                src = datetime(ad_d.year, ad_d.month, ad_d.day, hour, tzinfo=ZoneInfo(tz))
                loc = src.astimezone(ZoneInfo(mp_tz))
                hit = (ad_d, loc.date(), loc.hour)
            else:
                hit = (ad_d, ad_d, hour)
            self._memo[k] = hit
        return hit


@dataclass
class FileStats:
    rows: int = 0
    kept: int = 0
    deleted: int = 0
    unknown_profile: dict = field(default_factory=lambda: defaultdict(int))
    bad: int = 0


def iter_ledger_rows(path: str, profile_map: dict[str, str], *,
                     default_version: int | None = None,
                     stats: FileStats | None = None,
                     batch_size: int = 20000) -> Iterator[dict]:
    """
    Stream one Parquet file and yield ledger dicts. Reads only the dimension
    columns plus the six metrics we use, in batches, so a large file never
    sits in memory whole.
    """
    import pyarrow.parquet as pq

    stats = stats if stats is not None else FileStats()
    clock = _Clock()
    pf = pq.ParquetFile(path)
    names = pf.schema_arrow.names
    dims = sorted(n for n in names if not n.startswith('metric.') and n not in KEY_EXCLUDE)
    metric_cols = {k: c for k, c in METRIC_COLS.items() if c in names}
    cols = dims + list(metric_cols.values()) + ([COL_VERSION] if COL_VERSION in names else [])

    for batch in pf.iter_batches(batch_size=batch_size, columns=cols):
        n = batch.num_rows
        data = {}
        for nm in cols:
            col = batch.column(nm)
            if col.null_count == n:
                continue
            data[nm] = col.to_pylist()
        key_cols = [(nm, data[nm]) for nm in dims if nm in data]
        none = [None] * n
        prof = data.get(COL_PROFILE, none)
        dts, hrs, tzs = data.get(COL_DATE, none), data.get(COL_HOUR, none), data.get(COL_TZ, none)
        prods, camps, ags = data.get(COL_AD_PRODUCT, none), data.get(COL_CAMPAIGN, none), data.get(COL_AD_GROUP, none)
        vers = data.get(COL_VERSION, none)
        plcs = data.get(COL_PLACEMENT, none)
        mvals = {k: data.get(c, none) for k, c in metric_cols.items()}
        for k in METRIC_COLS:
            mvals.setdefault(k, none)

        for i in range(n):
            stats.rows += 1
            pid = prof[i]
            mp = profile_map.get(str(pid)) if pid is not None else None
            if mp is None:
                stats.unknown_profile[str(pid)] += 1
                continue
            if dts[i] is None or hrs[i] is None or camps[i] is None:
                stats.bad += 1
                continue
            ad_d, loc_d, loc_h = clock(dts[i], int(hrs[i]), tzs[i], mp)
            m = {k: mvals[k][i] for k in METRIC_COLS}
            is_del = all(v is None for v in m.values())
            row = {
                'record_key':  record_key((nm, vals[i]) for nm, vals in key_cols if vals[i] is not None),
                'version':     int(vers[i]) if vers[i] is not None else int(default_version or 0),
                'marketplace': mp,
                'ad_date':     ad_d,
                'ad_hour':     int(hrs[i]),
                'local_date':  loc_d,
                'local_hour':  loc_h,
                'ad_product':  ad_product_code(prods[i]),
                'campaign_id': str(camps[i])[:32],
                'ad_group_id': str(ags[i])[:32] if ags[i] is not None else '',
                'placement':   placement_code(plcs[i]),
                'deleted':     is_del,
            }
            for k in INT_METRICS:
                row[k] = int(m[k] or 0)
            row['cost'] = Decimal(m['cost'] or 0)
            row['sales'] = Decimal(m['sales'] or 0)
            stats.kept += 1
            stats.deleted += is_del
            yield row


# ── ledger ───────────────────────────────────────────────────────────────────

LEDGER_COLS = ('record_key', 'version', 'marketplace', 'ad_date', 'ad_hour',
               'local_date', 'local_hour', 'ad_product', 'campaign_id', 'ad_group_id',
               'placement',
               'impressions', 'clicks', 'cost', 'sales', 'purchases', 'units',
               'deleted', 'updated_at')


def upsert_ledger(rows: Iterable[dict], force: bool = False) -> tuple[int, set, set]:
    """
    Insert/replace ledger rows; an existing row is replaced only by a HIGHER
    version (force=True: an equal version too, used to re-read files after a
    new column is added). Returns (rows sent, {(mp, ad_date)}, {(mp, local_date)}).
    Works on PostgreSQL and SQLite (same ON CONFLICT syntax).
    """
    from apps.dashboard.models import AmsV2Record

    ops = connection.ops
    table = ops.quote_name(AmsV2Record._meta.db_table)
    now = ops.adapt_datetimefield_value(timezone.now())
    upd = ', '.join(f'{c} = excluded.{c}' for c in LEDGER_COLS if c != 'record_key')
    row_ph = '(' + ', '.join(['%s'] * len(LEDGER_COLS)) + ')'

    # Dedupe within the call first: one statement may not touch a key twice.
    best: dict[str, dict] = {}
    for r in rows:
        cur = best.get(r['record_key'])
        if cur is None or r['version'] > cur['version']:
            best[r['record_key']] = r

    ad_dates, loc_dates = set(), set()
    items = list(best.values())
    for start in range(0, len(items), UPSERT_CHUNK):
        chunk = items[start:start + UPSERT_CHUNK]
        params = []
        for r in chunk:
            ad_dates.add((r['marketplace'], r['ad_date']))
            loc_dates.add((r['marketplace'], r['local_date']))
            params.extend((
                r['record_key'], r['version'], r['marketplace'],
                ops.adapt_datefield_value(r['ad_date']), r['ad_hour'],
                ops.adapt_datefield_value(r['local_date']), r['local_hour'],
                r['ad_product'], r['campaign_id'], r['ad_group_id'], r.get('placement', ''),
                r['impressions'], r['clicks'],
                ops.adapt_decimalfield_value(r['cost'], 14, 4),
                ops.adapt_decimalfield_value(r['sales'], 14, 4),
                r['purchases'], r['units'], r['deleted'], now,
            ))
        sql = (f'INSERT INTO {table} ({", ".join(LEDGER_COLS)}) VALUES '
               + ', '.join([row_ph] * len(chunk))
               + f' ON CONFLICT (record_key) DO UPDATE SET {upd}'
               + f' WHERE {table}.version {"<=" if force else "<"} excluded.version')
        with connection.cursor() as cur:
            cur.execute(sql, params)
    return len(items), ad_dates, loc_dates


def ledger_cutoff(today: date | None = None) -> date:
    today = today or timezone.now().date()
    return today - timedelta(days=settings.AMS_V2_LEDGER_DAYS)


def prune_ledger(today: date | None = None) -> int:
    from apps.dashboard.models import AmsV2Record
    n, _ = AmsV2Record.objects.filter(ad_date__lt=ledger_cutoff(today)).delete()
    return n


_SUMS = dict(impressions=Sum('impressions'), clicks=Sum('clicks'), cost=Sum('cost'),
             sales=Sum('sales'), purchases=Sum('purchases'), units=Sum('units'))


# ── rollups ──────────────────────────────────────────────────────────────────

def rebuild_daily(pairs: Iterable[tuple[str, date]], today: date | None = None) -> int:
    """Rebuild AmsV2CampaignDaily for each (marketplace, ads-account date)."""
    from apps.dashboard.models import AmsV2CampaignDaily, AmsV2Record

    cutoff = ledger_cutoff(today)
    written = 0
    for mp, d in sorted(set(pairs)):
        if d < cutoff:          # ledger no longer complete for this date
            logger.warning('ams_v2: skip daily rebuild %s %s (older than ledger)', mp, d)
            continue
        agg = (AmsV2Record.objects.filter(marketplace=mp, ad_date=d)
               .values('campaign_id', 'ad_product')
               .annotate(hours=Count('ad_hour', distinct=True), **_SUMS))
        objs = [AmsV2CampaignDaily(
                    marketplace=mp, date=d, campaign_id=a['campaign_id'],
                    ad_product=a['ad_product'],
                    impressions=a['impressions'] or 0, clicks=a['clicks'] or 0,
                    cost=a['cost'] or 0, sales=a['sales'] or 0,
                    purchases=a['purchases'] or 0, units=a['units'] or 0,
                    hours=a['hours'] or 0)
                for a in agg]
        with transaction.atomic():
            AmsV2CampaignDaily.objects.filter(marketplace=mp, date=d).delete()
            AmsV2CampaignDaily.objects.bulk_create(objs, batch_size=1000)
        written += len(objs)
    return written


def rebuild_campaign_hourly(pairs: Iterable[tuple[str, date]], today: date | None = None) -> int:
    """Rebuild AmsV2CampaignHourly for each (marketplace, LOCAL date). Kept forever."""
    from apps.dashboard.models import AmsV2CampaignHourly as CH, AmsV2Record

    cutoff = ledger_cutoff(today) + timedelta(days=1)
    written = 0
    for mp, d in sorted(set(pairs)):
        if d < cutoff:          # ledger no longer complete for this local day
            continue
        agg = (AmsV2Record.objects.filter(marketplace=mp, local_date=d)
               .values('local_hour', 'campaign_id', 'ad_product', 'placement')
               .annotate(**_SUMS))
        objs = [CH(marketplace=mp, date=d, hour=a['local_hour'], campaign_id=a['campaign_id'],
                   ad_product=a['ad_product'], placement=a['placement'] or '',
                   impressions=a['impressions'] or 0, clicks=a['clicks'] or 0,
                   cost=a['cost'] or 0, sales=a['sales'] or 0,
                   purchases=a['purchases'] or 0, units=a['units'] or 0)
                for a in agg
                if (a['cost'] or a['impressions'] or a['clicks'] or a['sales'] or a['purchases'])]
        with transaction.atomic():
            CH.objects.filter(marketplace=mp, date=d).delete()
            CH.objects.bulk_create(objs, batch_size=2000)
        written += len(objs)
    return written


def _campaign_names(mp: str, ids: Iterable[str]) -> dict[str, str]:
    from apps.dashboard.models import PPCCampaignSnapshot
    names = {}
    for cid, name in (PPCCampaignSnapshot.objects
                      .filter(marketplace=mp, campaign_id__in=list(set(ids)))
                      .exclude(campaign_name='')
                      .order_by('campaign_id', '-date')
                      .values_list('campaign_id', 'campaign_name')):
        names.setdefault(cid, name)
    return names


def hourly_floor(mp: str | None = None) -> date:
    """
    First local date v2 may write hourly rows for. Global AMS_V2_HOURLY_FROM
    (9 Dec 2026: USA history before it comes from v1); a marketplace can start
    earlier through AMS_V2_HOURLY_FROM_BY_MP — UK/AE/SA never had v1, so for
    them the 94-98%-complete v2 backfill is the only hourly history there is.
    """
    v = (getattr(settings, 'AMS_V2_HOURLY_FROM_BY_MP', {}) or {}).get(mp) if mp else None
    v = v or getattr(settings, 'AMS_V2_HOURLY_FROM', None)
    return date.fromisoformat(v) if v else date.min


def _local_today(mp: str) -> date:
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    tz = settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE)
    return _dt.now(ZoneInfo(tz)).date()


def mark_hourly_complete(mp: str, d: date, rows: int) -> bool:
    """
    Record sp_hourly as complete for a finished local day that v2 has written.
    Hourly Patterns only renders days with a successful sp_hourly log; that log
    was only ever written by sync_today_ppc for *today*, so a day whose last
    report was still running at midnight stayed 'pending' and was hidden even
    though its v2 hourly data was complete. Today is never marked (still filling).
    """
    if d >= _local_today(mp):
        return False
    from apps.dashboard.completeness import log_sync
    log_sync(mp, d, 'sp_hourly', 'ok' if rows else 'empty_from_amazon', rows_received=rows,
             report_id='ams_v2')
    return True


def purge_hourly_before_floor() -> int:
    """Remove v2 hourly rows dated before AMS_V2_HOURLY_FROM (only source='ams_v2')."""
    from apps.dashboard.models import PPCCampaignHourlySnapshot as H
    by_mp = getattr(settings, 'AMS_V2_HOURLY_FROM_BY_MP', {}) or {}
    n, _ = H.objects.filter(source='ams_v2', date__lt=hourly_floor()).exclude(marketplace__in=list(by_mp)).delete()
    for mp in by_mp:
        k, _ = H.objects.filter(source='ams_v2', marketplace=mp, date__lt=hourly_floor(mp)).delete()
        n += k
    return n


def rebuild_hourly(pairs: Iterable[tuple[str, date]], today: date | None = None) -> dict:
    """
    Write PPCCampaignHourlySnapshot (source='ams_v2') for each
    (marketplace, local date) — only for marketplaces listed in
    settings.AMS_V2_HOURLY_MARKETPLACES. Replaces that day's stream rows
    ('ams' and 'ams_v2'); a day that has a manual Seller-Central upload is
    left alone, because the hourly pages prefer manual rows for that day.
    """
    from apps.dashboard.models import AmsV2Record, PPCCampaignHourlySnapshot as H

    enabled = settings.AMS_V2_HOURLY_MARKETPLACES
    ledger_floor = ledger_cutoff(today) + timedelta(days=1)
    out = {'written': 0, 'skipped_manual': [], 'skipped_old': 0, 'marked_complete': 0}
    for mp, d in sorted(set(pairs)):
        if mp not in enabled:
            continue
        if d < max(ledger_floor, hourly_floor(mp)):
            out['skipped_old'] += 1
            continue
        if H.objects.filter(marketplace=mp, date=d, source='manual').exists():
            out['skipped_manual'].append((mp, d))
            continue
        agg = [a for a in (AmsV2Record.objects
                           .filter(marketplace=mp, local_date=d, ad_product__in=HOURLY_TYPES)
                           .values('local_hour', 'campaign_id', 'ad_product')
                           .annotate(**_SUMS))
               if (a['cost'] or a['impressions'] or a['clicks'] or a['sales'] or a['purchases'])]
        names = _campaign_names(mp, (a['campaign_id'] for a in agg))
        objs = [H(marketplace=mp, date=d, hour=a['local_hour'], campaign_id=a['campaign_id'],
                  campaign_name=names.get(a['campaign_id'], '')[:256]
                  or (f"Full-Funnel {a['campaign_id']}" if a['ad_product'] == 'ff' else ''),
                  campaign_type=a['ad_product'],
                  spend=Decimal(a['cost'] or 0).quantize(Decimal('0.01'), ROUND_HALF_UP),
                  impressions=a['impressions'] or 0, clicks=a['clicks'] or 0,
                  orders_7d=a['purchases'] or 0,
                  sales_7d=Decimal(a['sales'] or 0).quantize(Decimal('0.01'), ROUND_HALF_UP),
                  units_7d=a['units'] or 0, source='ams_v2')
                for a in agg]
        with transaction.atomic():
            H.objects.filter(marketplace=mp, date=d, source__in=['ams', 'ams_v2']).delete()
            H.objects.bulk_create(objs, batch_size=1000)
        out['written'] += len(objs)
        out['marked_complete'] += mark_hourly_complete(mp, d, len(objs))
    return out


# ── Full-Funnel → PPCCampaignSnapshot / DailyMetric ─────────────────────────

def full_funnel_totals(mp: str, dates: Iterable[date]) -> dict[date, dict]:
    """Full-Funnel totals per date from PPCCampaignSnapshot (campaign_type='ff')."""
    from apps.dashboard.models import PPCCampaignSnapshot
    out = {}
    for r in (PPCCampaignSnapshot.objects
              .filter(marketplace=mp, date__in=list(dates), campaign_type='ff')
              .values('date')
              .annotate(spend=Sum('spend'), sales=Sum('sales_7d'),
                        impressions=Sum('impressions'), clicks=Sum('clicks'))):
        out[r['date']] = {k: (r[k] or 0) for k in ('spend', 'sales', 'impressions', 'clicks')}
    return out


_ZERO = {'spend': Decimal('0'), 'sales': Decimal('0'), 'impressions': 0, 'clicks': 0}


def apply_full_funnel(pairs: Iterable[tuple[str, date]]) -> dict:
    """
    v3 reports have no Full-Funnel campaigns, so Pulse under-reports ad spend
    by exactly their cost. For each (marketplace, ads date): upsert the v2
    Full-Funnel campaigns into PPCCampaignSnapshot (campaign_type='ff'), then
    move DailyMetric by the CHANGE in the day's Full-Funnel totals.

    Invariant: DailyMetric.ppc_* includes the ff snapshot totals. backfill_ppc
    and apply_ppc_from_snapshots keep it (both add/include ff rows), so the
    delta here is always measured against what DailyMetric already holds.
    """
    from apps.dashboard.models import AmsV2CampaignDaily, DailyMetric, PPCCampaignSnapshot

    out = {'campaign_days': 0, 'daily_metric_rows': 0}
    if not settings.AMS_V2_FULL_FUNNEL:
        return out
    by_mp = defaultdict(set)
    for mp, d in pairs:
        by_mp[mp].add(d)

    q2 = Decimal('0.01')
    for mp, dates in by_mp.items():
        rows = list(AmsV2CampaignDaily.objects.filter(marketplace=mp, date__in=dates, ad_product='ff'))
        if not rows:
            continue
        dates = {r.date for r in rows}
        before = full_funnel_totals(mp, dates)
        objs = []
        for r in rows:
            spend = Decimal(r.cost).quantize(q2, ROUND_HALF_UP)
            sales = Decimal(r.sales).quantize(q2, ROUND_HALF_UP)
            objs.append(PPCCampaignSnapshot(
                marketplace=mp, date=r.date, campaign_id=r.campaign_id,
                campaign_name=f'Full-Funnel {r.campaign_id}', campaign_type='ff',
                impressions=r.impressions, clicks=r.clicks, spend=spend, sales_7d=sales,
                orders_7d=r.purchases, units_7d=r.units,
                acos=(spend / sales).quantize(Decimal('0.0001')) if sales else 0,
                roas=(sales / spend).quantize(Decimal('0.0001')) if spend else 0,
                cpc=(spend / r.clicks).quantize(Decimal('0.0001')) if r.clicks else 0,
                ctr=(Decimal(r.clicks) / r.impressions).quantize(Decimal('0.0001')) if r.impressions else 0,
            ))
        with transaction.atomic():
            PPCCampaignSnapshot.objects.bulk_create(
                objs, update_conflicts=True, unique_fields=['marketplace', 'date', 'campaign_id'],
                update_fields=['campaign_type', 'impressions', 'clicks', 'spend', 'sales_7d',
                               'orders_7d', 'units_7d', 'acos', 'roas', 'cpc', 'ctr'])
            after = full_funnel_totals(mp, dates)
            for d in dates:
                b, a = before.get(d, _ZERO), after.get(d, _ZERO)
                dm = DailyMetric.objects.filter(marketplace=mp, date=d).first()
                if dm is None:
                    continue
                spend = max(Decimal('0'), Decimal(dm.ppc_spend or 0) + Decimal(a['spend']) - Decimal(b['spend']))
                sales = max(Decimal('0'), Decimal(dm.ppc_sales or 0) + Decimal(a['sales']) - Decimal(b['sales']))
                impr = max(0, (dm.ppc_impressions or 0) + a['impressions'] - b['impressions'])
                clicks = max(0, (dm.ppc_clicks or 0) + a['clicks'] - b['clicks'])
                rev = Decimal(dm.revenue or 0)
                gm = Decimal(dm.contribution_margin or 0) - spend
                DailyMetric.objects.filter(pk=dm.pk).update(
                    ppc_spend=spend.quantize(q2, ROUND_HALF_UP), ppc_sales=sales.quantize(q2, ROUND_HALF_UP),
                    ppc_impressions=impr, ppc_clicks=clicks,
                    acos=(spend / sales).quantize(Decimal('0.0001')) if sales else 0,
                    roas=(sales / spend).quantize(Decimal('0.0001')) if spend else 0,
                    tacos=(spend / rev).quantize(Decimal('0.0001')) if rev else 0,
                    gross_margin=gm.quantize(q2, ROUND_HALF_UP),
                    gm_pct=(gm / rev).quantize(Decimal('0.0001')) if rev else 0,
                )
                out['daily_metric_rows'] += 1
        out['campaign_days'] += len(objs)
    return out


# ── reconciliation ──────────────────────────────────────────────────────────

def reconcile(mp: str, start: date, end: date) -> list[dict]:
    """
    Per date and ad type: v2 cost vs PPCCampaignSnapshot spend (v3 reports).
    Full-Funnel snapshot rows come from v2 itself, so they're excluded from
    the Pulse side and reported as v2-only.
    """
    from apps.dashboard.models import AmsV2CampaignDaily, PPCCampaignSnapshot

    from django.db.models import Max
    v2 = {}
    for r in (AmsV2CampaignDaily.objects
              .filter(marketplace=mp, date__gte=start, date__lte=end)
              .values('date', 'ad_product')
              .annotate(cost=Sum('cost'), hours=Max('hours'))):
        v2[(r['date'], r['ad_product'])] = {'cost': Decimal(r['cost'] or 0), 'hours': r['hours'] or 0}
    pulse = {}
    for r in (PPCCampaignSnapshot.objects
              .filter(marketplace=mp, date__gte=start, date__lte=end)
              .exclude(campaign_type='ff')
              .values('date', 'campaign_type').annotate(spend=Sum('spend'))):
        pulse[(r['date'], r['campaign_type'])] = Decimal(r['spend'] or 0)

    keys = sorted(set(v2) | set(pulse))
    out = []
    for d, t in keys:
        a = v2.get((d, t), {}).get('cost', Decimal('0'))
        b = pulse.get((d, t), Decimal('0'))
        out.append({'date': d, 'type': t, 'v2': a, 'pulse': b, 'diff': a - b,
                    'hours': v2.get((d, t), {}).get('hours', 0),
                    'pct': (float(a - b) / float(b) * 100) if b else None})
    return out

"""
ingest_ams_v2 — consume the Amazon Marketing Stream v2 `ads-performance` feed.

Each SQS message names one hourly batch (one or more Parquet files in S3).
For every message:
  1. download each file to a temp path and stream it (pyarrow, column subset)
  2. upsert each record into AmsV2Record — replaced only by a higher
     streamBatch.version; all-null metrics = delete
After every --commit-every messages (and at the end):
  3. rebuild AmsV2CampaignDaily for the ads dates touched
  4. rebuild PPCCampaignHourlySnapshot (source='ams_v2') for the local dates
     touched — only marketplaces in settings.AMS_V2_HOURLY_MARKETPLACES
  5. Full-Funnel → PPCCampaignSnapshot + DailyMetric (settings.AMS_V2_FULL_FUNNEL)
  6. delete the SQS messages. A message is deleted only after its rows and the
     rollups are committed; a failed file leaves its message on the queue
     (it returns after the visibility timeout; 5 failures → dead-letter queue).

Idempotent: re-processing a file changes nothing.

Usage:
    python manage.py ingest_ams_v2                        # drain up to --max-messages
    python manage.py ingest_ams_v2 --max-messages 0 --prune   # prune ledger only
    python manage.py ingest_ams_v2 --s3-prefix 'streamDatasetId=ads-performance-v1/granularity=hourly/year=2026/month=12/day=15/'
    python manage.py ingest_ams_v2 --file /tmp/x.parquet  # local file (testing)
    python manage.py ingest_ams_v2 --dry-run              # parse + count, no writes, no deletes
"""
from __future__ import annotations

import fcntl
import os
import tempfile
import time
from collections import defaultdict

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.dashboard import ams_v2


class Command(BaseCommand):
    help = 'Consume AMS v2 ads-performance batches (SQS → S3 Parquet) into Pulse.'

    def add_arguments(self, parser):
        parser.add_argument('--max-messages', type=int, default=500,
                            help='SQS messages to process this run (default 500; 0 = none).')
        parser.add_argument('--commit-every', type=int, default=40,
                            help='Rebuild rollups + delete messages every N messages (default 40).')
        parser.add_argument('--max-seconds', type=int, default=240,
                            help='Stop receiving after this many seconds (default 240).')
        parser.add_argument('--s3-prefix', default=None,
                            help='Re-process every Parquet object under this prefix instead of SQS.')
        parser.add_argument('--file', action='append', default=[],
                            help='Process a local Parquet file (repeatable).')
        parser.add_argument('--prune', action='store_true',
                            help='Delete ledger rows older than AMS_V2_LEDGER_DAYS.')
        parser.add_argument('--force', action='store_true',
                            help='Re-apply records whose version equals the stored one '
                                 '(re-reading files after a new column was added).')
        parser.add_argument('--dry-run', action='store_true',
                            help='Parse and count only: no DB writes, no SQS deletes.')

    # ─────────────────────────────────────────────────────────────────────
    def handle(self, *args, **o):
        lock_fh = open(os.path.join(tempfile.gettempdir(), 'ix_ingest_ams_v2.lock'), 'w')
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stdout.write('⏭  another ingest_ams_v2 is running — skipping.')
            return
        try:
            self._run(o)
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()

    def _run(self, o):
        t0 = time.time()
        self.dry = o['dry_run']
        self.force = o['force']
        self.profiles = ams_v2.profile_marketplace_map()
        if not self.profiles:
            raise CommandError('No ads_profile_id configured on any AmazonAPIConfig.')
        self.totals = defaultdict(int)
        self.unknown = defaultdict(int)
        self.ad_dates, self.loc_dates = set(), set()

        if o['file']:
            for path in o['file']:
                self._process_path(path, None)
            self._finalize([])
        elif o['s3_prefix']:
            self._from_prefix(o['s3_prefix'])
        elif o['max_messages'] > 0:
            self._from_queue(o['max_messages'], o['commit_every'], o['max_seconds'], t0)

        if o['prune'] and not self.dry:
            n = ams_v2.prune_ledger()
            self.stdout.write(f'  pruned {n} ledger rows older than {ams_v2.ledger_cutoff()}')
            n = ams_v2.purge_hourly_before_floor()
            self.stdout.write(f'  removed {n} v2 hourly rows before {ams_v2.hourly_floor()}')

        t = self.totals
        msg = (f"✓ ams_v2: msgs={t['messages']} files={t['files']} rows={t['rows']} "
               f"kept={t['kept']} deleted={t['deleted']} upserted={t['upserted']} "
               f"failed_files={t['failed']} daily_rows={t['daily_rows']} "
               f"hourly_rows={t['hourly_rows']} campaign_hourly_rows={t['campaign_hourly_rows']} ff_days={t['ff_days']} "
               f"in {time.time() - t0:.0f}s")
        self.stdout.write(self.style.SUCCESS(msg))
        if self.unknown:
            self.stdout.write(self.style.WARNING(
                f'  rows from unmapped ads profiles (skipped): {dict(self.unknown)}'))

    # ── sources ─────────────────────────────────────────────────────────
    def _clients(self):
        import boto3
        cfg = settings.AMS_V2
        kw = dict(region_name=cfg['region'])
        if settings.AWS_ACCESS_KEY_ID:
            kw.update(aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                      aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY)
        return boto3.client('s3', **kw), boto3.client('sqs', **kw)

    def _from_queue(self, max_messages, commit_every, max_seconds, t0):
        queue = settings.AMS_V2.get('queue_url')
        if not queue:
            raise CommandError('settings.AMS_V2["queue_url"] is not set (AMS_V2_QUEUE_URL).')
        self.s3, sqs = self._clients()
        pending = []                      # receipt handles ready to delete
        seen = 0
        while seen < max_messages and time.time() - t0 < max_seconds:
            resp = sqs.receive_message(
                QueueUrl=queue, MaxNumberOfMessages=min(10, max_messages - seen),
                WaitTimeSeconds=2, VisibilityTimeout=900)
            msgs = resp.get('Messages') or []
            if not msgs:
                break
            for m in msgs:
                seen += 1
                self.totals['messages'] += 1
                try:
                    version, uris = ams_v2.parse_message(m['Body'])
                    for uri in uris:
                        self._process_uri(uri, version)
                    pending.append(m['ReceiptHandle'])
                except Exception as e:      # leave on queue → retried / DLQ
                    self.totals['failed'] += 1
                    self.stderr.write(f'  ✗ message {m.get("MessageId")}: {e}')
            if len(pending) >= commit_every:
                self._finalize(pending, sqs, queue)
                pending = []
        self._finalize(pending, sqs, queue)

    def _from_prefix(self, prefix):
        bucket = settings.AMS_V2.get('bucket')
        if not bucket:
            raise CommandError('settings.AMS_V2["bucket"] is not set (AMS_V2_BUCKET).')
        self.s3, _ = self._clients()
        n = 0
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get('Contents') or []:
                if obj['Key'].endswith('.parquet'):
                    try:
                        self._process_uri(f's3://{bucket}/{obj["Key"]}', None)
                    except Exception as e:
                        self.totals['failed'] += 1
                        self.stderr.write(f'  ✗ {obj["Key"]}: {e}')
                    n += 1
                    if n % 50 == 0:
                        self._finalize([])
        self._finalize([])

    # ── per file ────────────────────────────────────────────────────────
    def _process_uri(self, uri, version):
        bucket, key = ams_v2.parse_s3_uri(uri)
        fd, path = tempfile.mkstemp(suffix='.parquet', prefix='amsv2_')
        os.close(fd)
        try:
            self.s3.download_file(bucket, key, path)
            self._process_path(path, version)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _process_path(self, path, version):
        stats = ams_v2.FileStats()
        rows = ams_v2.iter_ledger_rows(path, self.profiles, default_version=version, stats=stats)
        if self.dry:
            for _ in rows:
                pass
            n = 0
        else:
            n, ad_d, loc_d = ams_v2.upsert_ledger(rows, force=self.force)
            self.ad_dates |= ad_d
            self.loc_dates |= loc_d
        self.totals['files'] += 1
        self.totals['rows'] += stats.rows
        self.totals['kept'] += stats.kept
        self.totals['deleted'] += stats.deleted
        self.totals['upserted'] += n
        for pid, c in stats.unknown_profile.items():
            self.unknown[pid] += c

    # ── rollups + ack ───────────────────────────────────────────────────
    def _finalize(self, receipts, sqs=None, queue=None):
        if not self.dry and (self.ad_dates or self.loc_dates):
            self.totals['daily_rows'] += ams_v2.rebuild_daily(self.ad_dates)
            self.totals['campaign_hourly_rows'] += ams_v2.rebuild_campaign_hourly(self.loc_dates)
            h = ams_v2.rebuild_hourly(self.loc_dates)
            self.totals['hourly_rows'] += h['written']
            for mp, d in h['skipped_manual']:
                self.stdout.write(f'  · hourly {mp} {d}: manual upload present — left as is')
            ff = ams_v2.apply_full_funnel(self.ad_dates)
            self.totals['ff_days'] += ff['campaign_days']
            self.ad_dates, self.loc_dates = set(), set()
        if receipts and sqs is not None and not self.dry:
            for i in range(0, len(receipts), 10):
                sqs.delete_message_batch(QueueUrl=queue, Entries=[
                    {'Id': str(j), 'ReceiptHandle': rh}
                    for j, rh in enumerate(receipts[i:i + 10])])

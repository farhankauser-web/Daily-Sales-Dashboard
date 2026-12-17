"""
Hourly dayparting executor (Phase 3) — the only code that changes Amazon.

Every run, per marketplace:
  1. Lock: one process (file lock) and one run per local hour (DaypartRun).
  2. Read Amazon's CURRENT settings for every scheduled campaign.
  3. Work out the correct settings for THIS hour from each schedule and its
     base values. Targets are absolute (base x multiplier, base + top-up),
     so a rerun, a retry or a missed hour can never compound anything.
  4. Detect edits made outside Pulse (Amazon value equal to neither the base
     nor what Pulse last set): the edit becomes the new base, never undone.
  5. Send only the differences, in batches; record every change.
  6. Read Amazon back; a change is 'applied' only once Amazon shows it.
  7. Failures: recorded per change, the rest of the run continues; an
     alert on the first failure; two failing runs in a row pause the schedule
     and restore its base.

Pause rules: Pulse re-enables only campaigns it paused itself
(pulse_paused_campaign). A campaign paused outside Pulse is left alone and its
schedule skipped; one re-enabled outside Pulse during a pause window is not
paused again until that window ends. Archived or ended campaigns are never
enabled.

Kill switch (DaypartControl.execution_enabled = False): every schedule's
settings are put back to base. dry_run = True: changes are computed and
logged as 'dry_run', nothing is sent.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from . import insights as ins
from .ads_cm import CMError, CMWriter, bid_payload, campaign_payload
from .models import (AdsBidEntity, AdsCampaign, AdsSettingChange, DaypartBase, DaypartChange,
                     DaypartControl, DaypartRun, DaypartSchedule, DaypartTopup)

logger = logging.getLogger(__name__)

MIN_BID = {'usa': Decimal('0.02'), 'ca': Decimal('0.02'), 'uk': Decimal('0.02'),
           'ae': Decimal('0.24'), 'sa': Decimal('0.10')}
ADS_TZ = {'usa': 'America/Los_Angeles', 'ca': 'America/Los_Angeles', 'uk': 'Europe/London',
          'ae': 'Asia/Dubai', 'sa': 'Asia/Riyadh'}
CAMPAIGN_FIELDS = ('budget', 'state', 'placement_top', 'placement_rest', 'placement_product')
VERIFY_WAIT = 4          # seconds before reading Amazon back
OFF_BASE_ALERT = timedelta(hours=2)


def q2(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal('0.01'), ROUND_HALF_UP)


def S(field: str, v) -> str:
    """Canonical string for comparing and logging a value."""
    if v is None:
        return ''
    if field in ('bid', 'budget'):
        return str(q2(v))
    if field.startswith('placement_'):
        return str(int(v))
    return str(v).lower()


def ads_date(mp, now) -> date:
    return now.astimezone(ZoneInfo(ADS_TZ.get(mp, 'UTC'))).date()


def _alert(title, body, mp, severity='warning'):
    try:
        from apps.core.alerts import raise_alert
        raise_alert(title, body, severity=severity, category='ppc', marketplace=mp)
    except Exception:
        logger.exception('alert failed')


# ── reading Amazon ──────────────────────────────────────────────────────────
def read_state(client: CMWriter, schedules) -> tuple[dict, dict]:
    """({campaign_id: campaign dict}, {campaign_id: [bid entity dicts]}) fresh from Amazon."""
    by_ap = defaultdict(list)
    for s in schedules:
        by_ap[s.ad_product].append(s.campaign_id)
    camps, bids = {}, defaultdict(list)
    for ap, ids in by_ap.items():
        for c in client.campaigns_by_id(ap, ids):
            camps[c['campaign_id']] = c
        for b in client.bids_by_campaign(ap, ids):
            bids[b['campaign_id']].append(b)
    return camps, bids


# ── bases ───────────────────────────────────────────────────────────────────
def capture_base(s: DaypartSchedule, camp: dict, bids: list[dict]):
    rows = []
    for f in CAMPAIGN_FIELDS:
        if camp.get(f) is not None:
            rows.append(DaypartBase(schedule=s, marketplace=s.marketplace, ad_product=s.ad_product,
                                    campaign_id=s.campaign_id, entity_type='campaign', entity_id=s.campaign_id,
                                    field=f, base_value=S(f, camp[f])))
    for b in bids:
        if b['state'] == 'enabled' and b['bid'] is not None:
            rows.append(DaypartBase(schedule=s, marketplace=s.marketplace, ad_product=s.ad_product,
                                    campaign_id=s.campaign_id, entity_type=b['entity_type'], entity_id=b['entity_id'],
                                    field='bid', base_value=S('bid', b['bid'])))
    DaypartBase.objects.filter(schedule=s).delete()
    DaypartBase.objects.bulk_create(rows)
    return len(rows)


# ── planning ────────────────────────────────────────────────────────────────
class Planned:
    __slots__ = ('schedule', 'ad_product', 'campaign_id', 'entity_type', 'entity_id', 'field',
                 'before', 'target', 'lever', 'entity', 'base_row')

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


def _topup_target(s, mp, now, local_d, local_h, base_budget: Decimal, notes: list):
    """Absolute budget for now: base, or base + today's single top-up."""
    if not s.use_budget or not s.topup_plan:
        return base_budget, None
    plan = s.topup_plan[local_d] if len(s.topup_plan) == 7 else None
    ad = ads_date(mp, now)
    t = DaypartTopup.objects.filter(schedule=s, ads_date=ad).first()
    if t and t.restored_at:
        return base_budget, t                          # cancelled for today (budget edited outside Pulse)
    if not plan or local_h < int(plan['from_hour']):
        return base_budget, t
    amount = q2(plan['amount'])
    if s.topup_daily_cap is not None:
        amount = min(amount, q2(s.topup_daily_cap))
    if s.topup_monthly_cap is not None:
        used = (DaypartTopup.objects.filter(schedule=s, ads_date__year=ad.year, ads_date__month=ad.month)
                .exclude(ads_date=ad).aggregate(x=Sum('allocated'))['x'] or Decimal('0'))
        amount = max(Decimal('0'), min(amount, q2(s.topup_monthly_cap) - used))
        if amount == 0:
            notes.append('monthly top-up cap reached')
    if amount <= 0:
        return base_budget, t
    if t is None:
        t = DaypartTopup.objects.create(schedule=s, marketplace=mp, campaign_id=s.campaign_id, ads_date=ad,
                                        base_budget=base_budget, allocated=amount)
    return base_budget + q2(t.allocated), t           # absolute: current base + one top-up, never stacked


def plan_schedule(s: DaypartSchedule, camp: dict | None, bids: list[dict], now, restore: bool) -> tuple[list, list]:
    """Return (planned changes, notes). Mutates base rows / flags for outside edits (saved by caller)."""
    mp = s.marketplace
    notes, out = [], []
    d, h, _ = _slot(mp, now)
    if camp is None:
        return [], ['campaign not returned by Amazon (archived or deleted)']
    bases = {(b.entity_type, b.entity_id, b.field): b for b in DaypartBase.objects.filter(schedule=s)}
    today = now.astimezone(ins.mp_tz(mp)).date()

    # ── campaign state / pause lever ────────────────────────────────────
    cur_state = camp['state']
    ended = camp['state'] == 'archived' or (camp.get('end_date') and camp['end_date'] < today)
    if ended:
        s.pulse_paused_campaign = False
        return [], ['campaign archived or past its end date: nothing changed, never re-enabled']
    paused_outside = cur_state == 'paused' and not s.pulse_paused_campaign
    if paused_outside and not restore:
        return [], ['campaign paused outside Pulse: schedule skipped (manual decision wins)']
    if paused_outside:
        notes.append('campaign paused outside Pulse: bids/budget restored, campaign left paused')
    if cur_state == 'enabled' and s.pulse_paused_campaign:
        s.pulse_paused_campaign = False                       # someone switched it back on
        s.pause_suppressed = True
        notes.append('campaign re-enabled outside Pulse during a pause window: not paused again until the window ends')
    want_pause = bool(s.use_pause and s.pause_grid and s.pause_grid[d][h]) and not restore
    if not want_pause:
        s.pause_suppressed = False
    if want_pause and cur_state == 'enabled' and not s.pause_suppressed:
        out.append(Planned(schedule=s, ad_product=s.ad_product, campaign_id=s.campaign_id, entity_type='campaign',
                           entity_id=s.campaign_id, field='state', before='enabled', target='paused', lever='pause'))
    elif not want_pause and cur_state == 'paused' and s.pulse_paused_campaign:
        out.append(Planned(schedule=s, ad_product=s.ad_product, campaign_id=s.campaign_id, entity_type='campaign',
                           entity_id=s.campaign_id, field='state', before='paused', target='enabled',
                           lever='restore' if restore else 'pause'))

    def outside_edit(row, cur_str):
        """Adopt a value changed outside Pulse as the new base."""
        if row.last_set_value and cur_str != row.last_set_value and cur_str != row.base_value:
            notes.append(f'{row.entity_type} {row.entity_id} {row.field} changed outside Pulse '
                         f'({row.last_set_value} -> {cur_str}): adopted as new base')
            row.base_value, row.updated_from = cur_str, 'manual_edit'
            row.last_set_value, row.last_set_at = cur_str, now
            row.save()
            return True
        if not row.last_set_value and cur_str != row.base_value:
            row.base_value, row.updated_from = cur_str, 'manual_edit'
            row.save()
            return True
        return False

    # ── budget ──────────────────────────────────────────────────────────
    brow = bases.get(('campaign', s.campaign_id, 'budget'))
    if brow is not None and camp.get('budget') is not None:
        cur = S('budget', camp['budget'])
        edited = outside_edit(brow, cur)
        if edited and s.use_budget:
            t = DaypartTopup.objects.filter(schedule=s, ads_date=ads_date(mp, now)).first()
            if t and not t.restored_at:
                t.restored_at = now; t.save(update_fields=['restored_at'])
                notes.append('budget edited outside Pulse: today’s top-up cancelled')
        if s.use_budget or (restore and brow.last_set_value and brow.last_set_value != brow.base_value):
            tgt = q2(brow.base_value) if restore else _topup_target(s, mp, now, d, h, q2(brow.base_value), notes)[0]
            if S('budget', tgt) != cur:
                out.append(Planned(schedule=s, ad_product=s.ad_product, campaign_id=s.campaign_id, entity_type='campaign',
                                   entity_id=s.campaign_id, field='budget', before=cur, target=S('budget', tgt),
                                   lever='restore' if restore else 'budget', base_row=brow))

    # ── placements ──────────────────────────────────────────────────────
    for p in ('top', 'rest', 'product'):
        f = f'placement_{p}'
        prow = bases.get(('campaign', s.campaign_id, f))
        if prow is None or camp.get(f) is None:
            continue
        cur = S(f, camp[f])
        outside_edit(prow, cur)
        managed = s.use_placement and s.placement_grid.get(p)
        if not managed and not (restore and prow.last_set_value and prow.last_set_value != prow.base_value):
            continue
        tgt = prow.base_value if restore or not managed else str(int(s.placement_grid[p][d][h]))
        if tgt != cur:
            out.append(Planned(schedule=s, ad_product=s.ad_product, campaign_id=s.campaign_id, entity_type='campaign',
                               entity_id=s.campaign_id, field=f, before=cur, target=tgt,
                               lever='restore' if restore else 'placement', base_row=prow))

    # ── bids ────────────────────────────────────────────────────────────
    m = Decimal(str(s.bid_grid[d][h])) if (s.use_bids and not restore) else Decimal('1')
    floor = MIN_BID.get(mp, Decimal('0.02'))
    seen = set()
    for b in bids:
        if b['state'] != 'enabled' or b['bid'] is None:
            continue
        key = (b['entity_type'], b['entity_id'], 'bid')
        seen.add(key)
        row = bases.get(key)
        cur = S('bid', b['bid'])
        if row is None:                                     # new keyword/target since Apply
            row = DaypartBase.objects.create(schedule=s, marketplace=mp, ad_product=s.ad_product, campaign_id=s.campaign_id,
                                             entity_type=b['entity_type'], entity_id=b['entity_id'], field='bid',
                                             base_value=cur, updated_from='first_seen')
            notes.append(f'new {b["entity_type"]} {b["entity_id"]}: base {cur}')
        else:
            outside_edit(row, cur)
        if not s.use_bids and not (restore and row.last_set_value and row.last_set_value != row.base_value):
            continue
        tgt = S('bid', max(floor, q2(Decimal(row.base_value) * m)))   # base x multiplier, never compounding
        if tgt != cur:
            out.append(Planned(schedule=s, ad_product=s.ad_product, campaign_id=s.campaign_id, entity_type=b['entity_type'],
                               entity_id=b['entity_id'], field='bid', before=cur, target=tgt,
                               lever='restore' if restore else 'bids', entity=b, base_row=row))
    # bases for entities that disappeared (archived) are dropped
    gone = [r.pk for k, r in bases.items() if r.field == 'bid' and k not in seen]
    if gone:
        DaypartBase.objects.filter(pk__in=gone).delete()
    return out, notes


def _slot(mp, now):
    t = now.astimezone(ins.mp_tz(mp))
    return t.weekday(), t.hour, t


# ── applying ────────────────────────────────────────────────────────────────
def apply(client: CMWriter | None, planned: list[Planned], camps: dict, run, dry_run: bool) -> list[DaypartChange]:
    dry_run = dry_run or client is None          # no Amazon connection = nothing can be sent
    changes = []
    if not planned:
        return changes
    groups = defaultdict(list)
    for p in planned:
        groups[(p.ad_product, p.entity_type)].append(p)
    results = {}
    for (ap, et), items in groups.items():
        if et == 'campaign':
            per = defaultdict(dict)
            for p in items:
                per[p.campaign_id][p.field] = p.target
            body = [{'id': cid, **campaign_payload(ap, camps[cid]['raw'], fields)} for cid, fields in per.items()]
        else:
            body = [{'id': p.entity_id, **bid_payload(ap, p.entity, p.target)} for p in items]
        if dry_run:
            res = {str(b['id']): (True, 'dry run') for b in body}
        else:
            try:
                res = client.update(ap, et, body)
            except CMError as e:
                res = {str(b['id']): (False, str(e)[:300]) for b in body}
        for p in items:
            results[id(p)] = res.get(str(p.entity_id if et != 'campaign' else p.campaign_id), (False, 'no result'))
    for p in planned:
        ok, msg = results[id(p)]
        changes.append(DaypartChange(run=run, schedule=p.schedule, marketplace=p.schedule.marketplace, ad_product=p.ad_product,
                                     campaign_id=p.campaign_id, entity_type=p.entity_type, entity_id=p.entity_id,
                                     field=p.field, lever=p.lever, before_value=p.before, target_value=p.target,
                                     status=('dry_run' if dry_run else ('sent' if ok else 'failed')), reason=msg[:300]))
    return changes


def verify(client: CMWriter, schedules, changes: list[DaypartChange], now):
    """Read Amazon back; mark each sent change applied or verify_failed; record confirmed values."""
    sent = [c for c in changes if c.status == 'sent']
    if not sent:
        return
    time.sleep(VERIFY_WAIT)
    for attempt in range(2):
        affected = {c.campaign_id for c in sent}
        scheds = [s for s in schedules if s.campaign_id in affected]
        camps, bids = read_state(client, scheds)
        bidmap = {(b['entity_type'], b['entity_id']): b for bl in bids.values() for b in bl}
        pending = []
        for c in sent:
            if c.entity_type == 'campaign':
                v = S(c.field, (camps.get(c.campaign_id) or {}).get(c.field))
            else:
                v = S('bid', (bidmap.get((c.entity_type, c.entity_id)) or {}).get('bid'))
            c.confirmed_value = v
            if v == c.target_value:
                c.status = 'applied'
            else:
                pending.append(c)
        if not pending or attempt:
            for c in pending:
                c.status, c.reason = 'verify_failed', (c.reason + ' | Amazon shows ' + (c.confirmed_value or 'nothing'))[:300]
            return
        sent = pending
        time.sleep(VERIFY_WAIT * 2)


def record(changes: list[DaypartChange], planned: list[Planned], now):
    """Persist changes; for confirmed ones update bases, flags and the settings mirror."""
    by_id = {(p.entity_type, p.entity_id, p.field, p.campaign_id): p for p in planned}
    DaypartChange.objects.bulk_create(changes)
    for c in changes:
        if c.status != 'applied':
            continue
        p = by_id.get((c.entity_type, c.entity_id, c.field, c.campaign_id))
        if p and p.base_row is not None:
            p.base_row.last_set_value, p.base_row.last_set_at = c.confirmed_value, now
            p.base_row.save(update_fields=['last_set_value', 'last_set_at', 'updated_at'])
        s = c.schedule
        if c.field == 'state':
            s.pulse_paused_campaign = c.confirmed_value == 'paused'
        if c.field == 'budget' and s.use_budget:
            t = DaypartTopup.objects.filter(schedule=s, ads_date=ads_date(c.marketplace, now)).first()
            if t:
                if q2(c.confirmed_value) > q2(t.base_budget) and not t.applied_at:
                    t.applied_at = now; t.save(update_fields=['applied_at'])
        # mirror + history labelled 'pulse'
        if c.entity_type == 'campaign':
            AdsCampaign.objects.filter(marketplace=c.marketplace, campaign_id=c.campaign_id).update(
                **{c.field: (Decimal(c.confirmed_value) if c.field == 'budget' else
                             int(c.confirmed_value) if c.field.startswith('placement_') else c.confirmed_value)},
                last_change_at=now, last_change_source='pulse')
        else:
            AdsBidEntity.objects.filter(marketplace=c.marketplace, ad_product=c.ad_product, entity_type=c.entity_type,
                                        entity_id=c.entity_id).update(bid=Decimal(c.confirmed_value), last_change_at=now,
                                                                      last_change_source='pulse')
        AdsSettingChange.objects.create(marketplace=c.marketplace, ad_product=c.ad_product, entity_type=c.entity_type,
                                        entity_id=c.entity_id, campaign_id=c.campaign_id, field=c.field,
                                        old_value=c.before_value, new_value=c.confirmed_value, source='pulse', observed_at=now)


# ── top-up spend accounting ─────────────────────────────────────────────────
def settle_topups(mp, now):
    """Fill day spend and extra spend for top-ups on finished ads days."""
    from apps.dashboard.models import AmsV2CampaignDaily
    today = ads_date(mp, now)
    for t in DaypartTopup.objects.filter(marketplace=mp, ads_date__lt=today, day_spend=None):
        cost = (AmsV2CampaignDaily.objects.filter(marketplace=mp, date=t.ads_date, campaign_id=t.campaign_id)
                .aggregate(x=Sum('cost'))['x'])
        if cost is None:
            continue
        t.day_spend = q2(cost)
        t.extra_spent = max(Decimal('0'), q2(cost) - q2(t.base_budget)) if t.applied_at else Decimal('0')
        t.save(update_fields=['day_spend', 'extra_spent'])


# ── one marketplace, one hour ───────────────────────────────────────────────
def spend_today(mp, campaign_ids, now) -> Decimal:
    from apps.dashboard.models import AmsV2CampaignHourly
    d = now.astimezone(ins.mp_tz(mp)).date()
    return q2(AmsV2CampaignHourly.objects.filter(marketplace=mp, date=d, campaign_id__in=campaign_ids)
              .aggregate(x=Sum('cost'))['x'] or 0)


def run_marketplace(mp: str, client: CMWriter | None, now=None, force=False, only=None) -> dict:
    now = now or timezone.now()
    ctl = DaypartControl.get()
    d, h, local = _slot(mp, now)
    run = None
    if only is None:
        try:
            with transaction.atomic():
                run = DaypartRun.objects.create(marketplace=mp, local_date=local.date(), local_hour=h)
        except IntegrityError:
            run = DaypartRun.objects.get(marketplace=mp, local_date=local.date(), local_hour=h)
            if run.status == 'ok' and not force:
                return {'skipped': 'already ran this hour'}
            if run.status == 'running' and run.started_at > now - timedelta(minutes=15) and not force:
                return {'skipped': 'another run in progress'}
            run.attempt += 1; run.status = 'running'; run.save(update_fields=['attempt', 'status'])

    qs = DaypartSchedule.objects.filter(marketplace=mp)
    qs = qs.filter(pk__in=[only.pk]) if only is not None else qs.filter(status='active') | qs.filter(restore_pending=True)
    schedules = list(qs.distinct())
    counts = defaultdict(int)
    if not schedules:
        _finish(run, 'ok', counts, now)
        return dict(counts)

    # spend ceiling: crossing it pauses every schedule in the marketplace
    ceiling = (ctl.daily_spend_ceiling or {}).get(mp)
    if ceiling and ctl.execution_enabled:
        spent = spend_today(mp, [s.campaign_id for s in schedules if s.status == 'active'], now)
        if spent > q2(ceiling):
            for s in schedules:
                if s.status == 'active':
                    s.status, s.restore_pending, s.paused_at = 'paused', True, now
                    s.last_run_note = f'paused: daily spend {spent} over ceiling {ceiling}'
                    s.save()
            _alert(f'Dayparting paused in {mp.upper()}: spend ceiling crossed',
                   f'Scheduled campaigns spent {spent} today, over the {ceiling} ceiling. All schedules in {mp.upper()} '
                   f'are paused and being restored to base.', mp, 'critical')

    try:
        camps, bids = read_state(client, schedules) if client else ({}, {})
    except CMError as e:
        _finish(run, 'failed', counts, now, f'Amazon read failed: {e}')
        _alert(f'Dayparting run failed in {mp.upper()}', f'Could not read campaigns from Amazon: {e}. Nothing was changed.', mp)
        return {'failed': str(e)}

    planned_all, notes_by = [], {}
    for s in schedules:
        restore = (not ctl.execution_enabled) or s.restore_pending or s.status != 'active'
        planned, notes = plan_schedule(s, camps.get(s.campaign_id), bids.get(s.campaign_id, []), now, restore)
        planned_all += planned
        notes_by[s.pk] = notes
    dry = ctl.dry_run or client is None
    changes = apply(client, planned_all, camps, run, dry)
    if not dry and client:
        verify(client, schedules, changes, now)
    record(changes, planned_all, now)

    by_s = defaultdict(list)
    for c in changes:
        by_s[c.schedule_id].append(c)
        counts[c.status] += 1
    for s in schedules:
        cs = by_s.get(s.pk, [])
        bad = [c for c in cs if c.status in ('failed', 'verify_failed')]
        s.last_run_at = now
        s.last_run_status = 'failed' if bad else ('dry_run' if dry and cs else 'ok')
        s.last_run_note = ('; '.join(notes_by.get(s.pk, [])) or (f'{len(cs)} changes' if cs else 'no change needed'))[:500]
        if bad:
            s.fail_streak += 1
            camp_name = (camps.get(s.campaign_id) or {}).get('name') or s.campaign_id
            if s.fail_streak >= 2 and s.status == 'active':
                s.status, s.restore_pending, s.paused_at = 'paused', True, now
                _alert(f'Dayparting schedule paused: {camp_name}',
                       f'{len(bad)} changes failed in two runs in a row ({bad[0].reason}). The schedule is paused and '
                       f'its settings are being restored to base.', s.marketplace, 'critical')
            else:
                _alert(f'Dayparting change failed: {camp_name}',
                       f'{len(bad)} of {len(cs)} changes did not apply ({bad[0].reason}). Pulse will re-check next run.',
                       s.marketplace)
        else:
            s.fail_streak = 0
            if s.restore_pending and not any(c.status in ('dry_run',) for c in cs):
                s.restore_pending = False
        # off-base too long
        if s.restore_pending and s.paused_at and now - s.paused_at > OFF_BASE_ALERT:
            _alert(f'Dayparting restore overdue: {s.campaign_id}',
                   'A paused schedule has not been restored to base for over 2 hours. Check the change log.', s.marketplace, 'critical')
        s.save()
    settle_topups(mp, now)
    status = 'partial' if counts.get('failed') or counts.get('verify_failed') else 'ok'
    _finish(run, status, counts, now)
    return dict(counts)


def _finish(run, status, counts, now, note=''):
    if run is None:
        return
    run.status, run.counts, run.finished_at, run.note = status, dict(counts), now, note
    run.save(update_fields=['status', 'counts', 'finished_at', 'note'])


# ── activation / pause (called from the UI) ─────────────────────────────────
def activate(s: DaypartSchedule, user_email: str, client: CMWriter | None, now=None) -> dict:
    from .conflicts import blocking, check
    now = now or timezone.now()
    ctl = DaypartControl.get()
    if not ctl.execution_enabled:
        raise ValueError('Dayparting execution is switched off (kill switch). Switch it on first.')
    if s.status not in ('draft', 'recommended', 'paused'):
        raise ValueError(f'A {s.status} schedule cannot be activated.')
    findings = check(s)
    if blocking(findings):
        raise ValueError('Blocked: ' + '; '.join(f['message'] for f in findings if f['level'] == 'block'))
    camps, bids = read_state(client, [s]) if client else ({}, {})
    camp = camps.get(s.campaign_id)
    if camp is None:
        raise ValueError('Amazon did not return this campaign.')
    if camp['state'] != 'enabled':
        raise ValueError(f'Campaign is {camp["state"]} on Amazon; enable it there first.')
    with transaction.atomic():
        DaypartSchedule.objects.filter(marketplace=s.marketplace, campaign_id=s.campaign_id,
                                       status__in=['draft', 'recommended']).exclude(pk=s.pk).update(status='superseded')
        n = capture_base(s, camp, bids.get(s.campaign_id, []))
        s.status, s.approved_by, s.activated_at = 'active', user_email, now
        s.restore_pending = s.pulse_paused_campaign = s.pause_suppressed = False
        s.fail_streak, s.conflicts = 0, findings
        s.save()
    result = run_marketplace(s.marketplace, client, now=now, only=s)
    return {'bases': n, 'first_run': result, 'dry_run': ctl.dry_run}


def pause(s: DaypartSchedule, user_email: str, client: CMWriter | None, now=None) -> dict:
    now = now or timezone.now()
    if s.status != 'active':
        raise ValueError('Only an active schedule can be paused.')
    s.status, s.restore_pending, s.paused_at = 'paused', True, now
    s.last_run_note = f'paused by {user_email}'
    s.save()
    return run_marketplace(s.marketplace, client, now=now, only=s)

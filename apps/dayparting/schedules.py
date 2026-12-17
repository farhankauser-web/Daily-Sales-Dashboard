"""Schedule read/edit helpers shared by views and the Phase 3 executor."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from . import insights as ins
from .conflicts import check
from .exposure import exposure
from .models import AdsBidEntity, AdsCampaign, DaypartSchedule

HARD_MIN, HARD_MAX = 0.1, 3.0


class ScheduleError(ValueError):
    pass


def current(mp, campaign_id):
    """The schedule that matters now: active > paused > draft > recommended."""
    for st in ('active', 'paused', 'draft', 'recommended'):
        s = (DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id, status=st)
             .order_by('-version').first())
        if s:
            return s
    return None


def local_slot(mp, now=None):
    t = (now or timezone.now()).astimezone(ins.mp_tz(mp))
    return t.weekday(), t.hour, t


def next_change(s: DaypartSchedule, now=None):
    """First upcoming hour (within 7 days) whose multiplier, pause or placement differs from now."""
    d, h, t = local_slot(s.marketplace, now)

    def state(dd, hh):
        return (s.bid_grid[dd][hh] if s.use_bids else 1.0,
                bool(s.pause_grid and s.use_pause and s.pause_grid[dd][hh]),
                tuple(s.placement_grid[p][dd][hh] for p in sorted(s.placement_grid)) if s.use_placement and s.placement_grid else ())
    now_state = state(d, h)
    for step in range(1, 24 * 7):
        hh = (h + step) % 24
        dd = (d + (h + step) // 24) % 7
        st = state(dd, hh)
        if st != now_state:
            return {'in_hours': step, 'weekday': dd, 'hour': hh, 'multiplier': st[0], 'paused': st[1]}
    return None


def exposure_table(s: DaypartSchedule, limit=15, now=None):
    c = AdsCampaign.objects.filter(marketplace=s.marketplace, campaign_id=s.campaign_id).first()
    if c is None:
        return {'rows': [], 'summary': None}
    d, h, _ = local_slot(s.marketplace, now)
    m_now = s.bid_grid[d][h] if s.use_bids else 1.0
    m_max = max(max(r) for r in s.bid_grid) if s.use_bids else 1.0
    plc_now = None
    if s.use_placement and s.placement_grid:
        plc_now = {p: s.placement_grid[p][d][h] for p in s.placement_grid}
    ents = (AdsBidEntity.objects.filter(marketplace=s.marketplace, campaign_id=s.campaign_id, state='enabled')
            .exclude(bid=None).order_by('-bid')[:limit])
    rows = []
    for e in ents:
        now_x = exposure(c, e.bid, m_now, plc_now)
        max_x = exposure(c, e.bid, m_max)
        rows.append({'entity_type': e.entity_type, 'entity_id': e.entity_id, 'label': e.label,
                     'match_type': e.match_type, 'base_bid': float(e.bid), 'current_amazon_bid': float(e.bid),
                     'multiplier_now': m_now, 'adjusted_bid_now': now_x['pulse_bid'],
                     'effective_ceiling_now': now_x['max_ceiling'], 'effective_ceiling_week_max': max_x['max_ceiling'],
                     'by_placement_now': now_x['by_placement'],
                     'last_change_source': e.last_change_source})
    sample = exposure(c, Decimal('1.00'), m_now, plc_now)
    return {'rows': rows, 'summary': {'strategy': sample['strategy'], 'audience_max_pct': sample['audience_max_pct'],
                                      'amazon_managed': sample['amazon_managed'], 'multiplier_now': m_now,
                                      'multiplier_week_max': m_max, 'per_dollar_now': sample['by_placement']}}


def _grid(v, rows=7, cols=24, kind=float):
    if not isinstance(v, list) or len(v) != rows or any(not isinstance(r, list) or len(r) != cols for r in v):
        raise ScheduleError(f'grid must be {rows}x{cols}')
    try:
        return [[kind(x) for x in r] for r in v]
    except (TypeError, ValueError):
        raise ScheduleError('grid has a non-numeric value')


def _dec(v, name, lo=None, hi=None, allow_none=True):
    if v in (None, ''):
        if allow_none:
            return None
        raise ScheduleError(f'{name} is required')
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise ScheduleError(f'{name} is not a number')
    if (lo is not None and d < lo) or (hi is not None and d > hi):
        raise ScheduleError(f'{name} must be between {lo} and {hi}')
    return d


def save_draft(mp, campaign_id, data: dict, user_email: str) -> DaypartSchedule:
    """Validate and store an edited schedule as a new draft version. Never touches Amazon."""
    c = AdsCampaign.objects.filter(marketplace=mp, campaign_id=campaign_id).first()
    if c is None:
        raise ScheduleError('campaign not synced')
    lo = _dec(data.get('min_multiplier', 0.5), 'min multiplier', Decimal(str(HARD_MIN)), Decimal('1'), False)
    hi = _dec(data.get('max_multiplier', 1.5), 'max multiplier', Decimal('1'), Decimal(str(HARD_MAX)), False)
    bid = _grid(data.get('bid_grid'))
    for r in bid:
        for x in r:
            if not (float(lo) <= x <= float(hi)):
                raise ScheduleError(f'multiplier {x} is outside {lo}–{hi}')
    pause = _grid(data['pause_grid'], kind=bool) if data.get('pause_grid') else []
    plc = {}
    for p, g in (data.get('placement_grid') or {}).items():
        if p not in ('top', 'rest', 'product'):
            raise ScheduleError(f'unknown placement {p}')
        plc[p] = _grid(g, kind=int)
        if any(not (0 <= x <= 900) for r in plc[p] for x in r):
            raise ScheduleError('placement adjustments must be 0–900%')
    topup = data.get('topup_plan') or []
    if topup:
        if len(topup) != 7:
            raise ScheduleError('top-up plan needs 7 days')
        for t in topup:
            if t is None:
                continue
            if not (0 <= int(t.get('from_hour', -1)) <= 23) or float(t.get('amount', -1)) < 0:
                raise ScheduleError('top-up needs from_hour 0–23 and amount ≥ 0')
    daily_cap = _dec(data.get('topup_daily_cap'), 'daily top-up cap', Decimal('0'))
    monthly_cap = _dec(data.get('topup_monthly_cap'), 'monthly top-up cap', Decimal('0'))
    if data.get('use_budget') and (daily_cap is None or monthly_cap is None):
        raise ScheduleError('budget top-up needs a daily and a monthly cap')
    if daily_cap is not None:
        for t in topup:
            if t and Decimal(str(t['amount'])) > daily_cap:
                raise ScheduleError('a top-up amount exceeds the daily cap')
    prev = current(mp, campaign_id)
    last = DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id).order_by('-version').first()
    DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id, status='draft').update(status='superseded')
    s = DaypartSchedule(
        marketplace=mp, ad_product=c.ad_product, campaign_id=campaign_id, status='draft',
        version=(last.version + 1) if last else 1, created_by=user_email,
        use_bids=bool(data.get('use_bids')), use_pause=bool(data.get('use_pause')),
        use_budget=bool(data.get('use_budget')), use_placement=bool(data.get('use_placement')),
        bid_grid=bid, pause_grid=pause, placement_grid=plc, topup_plan=topup,
        min_multiplier=lo, max_multiplier=hi, topup_daily_cap=daily_cap, topup_monthly_cap=monthly_cap,
        target_acos=_dec(data.get('target_acos'), 'target ACoS', Decimal('1'), Decimal('200')),
        evidence=prev.evidence if prev else {})
    s.conflicts = check(s)
    s.save()
    return s


def as_json(s: DaypartSchedule | None, now=None) -> dict | None:
    if s is None:
        return None
    return {'id': s.pk, 'status': s.status, 'version': s.version, 'created_by': s.created_by,
            'created_at': s.created_at, 'approved_by': s.approved_by, 'activated_at': s.activated_at,
            'use_bids': s.use_bids, 'use_budget': s.use_budget, 'use_pause': s.use_pause,
            'use_placement': s.use_placement, 'bid_grid': s.bid_grid, 'pause_grid': s.pause_grid,
            'placement_grid': s.placement_grid, 'topup_plan': s.topup_plan,
            'min_multiplier': float(s.min_multiplier), 'max_multiplier': float(s.max_multiplier),
            'topup_daily_cap': float(s.topup_daily_cap) if s.topup_daily_cap is not None else None,
            'topup_monthly_cap': float(s.topup_monthly_cap) if s.topup_monthly_cap is not None else None,
            'target_acos': float(s.target_acos) if s.target_acos is not None else None,
            'evidence': s.evidence, 'conflicts': check(s), 'next_change': next_change(s, now),
            'now_slot': dict(zip(('d', 'h'), local_slot(s.marketplace, now)[:2])),
            'last_run_at': s.last_run_at, 'last_run_status': s.last_run_status, 'last_run_note': s.last_run_note,
            'restore_pending': s.restore_pending, 'pulse_paused_campaign': s.pulse_paused_campaign}

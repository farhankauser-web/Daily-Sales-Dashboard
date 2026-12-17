"""Dayparting pages — Phase 1: read-only hourly insights."""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, Min, Max
import json

from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from apps.core.decorators import permission_required
from apps.dashboard.views import _allowed_marketplaces

from . import insights as ins
from .models import AdsBidEntity, AdsCampaign, AdsSettingChange

ADS_MARKETPLACES = ['usa', 'ca', 'uk', 'ae', 'sa']
DAYS = (14, 28, 56)


def _args(request):
    allowed = [m for m in ADS_MARKETPLACES if m in _allowed_marketplaces(request.user)]
    mp = request.GET.get('mp') or (allowed[0] if allowed else 'usa')
    if mp not in allowed:
        raise Http404
    try:
        days = int(request.GET.get('days', 28))
    except ValueError:
        days = 28
    days = days if days in DAYS else 28
    ads = [a for a in (request.GET.get('ad') or 'sp,sb,sd').split(',') if a in ('sp', 'sb', 'sd', 'ff')]
    return allowed, mp, days, ads or ['sp', 'sb', 'sd']


STRATEGY_LABELS = {
    'LEGACY_FOR_SALES': 'Dynamic bids – down only',
    'AUTO_FOR_SALES': 'Dynamic bids – up and down',
    'MANUAL': 'Fixed bids',
    'RULE_BASED': 'Rule-based bidding (Amazon)',
    'MAXIMIZE_IMMEDIATE_SALES': 'Maximise immediate sales',
    'MAXIMIZE_NEW_TO_BRAND_CUSTOMERS': 'Maximise new-to-brand customers',
    'cpc': 'Cost per click', 'vcpm': 'Cost per 1,000 viewable impressions',
}


def _range(request):
    """(start, end, days, custom, qs): a custom calendar range when valid, else the preset window."""
    _, _, days, _ = _args(request)
    r = ins.parse_range(request.GET.get('start'), request.GET.get('end'))
    if r:
        return r[0], r[1], days, True, f'start={r[0].isoformat()}&end={r[1].isoformat()}'
    start, end = ins.window(days)
    return start, end, days, False, f'days={days}'


def _range_ctx(request, mp):
    start, end, days, custom, qs = _range(request)
    first = ins.earliest_hourly(mp)
    return {'days': days, 'day_options': DAYS, 'custom': custom, 'range_qs': qs,
            'range_start': start.isoformat(), 'range_end': end.isoformat(),
            'min_date': first.isoformat() if first else '', 'max_date': date.today().isoformat()}


def _grid_json(g: dict) -> list:
    return [{'d': d, 'h': h, **v} for (d, h), v in sorted(g.items(), key=lambda x: (x[0][0] or 0, x[0][1]))]


@login_required
@permission_required('can_view_ppc')
def overview(request):
    allowed, mp, days, ads = _args(request)
    return render(request, 'dayparting/overview.html',
                  {'allowed_marketplaces': allowed, 'marketplace': mp, **_range_ctx(request, mp)})


@login_required
@permission_required('can_view_ppc')
def api_overview(request):
    _, mp, days, ads = _args(request)
    start, end, _, custom, _ = _range(request)
    rows = list(ins.hourly_rows(mp, start, end, ad_products=ads))
    by_hour = ins.grid(rows, by_weekday=False)
    tot_sales = ins.total_sales_by_hour(mp, start, end)
    hours = []
    for h in range(24):
        v = by_hour.get((None, h), {})
        hours.append({'h': h, 'cost': v.get('cost', 0), 'sales': v.get('sales', 0),
                      'roas': v.get('roas'), 'acos': v.get('acos'), 'cvr': v.get('cvr'),
                      'confidence': v.get('confidence', 'low'),
                      'total_sales': tot_sales.get(h, {}).get('revenue')})
    plc_rows = list(ins.hourly_rows(mp, max(start, ins.v2_complete_from()), end,
                                    ad_products=[a for a in ads if a in ('sp', 'sb')], by_placement=True))
    plc = ins.grid(plc_rows, by_weekday=False, key='placement')
    placements = defaultdict(list)
    for (p, _, h), v in sorted(plc.items(), key=lambda x: (x[0][0], x[0][2])):
        if p and p != 'other':          # unattributed placement: tiny spend, misleading ROAS
            placements[p].append({'h': h, 'cost': v['cost'], 'roas': v['roas'], 'confidence': v['confidence']})
    return JsonResponse({
        'marketplace': mp, 'start': start.isoformat(), 'end': end.isoformat(), 'custom': custom,
        'placement_from': max(start, ins.v2_complete_from()).isoformat(),
        'placement_available': end >= ins.v2_complete_from(),
        'budget_window': [d.isoformat() for d in ins.recent_budget_window()],
        'totals': ins.totals(rows), 'grid': _grid_json(ins.grid(rows)), 'hours': hours,
        'placements': placements, 'campaigns': ins.campaign_table(mp, start, end, ads),
    })


@login_required
@permission_required('can_view_ppc')
def campaign(request, mp, campaign_id):
    allowed, _, days, _ = _args(request)
    if mp not in allowed:
        raise Http404
    c = AdsCampaign.objects.filter(marketplace=mp, campaign_id=campaign_id).first()
    return render(request, 'dayparting/campaign.html', {
        'allowed_marketplaces': allowed, 'marketplace': mp, 'campaign_id': campaign_id,
        'campaign': c, **_range_ctx(request, mp)})


@login_required
@permission_required('can_view_ppc')
def api_campaign(request, mp, campaign_id):
    allowed, _, days, _ = _args(request)
    if mp not in allowed:
        raise Http404
    start, end, _, custom, _ = _range(request)
    rows = list(ins.hourly_rows(mp, start, end, campaign_ids=[campaign_id]))
    plc_rows = list(ins.hourly_rows(mp, max(start, ins.v2_complete_from()), end,
                                    campaign_ids=[campaign_id], by_placement=True))
    c = AdsCampaign.objects.filter(marketplace=mp, campaign_id=campaign_id).first()
    bids = (AdsBidEntity.objects.filter(marketplace=mp, campaign_id=campaign_id)
            .exclude(state='archived').values('entity_type', 'state')
            .annotate(n=Count('id'), avg=Avg('bid'), lo=Min('bid'), hi=Max('bid')))
    changes = list(AdsSettingChange.objects.filter(marketplace=mp, campaign_id=campaign_id)
                   .order_by('-observed_at')[:30]
                   .values('observed_at', 'entity_type', 'entity_id', 'field', 'old_value', 'new_value', 'source'))
    bw = ins.recent_budget_window()
    bo = ins.budget_out(mp, *bw, [campaign_id]).get(campaign_id, {})
    plc = ins.grid(plc_rows, by_weekday=False, key='placement')
    return JsonResponse({
        'start': start.isoformat(), 'end': end.isoformat(), 'custom': custom,
        'placement_available': end >= ins.v2_complete_from(),
        'totals': ins.totals(rows), 'grid': _grid_json(ins.grid(rows)),
        'hours': _grid_json(ins.grid(rows, by_weekday=False)),
        'placements': [{'p': p, 'h': h, **v} for (p, _, h), v in sorted(plc.items(), key=lambda x: (x[0][0], x[0][2]))
                       if p and p != 'other'],
        'settings': None if not c else {
            'name': c.name, 'ad_product': c.ad_product, 'state': c.state,
            'budget': float(c.budget) if c.budget is not None else None, 'budget_type': c.budget_type,
            'strategy': c.bidding_strategy, 'strategy_label': STRATEGY_LABELS.get(c.bidding_strategy or '', c.bidding_strategy),
            'placement_top': c.placement_top, 'placement_rest': c.placement_rest,
            'placement_product': c.placement_product, 'audience_adjustments': c.audience_adjustments,
            'start_date': c.start_date, 'end_date': c.end_date, 'synced_at': c.synced_at,
            'last_change_at': c.last_change_at, 'last_change_source': c.last_change_source},
        'bids': [{**b, 'avg': float(b['avg']) if b['avg'] is not None else None,
                  'lo': float(b['lo']) if b['lo'] is not None else None,
                  'hi': float(b['hi']) if b['hi'] is not None else None} for b in bids],
        'changes': changes,
        'budget_out': {**{k: v for k, v in bo.items() if k != 'out_hours'}, 'window': [d.isoformat() for d in bw]},
    })


# ── Phase 2: schedules (read-only towards Amazon) ───────────────────────────
from . import schedules as sch                                   # noqa: E402
from .recommend import recommend, save_recommendation            # noqa: E402


def _mp_ok(request, mp):
    allowed, _, _, _ = _args(request)
    if mp not in allowed:
        raise Http404


@login_required
@permission_required('can_view_ppc')
def api_schedule(request, mp, campaign_id):
    _mp_ok(request, mp)
    s = sch.current(mp, campaign_id)
    from .models import DaypartControl
    c = DaypartControl.get()
    return JsonResponse({'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s) if s else None,
                         'execution_enabled': c.execution_enabled, 'dry_run': c.dry_run,
                         'can_manage': request.user.is_superuser or request.user.has_perm_flag('can_manage_ads')})


@login_required
@permission_required('can_view_ppc')
@require_POST
def api_schedule_recommend(request, mp, campaign_id):
    _mp_ok(request, mp)
    days = int(request.GET.get('days', 56))
    s = save_recommendation(mp, campaign_id, recommend(mp, campaign_id, days=days if days in (28, 56, 84) else 56))
    if s is None:
        return JsonResponse({'error': 'Not enough data for a recommendation.'}, status=422)
    return JsonResponse({'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s)})


@login_required
@permission_required('can_view_ppc')
@require_POST
def api_schedule_save(request, mp, campaign_id):
    _mp_ok(request, mp)
    try:
        data = json.loads(request.body or b'{}')
        s = sch.save_draft(mp, campaign_id, data, request.user.email)
    except (sch.ScheduleError, ValueError, KeyError, TypeError) as e:
        return JsonResponse({'error': str(e)}, status=400)
    return JsonResponse({'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s)})


# ── Phase 3: execution controls ─────────────────────────────────────────────
from apps.amazon_api.models import AmazonAPIConfig                  # noqa: E402
from . import executor                                             # noqa: E402
from .ads_cm import CMError, CMWriter                              # noqa: E402
from .models import DaypartChange, DaypartControl, DaypartRun, DaypartSchedule, DaypartTopup  # noqa: E402

MANAGE = 'can_manage_ads'


def _writer(mp):
    cfg = AmazonAPIConfig.objects.filter(marketplace=mp, is_active=True).first()
    return CMWriter(cfg) if cfg and cfg.has_ads_credentials() else None


def _can_manage(user):
    return user.is_superuser or user.has_perm_flag(MANAGE)


def _control_json():
    c = DaypartControl.get()
    return {'execution_enabled': c.execution_enabled, 'dry_run': c.dry_run,
            'daily_spend_ceiling': c.daily_spend_ceiling, 'updated_by': c.updated_by, 'updated_at': c.updated_at}


@login_required
@permission_required(MANAGE)
@require_POST
def api_schedule_activate(request, mp, campaign_id):
    _mp_ok(request, mp)
    try:
        sid = json.loads(request.body or b'{}').get('schedule_id')
        s = DaypartSchedule.objects.get(pk=sid, marketplace=mp, campaign_id=campaign_id)
        r = executor.activate(s, request.user.email, _writer(mp))
    except DaypartSchedule.DoesNotExist:
        return JsonResponse({'error': 'schedule not found'}, status=404)
    except (ValueError, CMError) as e:
        return JsonResponse({'error': str(e)}, status=400)
    s.refresh_from_db()
    return JsonResponse({'result': r, 'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s)})


@login_required
@permission_required(MANAGE)
@require_POST
def api_schedule_pause(request, mp, campaign_id):
    _mp_ok(request, mp)
    s = DaypartSchedule.objects.filter(marketplace=mp, campaign_id=campaign_id, status='active').first()
    if s is None:
        return JsonResponse({'error': 'no active schedule'}, status=404)
    try:
        r = executor.pause(s, request.user.email, _writer(mp))
    except (ValueError, CMError) as e:
        return JsonResponse({'error': str(e)}, status=400)
    s.refresh_from_db()
    return JsonResponse({'result': r, 'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s)})


@login_required
@permission_required('can_view_ppc')
def api_control(request):
    if request.method == 'POST':
        if not _can_manage(request.user):
            return JsonResponse({'error': 'needs can_manage_ads'}, status=403)
        data = json.loads(request.body or b'{}')
        c = DaypartControl.get()
        if 'execution_enabled' in data:
            c.execution_enabled = bool(data['execution_enabled'])
        if 'dry_run' in data:
            c.dry_run = bool(data['dry_run'])
        if 'daily_spend_ceiling' in data:
            try:
                c.daily_spend_ceiling = {k: float(v) for k, v in (data['daily_spend_ceiling'] or {}).items()
                                         if k in ADS_MARKETPLACES and v not in (None, '')}
            except (TypeError, ValueError):
                return JsonResponse({'error': 'ceilings must be numbers'}, status=400)
        c.updated_by = request.user.email
        c.save()
    active = list(DaypartSchedule.objects.filter(status__in=['active', 'paused']).exclude(status='paused', restore_pending=False)
                  .values('marketplace', 'campaign_id', 'status', 'last_run_at', 'last_run_status', 'last_run_note',
                          'restore_pending', 'pulse_paused_campaign', 'version', 'approved_by', 'activated_at'))
    names = dict(AdsCampaign.objects.filter(campaign_id__in=[a['campaign_id'] for a in active]).values_list('campaign_id', 'name'))
    for a in active:
        a['name'] = names.get(a['campaign_id'], '')
    runs = list(DaypartRun.objects.order_by('-started_at')[:12].values(
        'marketplace', 'local_date', 'local_hour', 'attempt', 'status', 'counts', 'note', 'started_at'))
    return JsonResponse({'control': _control_json(), 'can_manage': _can_manage(request.user),
                         'schedules': active, 'runs': runs})


@login_required
@permission_required('can_view_ppc')
def api_changes(request, mp, campaign_id):
    _mp_ok(request, mp)
    rows = list(DaypartChange.objects.filter(marketplace=mp, campaign_id=campaign_id).order_by('-created_at')[:100]
                .values('created_at', 'lever', 'entity_type', 'entity_id', 'field', 'before_value', 'target_value',
                        'confirmed_value', 'status', 'reason'))
    tops = list(DaypartTopup.objects.filter(marketplace=mp, campaign_id=campaign_id).order_by('-ads_date')[:31]
                .values('ads_date', 'base_budget', 'allocated', 'applied_at', 'day_spend', 'extra_spent'))
    return JsonResponse({'changes': rows, 'topups': tops})

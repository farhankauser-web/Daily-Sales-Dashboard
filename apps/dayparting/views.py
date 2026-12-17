"""Dayparting pages — Phase 1: read-only hourly insights."""
from __future__ import annotations

from collections import defaultdict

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


def _grid_json(g: dict) -> list:
    return [{'d': d, 'h': h, **v} for (d, h), v in sorted(g.items(), key=lambda x: (x[0][0] or 0, x[0][1]))]


@login_required
@permission_required('can_view_ppc')
def overview(request):
    allowed, mp, days, ads = _args(request)
    return render(request, 'dayparting/overview.html',
                  {'allowed_marketplaces': allowed, 'marketplace': mp, 'days': days, 'day_options': DAYS})


@login_required
@permission_required('can_view_ppc')
def api_overview(request):
    _, mp, days, ads = _args(request)
    start, end = ins.window(days)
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
        if p:
            placements[p].append({'h': h, 'cost': v['cost'], 'roas': v['roas'], 'confidence': v['confidence']})
    return JsonResponse({
        'marketplace': mp, 'start': start.isoformat(), 'end': end.isoformat(),
        'placement_from': max(start, ins.v2_complete_from()).isoformat(),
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
        'campaign': c, 'days': days, 'day_options': DAYS})


@login_required
@permission_required('can_view_ppc')
def api_campaign(request, mp, campaign_id):
    allowed, _, days, _ = _args(request)
    if mp not in allowed:
        raise Http404
    start, end = ins.window(days)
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
    bo = ins.budget_out(mp, start, end, [campaign_id]).get(campaign_id, {})
    plc = ins.grid(plc_rows, by_weekday=False, key='placement')
    return JsonResponse({
        'start': start.isoformat(), 'end': end.isoformat(),
        'totals': ins.totals(rows), 'grid': _grid_json(ins.grid(rows)),
        'hours': _grid_json(ins.grid(rows, by_weekday=False)),
        'placements': [{'p': p, 'h': h, **v} for (p, _, h), v in sorted(plc.items(), key=lambda x: (x[0][0], x[0][2])) if p],
        'settings': None if not c else {
            'name': c.name, 'ad_product': c.ad_product, 'state': c.state,
            'budget': float(c.budget) if c.budget is not None else None, 'budget_type': c.budget_type,
            'strategy': c.bidding_strategy, 'placement_top': c.placement_top, 'placement_rest': c.placement_rest,
            'placement_product': c.placement_product, 'audience_adjustments': c.audience_adjustments,
            'start_date': c.start_date, 'end_date': c.end_date, 'synced_at': c.synced_at,
            'last_change_at': c.last_change_at, 'last_change_source': c.last_change_source},
        'bids': [{**b, 'avg': float(b['avg']) if b['avg'] is not None else None,
                  'lo': float(b['lo']) if b['lo'] is not None else None,
                  'hi': float(b['hi']) if b['hi'] is not None else None} for b in bids],
        'changes': changes,
        'budget_out': {k: v for k, v in bo.items() if k != 'out_hours'},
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
    return JsonResponse({'schedule': sch.as_json(s), 'exposure': sch.exposure_table(s) if s else None,
                         'execution_enabled': False})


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

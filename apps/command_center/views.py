"""Command Center — page + JSON endpoints."""
import json
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from . import metrics as M
from .models import UserDashboardLayout
from .scope import PRESET_LABELS, PRESETS, parse
from .widgets import DEFAULT_LAYOUT, LAYOUT_VERSION, WIDGET_CATALOG, get_widget_data, scorecard_rows


def _layout_for(user):
    obj, _ = UserDashboardLayout.objects.get_or_create(
        user=user, defaults={'layout': list(DEFAULT_LAYOUT), 'version': LAYOUT_VERSION})
    if not obj.layout or obj.version < LAYOUT_VERSION:     # empty or pre-rework board → new default, once
        obj.layout, obj.version = list(DEFAULT_LAYOUT), LAYOUT_VERSION
        obj.save(update_fields=['layout', 'version', 'updated_at'])
    return obj


@login_required
def command_center(request):
    layout = _layout_for(request.user).layout
    cats = {}
    for key, spec in WIDGET_CATALOG.items():
        cats.setdefault(spec['category'], []).append({'key': key, **spec})
    sc = parse(request.GET, request.user)
    return render(request, 'command_center/command_center.html', {
        'layout_json': json.dumps(layout),
        'catalog_json': json.dumps(WIDGET_CATALOG),
        'catalog_by_cat': cats,
        'regions': sc.regions,
        'presets': [(p, PRESET_LABELS[p]) for p in PRESETS if p != 'custom'],
        'today': sc.today.isoformat(),
    })


_KPIS = [('revenue', 'Revenue', 'money', 'up'), ('units', 'Units', 'int', 'up'), ('orders', 'Orders', 'int', 'up'),
         ('ppc', 'Ad spend', 'money', 'down'), ('tacos', 'TACoS', 'pct', 'down'), ('acos', 'ACoS', 'pct', 'down'),
         ('cm', 'Contribution margin', 'money', 'up'), ('gm', 'Profit after ads', 'money', 'up'),
         ('gm_pct', 'Profit margin', 'pct', 'up'), ('aov', 'Avg order value', 'money', 'up')]


@login_required
def api_summary(request):
    """The fixed executive strip: KPIs vs comparison, marketplace scorecard, trend."""
    sc = parse(request.GET, request.user)
    s = M.summary(sc)
    cur = s['current']
    cmp_ = s['ly'] if sc.compare == 'ly' else s['previous']
    kpis = []
    for f, label, fmt, good in _KPIS:
        kind = 'pt' if fmt == 'pct' else 'pct'
        kpis.append({'key': f, 'label': label, 'fmt': fmt, 'good': good, 'value': cur[f], 'cmp': cmp_[f],
                     'delta': M.delta(cur[f], cmp_[f], kind) if cmp_['days'] else None, 'kind': kind})
    a = sc.start if sc.days >= 14 else sc.end - timedelta(days=29)
    rows, _ = M.daily(sc.mps, a, sc.end, sc.usd)
    notes = list(s['warnings'])
    if sc.includes_today:
        notes.append('Includes today: a part day, so it reads low against full comparison days.')
    if not cmp_['days']:
        notes.append('No data for the comparison period (daily figures start 13 Sep 2026).'
                     if sc.compare == 'ly' else 'No data for the previous period.')
    return JsonResponse({'scope': sc.as_json(), 'kpis': kpis, 'days_with_data': cur['days'],
                         'scorecard': scorecard_rows(sc, s), 'trend': M.series(rows, a, sc.end),
                         'highlight': [sc.start.isoformat(), sc.end.isoformat()], 'notes': notes})


@login_required
def api_widget(request):
    """One widget's data for the page's scope. ?key=...&config={json}&region=&preset=&start=&end=&compare="""
    key = request.GET.get('key', '')
    cfg = {}
    raw = request.GET.get('config')
    if raw:
        try:
            cfg = json.loads(raw)
        except (ValueError, TypeError):
            cfg = {}
    if key not in WIDGET_CATALOG:
        return HttpResponseBadRequest('unknown widget')
    return JsonResponse(get_widget_data(key, request.user, cfg, parse(request.GET, request.user)))


@login_required
@require_POST
def api_save_layout(request):
    """Persist the whole layout (Gridstack serialize)."""
    try:
        payload = json.loads(request.body or '{}')
        layout = payload.get('layout', [])
        assert isinstance(layout, list)
    except (ValueError, AssertionError):
        return HttpResponseBadRequest('invalid layout')
    clean = []
    for w in layout:
        if not isinstance(w, dict) or w.get('key') not in WIDGET_CATALOG:
            continue
        clean.append({
            'key': w['key'],
            'x': int(w.get('x', 0)), 'y': int(w.get('y', 0)),
            'w': int(w.get('w', 3)), 'h': int(w.get('h', 2)),
            'config': w.get('config') if isinstance(w.get('config'), dict) else {},
        })
    obj = _layout_for(request.user)
    obj.layout = clean
    obj.save(update_fields=['layout', 'updated_at'])
    return JsonResponse({'status': 'ok', 'count': len(clean)})


@login_required
@require_POST
def api_reset_layout(request):
    obj = _layout_for(request.user)
    obj.layout, obj.version = list(DEFAULT_LAYOUT), LAYOUT_VERSION
    obj.save(update_fields=['layout', 'version', 'updated_at'])
    return JsonResponse({'status': 'ok', 'layout': obj.layout})

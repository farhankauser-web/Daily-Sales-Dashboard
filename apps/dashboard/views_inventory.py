"""
apps/dashboard/views_inventory.py — Inventory + PPC Analytics + Alerts views
Imported into urls.py alongside views.py
"""
import json
import logging
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse
from django.conf import settings
from django.db.models import Sum, Avg, F, Q, OuterRef, Subquery
from django.utils import timezone

from apps.core.decorators import permission_required
from apps.users.models import AuditLog
from .models import (
    Product, InventorySnapshot, PPCCampaignSnapshot,
    Alert, MonthlyTarget, DailyMetric
)

logger = logging.getLogger(__name__)


# ── INVENTORY DASHBOARD ───────────────────────────────────────────────────────
@login_required
@permission_required('can_view_inventory')
def inventory(request):
    mp = request.GET.get('mp', 'usa')
    if not request.user.can_access_marketplace(mp):
        mp = (request.user.allowed_marketplaces or ['usa'])[0]

    today    = date.today()
    allowed  = request.user.allowed_marketplaces or list(settings.AMAZON_MARKETPLACES.keys())

    base_snapshots = (
        InventorySnapshot.objects
        .filter(product__marketplace=mp)
        .select_related('product')
    )
    latest_snapshots = base_snapshots.filter(date=today).order_by('product__asin')

    # If no today data, use most recent available
    if not latest_snapshots.exists():
        # Cross-database latest row per product (SQLite-safe; no DISTINCT ON).
        latest_date_subquery = (
            InventorySnapshot.objects
            .filter(product=OuterRef('product'))
            .order_by('-date')
            .values('date')[:1]
        )
        latest_snapshots = (
            base_snapshots
            .annotate(_latest_date=Subquery(latest_date_subquery))
            .filter(date=F('_latest_date'))
            .order_by('product__asin')
        )

    # Aggregate alert counts
    alert_counts = {
        'stockout':  sum(1 for s in latest_snapshots if s.stock_alert == 'stockout'),
        'critical':  sum(1 for s in latest_snapshots if s.stock_alert == 'critical'),
        'low':       sum(1 for s in latest_snapshots if s.stock_alert == 'low'),
        'ok':        sum(1 for s in latest_snapshots if s.stock_alert == 'ok'),
    }

    # Reorder candidates: days_cover < 30 (within lead time + safety)
    reorder_needed = [s for s in latest_snapshots if float(s.days_cover) < 30]

    # Total inbound
    inbound_total = sum(s.afn_inbound_working + s.afn_inbound_shipped + s.afn_inbound_receiving
                        for s in latest_snapshots)

    ctx = {
        'snapshots':        latest_snapshots,
        'alert_counts':     alert_counts,
        'reorder_needed':   reorder_needed,
        'inbound_total':    inbound_total,
        'marketplace':      mp,
        'allowed_marketplaces': allowed,
        'today':            today,
    }
    return render(request, 'dashboard/inventory.html', ctx)


@login_required
@permission_required('can_view_inventory')
def inventory_history(request, pk):
    """30-day inventory trend for a single product."""
    product = get_object_or_404(Product, pk=pk)
    if not request.user.can_access_marketplace(product.marketplace):
        return JsonResponse({'error': 'Access denied'}, status=403)

    snapshots = InventorySnapshot.objects.filter(
        product=product,
        date__gte=date.today() - timedelta(days=30)
    ).order_by('date')

    data = {
        'dates':       [str(s.date) for s in snapshots],
        'fulfillable': [s.afn_fulfillable for s in snapshots],
        'inbound':     [s.afn_inbound_shipped + s.afn_inbound_working for s in snapshots],
        'days_cover':  [float(s.days_cover) for s in snapshots],
    }
    return JsonResponse({'product': str(product), 'data': data})


# ── INVENTORY MANUAL UPDATE ───────────────────────────────────────────────────
@login_required
@permission_required('can_view_inventory')
def inventory_update(request):
    """Manual warehouse stock update via AJAX POST."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    data         = json.loads(request.body)
    product_pk   = data.get('product_pk')
    warehouse_qty= data.get('warehouse_stock', 0)

    product = get_object_or_404(Product, pk=product_pk)
    if not request.user.can_access_marketplace(product.marketplace):
        return JsonResponse({'error': 'Access denied'}, status=403)

    snap, _ = InventorySnapshot.objects.get_or_create(
        product=product, date=date.today(),
        defaults={'afn_fulfillable': 0}
    )
    snap.warehouse_stock = int(warehouse_qty)
    snap.save(update_fields=['warehouse_stock'])

    return JsonResponse({'ok': True, 'warehouse_stock': snap.warehouse_stock})


# ── PPC ANALYTICS (retired) ───────────────────────────────────────────────────
# Retired 18 Dec 2026: its campaign table is the Campaigns page (with profit),
# its trend and ACoS/TACoS live in the Command Center, and the SP/SB/SD split is
# in the Command Center's Ads & dayparting widget. Old links land on Campaigns.
@login_required
def ppc_analytics(request):
    from django.shortcuts import redirect
    from django.urls import reverse
    mp = request.GET.get('mp')
    url = reverse('dashboard:campaigns_list')
    return redirect(f'{url}?mp={mp}' if mp else url)


# ── ALERTS ────────────────────────────────────────────────────────────────────
@login_required
def alerts(request):
    """All unresolved alerts for this user's allowed marketplaces."""
    allowed = request.user.allowed_marketplaces or list(settings.AMAZON_MARKETPLACES.keys())

    qs = Alert.objects.filter(
        Q(marketplace__in=allowed) | Q(marketplace=''),
        is_resolved=False
    ).order_by('-created_at')

    ctx = {
        'alerts':    qs,
        'critical':  qs.filter(severity='critical').count(),
        'warnings':  qs.filter(severity='warning').count(),
    }
    return render(request, 'dashboard/alerts.html', ctx)


@login_required
def alert_resolve(request, pk):
    alert = get_object_or_404(Alert, pk=pk)
    if request.method == 'POST':
        alert.is_resolved  = True
        alert.resolved_by  = request.user
        alert.resolved_at  = timezone.now()
        alert.save(update_fields=['is_resolved', 'resolved_by', 'resolved_at'])
        return JsonResponse({'ok': True})
    return JsonResponse({'error': 'POST required'}, status=405)


@login_required
def alerts_api(request):
    """Returns unread alert count for sidebar badge."""
    allowed = request.user.allowed_marketplaces or list(settings.AMAZON_MARKETPLACES.keys())
    count = Alert.objects.filter(
        Q(marketplace__in=allowed) | Q(marketplace=''),
        is_resolved=False, is_read=False
    ).count()
    return JsonResponse({'count': count})


# ── ALERT GENERATION COMMAND HELPER ───────────────────────────────────────────
def generate_alerts_for_marketplace(mp: str):
    """
    Called after each sync. Checks thresholds and creates alerts.
    Should be called from sync_amazon_data command.
    """
    today = date.today()

    # 1. Inventory alerts
    snapshots = InventorySnapshot.objects.filter(
        product__marketplace=mp, date=today
    ).select_related('product')

    for snap in snapshots:
        dc = float(snap.days_cover)
        if dc < 30 and snap.afn_fulfillable > 0:
            Alert.create_inventory_alert(snap.product, dc, snap.afn_fulfillable)
        elif snap.afn_fulfillable <= 0:
            Alert.create_inventory_alert(snap.product, 0, 0)

    # 2. TACoS alerts
    target = MonthlyTarget.objects.filter(marketplace=mp, month=today.replace(day=1)).first()
    if target:
        recent = DailyMetric.objects.filter(marketplace=mp, date=today).first()
        if recent and float(recent.tacos) * 100 > float(target.tacos_target) * 1.2:
            Alert.create_tacos_alert(mp, float(recent.tacos) * 100, float(target.tacos_target))

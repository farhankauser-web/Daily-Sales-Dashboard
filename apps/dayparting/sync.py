"""
Mirror Amazon's campaign settings and bids into Pulse, recording every change.

`sync_settings` is idempotent and read-only towards Amazon. A field that
differs from what Pulse last saw becomes an AdsSettingChange row, labelled
'pulse' when Pulse's own change log explains it (Phase 3) and 'manual'
otherwise. An entity Amazon no longer lists as enabled/paused is marked
archived.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import AdsBidEntity, AdsBudgetUsage, AdsCampaign, AdsSettingChange

CAMPAIGN_FIELDS = ('name', 'state', 'budget', 'budget_type', 'bidding_strategy', 'placement_top',
                   'placement_rest', 'placement_product', 'portfolio_id', 'start_date', 'end_date')
TRACKED_CAMPAIGN = ('state', 'budget', 'bidding_strategy', 'placement_top', 'placement_rest',
                    'placement_product', 'end_date')
BID_FIELDS = ('campaign_id', 'ad_group_id', 'label', 'match_type', 'state', 'bid')
TRACKED_BID = ('state', 'bid')


def _s(v) -> str:
    return '' if v is None else str(v)


def change_source(mp, entity_type, entity_id, field, new_value, now) -> str:
    """'pulse' if Pulse's execution log set exactly this value recently, else 'manual'."""
    try:
        from .models import DaypartChange          # Phase 3
    except ImportError:
        return 'manual'
    hit = DaypartChange.objects.filter(
        marketplace=mp, entity_type=entity_type, entity_id=entity_id, field=field,
        target_value=_s(new_value), status='applied',
        created_at__gte=now - timedelta(hours=3)).exists()
    return 'pulse' if hit else 'manual'


def _diff_and_save(model, mp, rows, key_fields, all_fields, tracked, entity_type_of, now, scope):
    existing = {tuple(getattr(o, k) for k in key_fields): o for o in model.objects.filter(**scope)}
    seen, creates, updates, changes = set(), [], [], []
    for r in rows:
        key = tuple(r[k] if k != 'marketplace' else mp for k in key_fields)
        seen.add(key)
        o = existing.get(key)
        if o is None:
            o = model(marketplace=mp, synced_at=now, last_change_source='first_seen',
                      **{k: r[k] for k in key_fields if k != 'marketplace'},
                      **{f: r.get(f) for f in all_fields if f in r})
            if hasattr(o, 'audience_adjustments'):
                o.audience_adjustments = r.get('audience_adjustments') or []
                o.raw = r.get('raw') or {}
            creates.append(o)
            continue
        dirty = False
        for f in tracked:
            if f in r and _s(getattr(o, f)) != _s(r[f]):
                et = entity_type_of(o)
                src = change_source(mp, et, _eid(o), f, r[f], now)
                changes.append(AdsSettingChange(
                    marketplace=mp, ad_product=o.ad_product, entity_type=et, entity_id=_eid(o),
                    campaign_id=o.campaign_id, field=f, old_value=_s(getattr(o, f))[:128],
                    new_value=_s(r[f])[:128], source=src, observed_at=now))
                o.last_change_at, o.last_change_source = now, src
                dirty = True
        for f in all_fields:
            if f in r and getattr(o, f) != r[f]:
                setattr(o, f, r[f]); dirty = True
        if hasattr(o, 'audience_adjustments'):
            o.audience_adjustments = r.get('audience_adjustments') or []
            o.raw = r.get('raw') or {}
        o.synced_at = now
        updates.append(o)
    # Gone from Amazon's enabled/paused lists → archived (or deleted there)
    for key, o in existing.items():
        if key not in seen and o.state != 'archived':
            changes.append(AdsSettingChange(
                marketplace=mp, ad_product=o.ad_product, entity_type=entity_type_of(o),
                entity_id=_eid(o), campaign_id=o.campaign_id, field='state',
                old_value=o.state, new_value='archived', source='manual', observed_at=now))
            o.state, o.last_change_at, o.last_change_source, o.synced_at = 'archived', now, 'manual', now
            updates.append(o)
    upd_fields = [f for f in all_fields] + ['synced_at', 'last_change_at', 'last_change_source']
    if hasattr(model, 'raw'):
        upd_fields += ['audience_adjustments', 'raw']
    with transaction.atomic():
        model.objects.bulk_create(creates, batch_size=1000)
        model.objects.bulk_update(updates, upd_fields, batch_size=1000)
        AdsSettingChange.objects.bulk_create(changes, batch_size=1000)
    return {'created': len(creates), 'updated': len(updates), 'changes': len(changes)}


def _eid(o) -> str:
    return o.campaign_id if isinstance(o, AdsCampaign) else o.entity_id


def sync_settings(mp: str, client, now=None, bids: bool = True) -> dict:
    now = now or timezone.now()
    out = {}
    camps, failed = client.campaigns()
    ok_products = [ap for ap in ('sp', 'sb', 'sd') if not any(f.startswith(ap + ':') for f in failed)]
    out['campaigns'] = _diff_and_save(
        AdsCampaign, mp, camps, ('marketplace', 'campaign_id'),
        ('ad_product',) + CAMPAIGN_FIELDS, TRACKED_CAMPAIGN, lambda o: 'campaign', now,
        # a type whose list call failed is left untouched, never marked archived
        {'marketplace': mp, 'ad_product__in': ok_products})
    if failed:
        out['campaign_errors'] = failed
    if bids:
        ents, errors = client.bid_entities()
        out['bids'] = _diff_and_save(
            AdsBidEntity, mp, ents, ('marketplace', 'ad_product', 'entity_type', 'entity_id'),
            BID_FIELDS, TRACKED_BID, lambda o: o.entity_type, now,
            {'marketplace': mp, **_families(ents, errors)})
        out['bid_errors'] = errors
    return out


def _families(ents, errors) -> dict:
    """Never mark a whole family archived just because its list call failed."""
    failed = {e.split(':')[0] for e in errors}
    fam = {'sp adgroups': ('sp', 'adgroup'), 'sp keywords': ('sp', 'keyword'), 'sp targets': ('sp', 'target'),
           'sb keywords': ('sb', 'keyword'), 'sd adgroups': ('sd', 'adgroup'), 'sd targets': ('sd', 'target')}
    from django.db.models import Q
    ok = [v for k, v in fam.items() if k not in failed]
    if len(ok) == len(fam):
        return {}
    q = Q(pk__in=[])
    for p, t in ok:
        q |= Q(ad_product=p, entity_type=t)
    return {'pk__in': AdsBidEntity.objects.filter(q).values('pk')}


def poll_budget_usage(mp: str, client, now=None) -> int:
    now = now or timezone.now()
    rows = []
    for ap in ('sp', 'sb', 'sd'):
        ids = list(AdsCampaign.objects.filter(marketplace=mp, ad_product=ap, state='enabled')
                   .values_list('campaign_id', flat=True))
        if not ids:
            continue
        for u in client.budget_usage(ap, ids):
            rows.append(AdsBudgetUsage(marketplace=mp, ad_product=ap, campaign_id=u['campaign_id'],
                                       observed_at=now, budget=u['budget'], usage_pct=u['usage_pct'],
                                       usage_updated_at=u['usage_updated_at']))
    AdsBudgetUsage.objects.bulk_create(rows, batch_size=1000)
    return len(rows)


def sync_budget_rules(mp: str, client, campaign_ids=None, now=None) -> dict:
    """Mirror Amazon budget rules for enabled campaigns (or the given ones)."""
    from .ads_cm import CMError
    from .models import AdsBudgetRule
    now = now or timezone.now()
    qs = AdsCampaign.objects.filter(marketplace=mp)
    qs = qs.filter(campaign_id__in=campaign_ids) if campaign_ids else qs.filter(state='enabled')
    n_rules, errors = 0, 0
    for c in qs.only('ad_product', 'campaign_id'):
        try:
            rules = client.budget_rules(c.ad_product, c.campaign_id)
        except CMError:
            errors += 1
            continue
        with transaction.atomic():
            AdsBudgetRule.objects.filter(marketplace=mp, campaign_id=c.campaign_id).delete()
            AdsBudgetRule.objects.bulk_create([AdsBudgetRule(marketplace=mp, ad_product=c.ad_product,
                                                             campaign_id=c.campaign_id, synced_at=now, **r)
                                               for r in rules])
        n_rules += len(rules)
    return {'campaigns': qs.count(), 'rules': n_rules, 'errors': errors}

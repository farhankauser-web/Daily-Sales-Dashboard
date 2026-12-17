"""
Bid Exposure Calculator — the highest CPC Amazon could actually pay for a bid
Pulse sets, after every adjustment Amazon layers on top of it.

For one keyword/target bid in one hour:

    pulse bid  = base bid x Pulse multiplier            (never compounding)
    ceiling(p) = pulse bid x (1 + placement adj p) x (1 + max audience adj)
                 x Amazon dynamic-bidding headroom(p)

Dynamic bidding headroom (Amazon's published rules):
    Fixed bids (MANUAL) ............ 1.0
    Down only (LEGACY_FOR_SALES) ... 1.0  (Amazon may only lower it)
    Up and down (AUTO_FOR_SALES) ... 2.0 top of search, 1.5 elsewhere
    Rule-based (RULE_BASED) ........ unknown: Amazon's ROAS rule moves bids
SB with bid optimisation on, and SD optimised campaigns, are adjusted by
Amazon automatically: Pulse shows its own bid and marks the ceiling unknown.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

PLACEMENTS = ('top', 'rest', 'product')
LABELS = {'top': 'Top of search', 'rest': 'Rest of search', 'product': 'Product pages'}
DYNAMIC = {'MANUAL': {'top': 1.0, 'rest': 1.0, 'product': 1.0},
           'LEGACY_FOR_SALES': {'top': 1.0, 'rest': 1.0, 'product': 1.0},
           'AUTO_FOR_SALES': {'top': 2.0, 'rest': 1.5, 'product': 1.5}}
STRATEGY_LABEL = {'MANUAL': 'Fixed bids', 'LEGACY_FOR_SALES': 'Dynamic bids – down only',
                  'AUTO_FOR_SALES': 'Dynamic bids – up and down', 'RULE_BASED': 'Rule-based bidding'}


def _money(x: float) -> Decimal:
    return Decimal(str(x)).quantize(Decimal('0.01'), ROUND_HALF_UP)


def audience_max_pct(campaign) -> float:
    best = 0.0
    for a in campaign.audience_adjustments or []:
        try:
            best = max(best, float(a.get('percentage') or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    return best


def amazon_managed(campaign) -> str | None:
    """Why Amazon moves this campaign's bids by itself, or None."""
    if campaign.ad_product == 'sp' and campaign.bidding_strategy == 'RULE_BASED':
        return 'Rule-based bidding: Amazon raises and lowers bids against its ROAS rule.'
    if campaign.ad_product == 'sb' and ((campaign.raw or {}).get('bidding') or {}).get('bidOptimization'):
        return 'SB bid optimisation is on: Amazon adjusts bids automatically.'
    if campaign.ad_product == 'sd':
        return 'Sponsored Display optimises bids toward its goal; Amazon may adjust them.'
    return None


def exposure(campaign, base_bid, multiplier=1.0, placements: dict | None = None) -> dict:
    """
    placements: {'top': pct, 'rest': pct, 'product': pct} for this hour; defaults
    to the campaign's current adjustments.
    """
    base = float(base_bid)
    pulse = float(_money(base * float(multiplier)))
    pl = placements or {'top': campaign.placement_top, 'rest': campaign.placement_rest,
                        'product': campaign.placement_product}
    aud = audience_max_pct(campaign)
    managed = amazon_managed(campaign)
    dyn = DYNAMIC.get(campaign.bidding_strategy) if campaign.ad_product == 'sp' else (
        None if managed else {'top': 1.0, 'rest': 1.0, 'product': 1.0})
    rows = []
    for p in PLACEMENTS:
        adj = pl.get(p)
        if campaign.ad_product == 'sd':
            adj = None
        ceiling = None
        if dyn is not None:
            ceiling = float(_money(pulse * (1 + (adj or 0) / 100) * (1 + aud / 100) * dyn[p]))
        rows.append({'placement': p, 'label': LABELS[p], 'placement_pct': adj,
                     'dynamic_factor': dyn[p] if dyn else None, 'ceiling': ceiling})
    known = [r['ceiling'] for r in rows if r['ceiling'] is not None]
    return {
        'base_bid': float(_money(base)), 'multiplier': float(multiplier), 'pulse_bid': pulse,
        'audience_max_pct': aud, 'strategy': STRATEGY_LABEL.get(campaign.bidding_strategy, campaign.bidding_strategy),
        'by_placement': rows, 'max_ceiling': max(known) if known else None,
        'amazon_managed': managed,
    }

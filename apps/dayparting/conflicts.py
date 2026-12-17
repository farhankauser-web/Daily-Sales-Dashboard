"""
Checks run before a schedule is saved or activated. Each finding is
{'level': 'block' | 'warn', 'code', 'message'}. Any 'block' finding stops
activation until it is resolved.
"""
from __future__ import annotations

from datetime import date

from .exposure import amazon_managed
from .models import AdsBidEntity, AdsBudgetRule, AdsCampaign, DaypartSchedule


def check(schedule: DaypartSchedule, today: date | None = None) -> list[dict]:
    today = today or date.today()
    out = []
    c = AdsCampaign.objects.filter(marketplace=schedule.marketplace, campaign_id=schedule.campaign_id).first()
    if c is None:
        return [{'level': 'block', 'code': 'not_synced', 'message': 'Campaign not found in the Amazon settings mirror yet.'}]
    if c.state == 'archived':
        out.append({'level': 'block', 'code': 'archived', 'message': 'Campaign is archived on Amazon.'})
    if c.end_date and c.end_date < today:
        out.append({'level': 'block', 'code': 'ended', 'message': f'Campaign ended on {c.end_date}.'})
    if c.state == 'paused':
        out.append({'level': 'warn', 'code': 'paused',
                    'message': 'Campaign is paused on Amazon. Pulse will not switch it on; the schedule only applies once you enable it.'})
    others = (DaypartSchedule.objects.filter(marketplace=schedule.marketplace, campaign_id=schedule.campaign_id,
                                             status='active').exclude(pk=schedule.pk))
    if others.exists():
        out.append({'level': 'block', 'code': 'other_active', 'message': 'Another schedule is already active on this campaign.'})

    managed = amazon_managed(c)
    if schedule.use_bids:
        if c.ad_product == 'sp' and c.bidding_strategy == 'RULE_BASED':
            out.append({'level': 'block', 'code': 'rule_based_bidding',
                        'message': 'Rule-based bidding is on. Amazon and Pulse would both move bids: switch the campaign to fixed or dynamic bids, or turn off the bid lever.'})
        elif managed:
            out.append({'level': 'warn', 'code': 'amazon_managed_bids', 'message': managed + ' Pulse multipliers act on the bid Amazon starts from.'})
        if c.ad_product == 'sp' and c.bidding_strategy == 'AUTO_FOR_SALES':
            out.append({'level': 'warn', 'code': 'dynamic_up',
                        'message': 'Dynamic bids – up and down: Amazon can raise Pulse’s bid by up to 100% on top of search and 50% elsewhere. See the effective-bid column.'})
        if not AdsBidEntity.objects.filter(marketplace=c.marketplace, campaign_id=c.campaign_id).exclude(state='archived').exists():
            out.append({'level': 'block', 'code': 'no_bids', 'message': 'No keyword, target or ad-group bids are mirrored for this campaign yet.'})

    rules = list(AdsBudgetRule.objects.filter(marketplace=c.marketplace, campaign_id=c.campaign_id)
                 .exclude(status__in=['EXPIRED']).exclude(state__in=['DISABLED', 'PAUSED']))
    for r in rules:
        msg = f'Amazon budget rule “{r.name}” ({(r.rule_type or "rule").lower()}, +{r.increase_pct or "?"}%) is attached.'
        if schedule.use_budget:
            out.append({'level': 'block', 'code': 'budget_rule',
                        'message': msg + ' It would stack with Pulse’s top-up: remove the rule in Amazon or turn off the budget lever.'})
        else:
            out.append({'level': 'warn', 'code': 'budget_rule_present', 'message': msg + ' It can raise the budget on its own.'})
    if schedule.use_placement and c.ad_product == 'sd':
        out.append({'level': 'block', 'code': 'no_placements', 'message': 'Sponsored Display has no placement adjustments.'})
    if schedule.use_pause and c.state != 'enabled':
        out.append({'level': 'warn', 'code': 'pause_on_paused', 'message': 'Pause windows only apply while the campaign is enabled.'})
    return out


def blocking(findings: list[dict]) -> bool:
    return any(f['level'] == 'block' for f in findings)

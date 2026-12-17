"""
Read access to the Amazon Ads Campaign Management API (SP v3, SB v4/v3, SD),
normalised into one shape per entity. Phase 1: READ ONLY — nothing in this
module sends a change to Amazon.

Response shapes confirmed against the live API on 2026-12-17 (USA profile).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime
from decimal import Decimal

import requests
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

CT = {
    'sp_campaign': 'application/vnd.spCampaign.v3+json',
    'sp_adgroup':  'application/vnd.spAdGroup.v3+json',
    'sp_keyword':  'application/vnd.spKeyword.v3+json',
    'sp_target':   'application/vnd.spTargetingClause.v3+json',
    'sb_campaign': 'application/vnd.sbcampaignresource.v4+json',
    'sp_usage':    'application/vnd.spcampaignbudgetusage.v1+json',
    'sb_usage':    'application/vnd.sbcampaignbudgetusage.v1+json',
    'sd_usage':    'application/vnd.sdcampaignbudgetusage.v1+json',
}
LIVE_STATES = ['ENABLED', 'PAUSED']
SP_PLACEMENTS = {'PLACEMENT_TOP': 'top', 'PLACEMENT_REST_OF_SEARCH': 'rest',
                 'PLACEMENT_PRODUCT_PAGE': 'product'}
SB_PLACEMENTS = {'TOP_OF_SEARCH': 'top', 'REST_OF_SEARCH': 'rest', 'DETAIL_PAGE': 'product',
                 'HOME': 'other', 'OTHER': 'other'}


class CMError(Exception):
    pass


def _d(v) -> Decimal | None:
    return None if v is None else Decimal(str(v)).quantize(Decimal('0.01'))


def _date(v) -> date | None:
    if not v:
        return None
    v = str(v)
    try:
        return date.fromisoformat(v) if '-' in v else datetime.strptime(v, '%Y%m%d').date()
    except ValueError:
        return None


class CMClient:
    def __init__(self, cfg, session=None):
        from apps.amazon_api.services import AdsAPIClient
        self.cfg = cfg
        self._ads = AdsAPIClient(cfg)
        self.endpoint = self._ads.ADS_ENDPOINT
        self.http = session or requests.Session()
        self._hdr = None
        self._hdr_at = 0.0

    # ── transport ───────────────────────────────────────────────────────
    def headers(self, ct: str | None = None) -> dict:
        if self._hdr is None or time.time() - self._hdr_at > 3000:   # tokens last 60 min
            self._hdr = self._ads._headers()
            self._hdr_at = time.time()
        h = dict(self._hdr)
        if ct:
            h['Content-Type'] = ct
            h['Accept'] = ct
        return h

    def request(self, method: str, path: str, *, ct: str | None = None, body=None, tries: int = 5):
        url = self.endpoint + path
        for attempt in range(tries):
            r = self.http.request(method, url, headers=self.headers(ct),
                                  data=json.dumps(body) if body is not None else None, timeout=60)
            if r.status_code == 429 or r.status_code >= 500:
                wait = float(r.headers.get('Retry-After') or 0) or min(30, 2 ** attempt)
                logger.warning('ads_cm %s %s -> %s, retry in %.0fs', method, path, r.status_code, wait)
                time.sleep(wait)
                continue
            if r.status_code >= 400:
                raise CMError(f'{method} {path} -> {r.status_code}: {r.text[:300]}')
            return r.json() if r.content else {}
        raise CMError(f'{method} {path}: gave up after {tries} tries')

    def _list_v3(self, path: str, ct: str, key: str, body: dict, page: int = 1000) -> list[dict]:
        out, token = [], None
        while True:
            b = dict(body, maxResults=page)
            if token:
                b['nextToken'] = token
            j = self.request('POST', path, ct=ct, body=b)
            out.extend(j.get(key) or [])
            token = j.get('nextToken')
            if not token:
                return out

    def _list_offset(self, path: str, params: str) -> list[dict]:
        out, start = [], 0
        while True:
            j = self.request('GET', f'{path}?{params}&startIndex={start}&count=100')
            if not isinstance(j, list):
                raise CMError(f'GET {path}: unexpected {type(j).__name__}')
            out.extend(j)
            if len(j) < 100:
                return out
            start += 100

    # ── campaigns ───────────────────────────────────────────────────────
    def campaigns(self) -> tuple[list[dict], list[str]]:
        """(campaigns, failed ad products). One failing type never blocks the others."""
        live = {'stateFilter': {'include': LIVE_STATES}}
        jobs = {
            'sp': lambda: [norm_sp_campaign(c) for c in
                           self._list_v3('/sp/campaigns/list', CT['sp_campaign'], 'campaigns', live)],
            # SB v4 list pages are capped at 100 (confirmed 2026-12-17)
            'sb': lambda: [norm_sb_campaign(c) for c in
                           self._list_v3('/sb/v4/campaigns/list', CT['sb_campaign'], 'campaigns', live, page=100)],
            'sd': lambda: [norm_sd_campaign(c) for c in
                           self._list_offset('/sd/campaigns', 'stateFilter=enabled,paused')],
        }
        rows, failed = [], []
        for ap, fn in jobs.items():
            try:
                rows.extend(fn())
            except CMError as e:
                logger.warning('campaign list %s failed: %s', ap, e)
                failed.append(f'{ap}: {e}')
        return rows, failed

    # ── bids ────────────────────────────────────────────────────────────
    def bid_entities(self) -> tuple[list[dict], list[str]]:
        """(entities, errors). A failing entity family is reported, not fatal."""
        live = {'stateFilter': {'include': LIVE_STATES}}
        out, errors = [], []
        jobs = [
            ('sp adgroups', lambda: [norm_sp_adgroup(x) for x in
                self._list_v3('/sp/adGroups/list', CT['sp_adgroup'], 'adGroups', live)]),
            ('sp keywords', lambda: [norm_sp_keyword(x) for x in
                self._list_v3('/sp/keywords/list', CT['sp_keyword'], 'keywords', live)]),
            ('sp targets', lambda: [norm_sp_target(x) for x in
                self._list_v3('/sp/targets/list', CT['sp_target'], 'targetingClauses', live)]),
            ('sb keywords', lambda: [norm_sb_keyword(x) for x in
                self._list_offset('/sb/keywords', 'stateFilter=enabled,paused')]),
            ('sd adgroups', lambda: [norm_sd_adgroup(x) for x in
                self._list_offset('/sd/adGroups', 'stateFilter=enabled,paused')]),
            ('sd targets', lambda: [norm_sd_target(x) for x in
                self._list_offset('/sd/targets', 'stateFilter=enabled,paused')]),
        ]
        for name, fn in jobs:
            try:
                out.extend(fn())
            except CMError as e:
                errors.append(f'{name}: {e}')
        return out, errors

    # ── budget rules ────────────────────────────────────────────────────
    def budget_rules(self, ad_product: str, campaign_id: str) -> list[dict]:
        j = self.request('GET', f'/{ad_product}/campaigns/{campaign_id}/budgetRules')
        return [norm_budget_rule(r) for r in (j.get('associatedRules') or [])]

    # ── budget usage ────────────────────────────────────────────────────
    def budget_usage(self, ad_product: str, campaign_ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(campaign_ids), 100):
            j = self.request('POST', f'/{ad_product}/campaigns/budget/usage',
                             ct=CT[f'{ad_product}_usage'],
                             body={'campaignIds': [str(c) for c in campaign_ids[i:i + 100]]})
            for s in j.get('success') or []:
                out.append({'campaign_id': str(s['campaignId']), 'budget': _d(s.get('budget')),
                            'usage_pct': Decimal(str(s.get('budgetUsagePercent') or 0)).quantize(Decimal('0.01')),
                            'usage_updated_at': parse_datetime(s['usageUpdatedTimestamp'])
                                                if s.get('usageUpdatedTimestamp') else None})
            for e in j.get('error') or []:
                logger.warning('budget usage error %s: %s', ad_product, e)
        return out


# ── normalisers (pure) ──────────────────────────────────────────────────
def _state(v) -> str:
    v = (v or '').lower()
    return v if v in ('enabled', 'paused', 'archived') else (v or 'other')


def norm_sp_campaign(c: dict) -> dict:
    db = c.get('dynamicBidding') or {}
    pl = {SP_PLACEMENTS.get(p.get('placement'), 'other'): p.get('percentage')
          for p in db.get('placementBidding') or []}
    b = c.get('budget') or {}
    return {'ad_product': 'sp', 'campaign_id': str(c['campaignId']), 'name': c.get('name', ''),
            'state': _state(c.get('state')), 'budget': _d(b.get('budget')),
            'budget_type': (b.get('budgetType') or '').lower(),
            'bidding_strategy': db.get('strategy') or '',
            'placement_top': pl.get('top', 0), 'placement_rest': pl.get('rest', 0),
            'placement_product': pl.get('product', 0),
            'audience_adjustments': db.get('shopperCohortBidding') or [],
            'portfolio_id': str(c.get('portfolioId') or ''),
            'start_date': _date(c.get('startDate')), 'end_date': _date(c.get('endDate')), 'raw': c}


def norm_sb_campaign(c: dict) -> dict:
    bd = c.get('bidding') or {}
    pl = {SB_PLACEMENTS.get(p.get('placement'), 'other'): p.get('percentage')
          for p in bd.get('bidAdjustmentsByPlacement') or []}
    strategy = bd.get('bidOptimizationStrategy') or ('AUTO' if bd.get('bidOptimization') else 'MANUAL')
    return {'ad_product': 'sb', 'campaign_id': str(c['campaignId']), 'name': c.get('name', ''),
            'state': _state(c.get('state')), 'budget': _d(c.get('budget')),
            'budget_type': (c.get('budgetType') or '').lower(), 'bidding_strategy': strategy,
            'placement_top': pl.get('top'), 'placement_rest': pl.get('rest'),
            'placement_product': pl.get('product'),
            'audience_adjustments': bd.get('shopperCohortBidAdjustments') or [],
            'portfolio_id': str(c.get('portfolioId') or ''),
            'start_date': _date(c.get('startDate')), 'end_date': _date(c.get('endDate')), 'raw': c}


def norm_sd_campaign(c: dict) -> dict:
    return {'ad_product': 'sd', 'campaign_id': str(c['campaignId']), 'name': c.get('name', ''),
            'state': _state(c.get('state')), 'budget': _d(c.get('budget')),
            'budget_type': (c.get('budgetType') or '').lower(),
            'bidding_strategy': c.get('costType') or '', 'placement_top': None,
            'placement_rest': None, 'placement_product': None, 'audience_adjustments': [],
            'portfolio_id': str(c.get('portfolioId') or ''),
            'start_date': _date(c.get('startDate')), 'end_date': _date(c.get('endDate')), 'raw': c}


def _bid(ad_product, etype, eid, cid, agid, label, match, state, bid):
    return {'ad_product': ad_product, 'entity_type': etype, 'entity_id': str(eid),
            'campaign_id': str(cid), 'ad_group_id': str(agid or ''), 'label': (label or '')[:300],
            'match_type': (match or '').lower(), 'state': _state(state), 'bid': _d(bid)}


def _expr(e) -> str:
    return '; '.join(f"{x.get('type')}={x.get('value', '')}" for x in (e or []))


def norm_sp_adgroup(a):  return _bid('sp', 'adgroup', a['adGroupId'], a['campaignId'], a['adGroupId'], a.get('name'), '', a.get('state'), a.get('defaultBid'))
def norm_sp_keyword(k):  return _bid('sp', 'keyword', k['keywordId'], k['campaignId'], k.get('adGroupId'), k.get('keywordText'), k.get('matchType'), k.get('state'), k.get('bid'))
def norm_sp_target(t):   return _bid('sp', 'target', t['targetId'], t['campaignId'], t.get('adGroupId'), _expr(t.get('resolvedExpression') or t.get('expression')), t.get('expressionType'), t.get('state'), t.get('bid'))
def norm_sb_keyword(k):  return _bid('sb', 'keyword', k['keywordId'], k['campaignId'], k.get('adGroupId'), k.get('keywordText'), k.get('matchType'), k.get('state'), k.get('bid'))
def norm_sd_adgroup(a):  return _bid('sd', 'adgroup', a['adGroupId'], a['campaignId'], a['adGroupId'], a.get('name'), '', a.get('state'), a.get('defaultBid'))
def norm_sd_target(t):   return _bid('sd', 'target', t['targetId'], t['campaignId'], t.get('adGroupId'), _expr(t.get('resolvedExpression') or t.get('expression')), t.get('expressionType'), t.get('state'), t.get('bid'))


def norm_budget_rule(r: dict) -> dict:
    d = r.get('ruleDetails') or {}
    inc = (d.get('budgetIncreaseBy') or {}).get('value')
    return {'rule_id': str(r.get('ruleId') or d.get('name') or ''), 'name': d.get('name') or '',
            'rule_type': d.get('ruleType') or ('PERFORMANCE' if d.get('performanceMeasureCondition') else 'SCHEDULE'),
            'state': r.get('ruleState') or '', 'status': r.get('ruleStatus') or '',
            'increase_pct': Decimal(str(inc)) if inc is not None else None, 'details': r}


# ═══ Phase 3: scoped reads and writes ═══════════════════════════════════
# Writes are only ever called by apps.dayparting.executor, which records every
# change (DaypartChange) and verifies it by reading Amazon back.

SP_PLACEMENT_KEYS = {'top': 'PLACEMENT_TOP', 'rest': 'PLACEMENT_REST_OF_SEARCH', 'product': 'PLACEMENT_PRODUCT_PAGE'}
SB_PLACEMENT_KEYS = {'top': 'TOP_OF_SEARCH', 'rest': 'REST_OF_SEARCH', 'product': 'DETAIL_PAGE'}


def _chunks(xs, n):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


class CMWriter(CMClient):
    """Scoped reads for a set of campaigns + batch updates with per-item results."""

    # ── scoped reads ────────────────────────────────────────────────────
    def campaigns_by_id(self, ad_product: str, ids: list[str]) -> list[dict]:
        out = []
        for ch in _chunks([str(i) for i in ids], 100):
            if ad_product == 'sp':
                out += [norm_sp_campaign(c) for c in self._list_v3(
                    '/sp/campaigns/list', CT['sp_campaign'], 'campaigns', {'campaignIdFilter': {'include': ch}})]
            elif ad_product == 'sb':
                out += [norm_sb_campaign(c) for c in self._list_v3(
                    '/sb/v4/campaigns/list', CT['sb_campaign'], 'campaigns', {'campaignIdFilter': {'include': ch}}, page=100)]
            else:
                out += [norm_sd_campaign(c) for c in self._list_offset(
                    '/sd/campaigns', 'campaignIdFilter=' + ','.join(ch))]
        return out

    def bids_by_campaign(self, ad_product: str, ids: list[str]) -> list[dict]:
        out = []
        live = {'stateFilter': {'include': LIVE_STATES}}
        for ch in _chunks([str(i) for i in ids], 100):
            f = {**live, 'campaignIdFilter': {'include': ch}}
            if ad_product == 'sp':
                out += [norm_sp_adgroup(x) for x in self._list_v3('/sp/adGroups/list', CT['sp_adgroup'], 'adGroups', f)]
                out += [norm_sp_keyword(x) for x in self._list_v3('/sp/keywords/list', CT['sp_keyword'], 'keywords', f)]
                out += [norm_sp_target(x) for x in self._list_v3('/sp/targets/list', CT['sp_target'], 'targetingClauses', f)]
            elif ad_product == 'sb':
                q = 'stateFilter=enabled,paused&campaignIdFilter=' + ','.join(ch)
                out += [norm_sb_keyword(x) for x in self._list_offset('/sb/keywords', q)]
            else:
                q = 'stateFilter=enabled,paused&campaignIdFilter=' + ','.join(ch)
                out += [norm_sd_adgroup(x) for x in self._list_offset('/sd/adGroups', q)]
                out += [norm_sd_target(x) for x in self._list_offset('/sd/targets', q)]
        return out

    # ── writes ──────────────────────────────────────────────────────────
    def update(self, ad_product: str, entity_type: str, items: list[dict]) -> dict[str, tuple[bool, str]]:
        """
        items: [{'id': entity id, ...payload fields as Amazon expects}].
        Returns {id: (ok, message)} for every item sent. Never raises for an
        item-level rejection; raises CMError only when the whole call fails.
        """
        results: dict[str, tuple[bool, str]] = {}
        route = {
            ('sp', 'campaign'): ('/sp/campaigns', CT['sp_campaign'], 'campaigns', 'campaignId', 1000, 'v3'),
            ('sp', 'keyword'):  ('/sp/keywords', CT['sp_keyword'], 'keywords', 'keywordId', 1000, 'v3'),
            ('sp', 'target'):   ('/sp/targets', CT['sp_target'], 'targetingClauses', 'targetId', 1000, 'v3'),
            ('sp', 'adgroup'):  ('/sp/adGroups', CT['sp_adgroup'], 'adGroups', 'adGroupId', 1000, 'v3'),
            ('sb', 'campaign'): ('/sb/v4/campaigns', CT['sb_campaign'], 'campaigns', 'campaignId', 100, 'v3'),
            ('sb', 'keyword'):  ('/sb/keywords', None, None, 'keywordId', 100, 'list'),
            ('sd', 'campaign'): ('/sd/campaigns', None, None, 'campaignId', 100, 'list'),
            ('sd', 'target'):   ('/sd/targets', None, None, 'targetId', 100, 'list'),
            ('sd', 'adgroup'):  ('/sd/adGroups', None, None, 'adGroupId', 100, 'list'),
        }.get((ad_product, entity_type))
        if route is None:
            return {str(i['id']): (False, f'{ad_product} {entity_type} updates not supported') for i in items}
        path, ct, key, idf, size, style = route
        for ch in _chunks(items, size):
            body_items = []
            for it in ch:
                b = {k: v for k, v in it.items() if k != 'id'}
                b[idf] = int(it['id']) if style == 'list' else str(it['id'])
                body_items.append(b)
            if style == 'v3':
                j = self.request('PUT', path, ct=ct, body={key: body_items})
                block = j.get(key) or {}
                for s in block.get('success') or []:
                    results[str(ch[s['index']]['id'])] = (True, '')
                for e in block.get('error') or []:
                    msg = '; '.join(f"{x.get('errorType', '')}: {json.dumps(x.get('errorValue', ''))[:160]}"
                                    for x in (e.get('errors') or [])) or 'rejected'
                    results[str(ch[e['index']]['id'])] = (False, msg)
            else:
                j = self.request('PUT', path, body=body_items)
                for n, r in enumerate(j if isinstance(j, list) else []):
                    rid = str(r.get(idf) or ch[n]['id'])
                    ok = (r.get('code') or '').upper() == 'SUCCESS'
                    results[rid] = (ok, '' if ok else f"{r.get('code')}: {r.get('description', '')}"[:300])
            for it in ch:
                results.setdefault(str(it['id']), (False, 'no result returned by Amazon'))
        return results


def campaign_payload(ad_product: str, raw: dict, changes: dict) -> dict:
    """
    Amazon update body for one campaign. `changes` uses Pulse field names
    (budget, state, placement_top/rest/product). Nested bidding objects are
    sent whole, copied from Amazon's current value, so the strategy and
    audience adjustments are preserved.
    """
    p = {}
    if 'budget' in changes:
        if ad_product == 'sp':
            p['budget'] = {'budget': float(changes['budget']), 'budgetType': 'DAILY'}
        else:
            p['budget'] = float(changes['budget'])
    if 'state' in changes:
        p['state'] = changes['state'].upper() if ad_product in ('sp', 'sb') else changes['state'].lower()
    plc = {k[len('placement_'):]: int(v) for k, v in changes.items() if k.startswith('placement_')}
    if plc and ad_product == 'sp':
        db = json.loads(json.dumps(raw.get('dynamicBidding') or {}))
        cur = {x['placement']: x['percentage'] for x in db.get('placementBidding') or []}
        for k, v in plc.items():
            cur[SP_PLACEMENT_KEYS[k]] = v
        db['placementBidding'] = [{'placement': k, 'percentage': v} for k, v in cur.items()]
        p['dynamicBidding'] = db
    elif plc and ad_product == 'sb':
        bd = json.loads(json.dumps(raw.get('bidding') or {}))
        cur = {x['placement']: x['percentage'] for x in bd.get('bidAdjustmentsByPlacement') or []}
        for k, v in plc.items():
            cur[SB_PLACEMENT_KEYS[k]] = v
        bd['bidAdjustmentsByPlacement'] = [{'placement': k, 'percentage': v} for k, v in cur.items()]
        p['bidding'] = bd
    return p


def bid_payload(ad_product: str, entity: dict, bid) -> dict:
    field = 'defaultBid' if entity['entity_type'] == 'adgroup' else 'bid'
    p = {field: float(bid)}
    if ad_product == 'sb' and entity['entity_type'] == 'keyword':
        p.update({'adGroupId': int(entity['ad_group_id']), 'campaignId': int(entity['campaign_id'])})
    return p

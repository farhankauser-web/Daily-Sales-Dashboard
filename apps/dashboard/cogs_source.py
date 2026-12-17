"""
Where a marketplace's product cost (COGS) comes from.

Stock is bought once per stock pool, so its cost is entered once per pool,
against the pool's home marketplace (apps.core.markets.POOLS):

    Canada              → USA COGS   (Pan-American FBA ships CA orders from US stock)
    FR / IT / ES / NL … → DE COGS    (Pan-European FBA, one EU stock held via DE)
    USA, UK, DE, AE, SA → their own

A cost entered in another currency is converted into the selling
marketplace's currency: USA COGS (USD) become CAD for Canada at that COGS
month's average ECB rate. EUR → EUR needs no conversion.

Every COGS read that prices a sale goes through `cogs_entries()` so the rule
lives in one place. COGS rows entered directly against a Canada or FR/IT/ES/NL
product are ignored by design — the pool's home marketplace is the single
source of truth.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from apps.core.markets import MARKETPLACES, inventory_marketplace, pool_of

_COST_FIELDS = ('unit_cost', 'shipping_cost', 'duties_cost', 'prep_cost', 'other_cost')


def cogs_marketplace(marketplace: str) -> str:
    """The marketplace whose COGS rows price sales in `marketplace`."""
    mp = (marketplace or '').lower()
    if mp not in MARKETPLACES:
        return mp
    return inventory_marketplace(pool_of(mp))


def currency(marketplace: str) -> str:
    return MARKETPLACES.get(marketplace, ('', '', 'USD', ''))[2]


def _usd_rate_for_month(cur: str, month: date) -> float | None:
    """Average ECB rate (USD per unit of `cur`) over `month`; the latest rate
    before it when the month has none yet; None when nothing is stored."""
    from apps.core.fx import PEGGED_PER_USD
    from .models import DailyFXRate
    if cur == 'USD':
        return 1.0
    if cur in PEGGED_PER_USD:
        return float(1 / PEGGED_PER_USD[cur])
    nxt = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    vals = list(DailyFXRate.objects.filter(currency=cur, date__gte=month, date__lt=nxt)
                .values_list('rate_to_usd', flat=True))
    if vals:
        return float(sum(vals)) / len(vals)
    last = (DailyFXRate.objects.filter(currency=cur, date__lt=nxt)
            .order_by('-date').values_list('rate_to_usd', flat=True).first())
    return float(last) if last is not None else None


def fx_factor(from_mp: str, to_mp: str, month: date, _memo: dict | None = None) -> float | None:
    """Multiply an amount in from_mp's currency by this to get to_mp's.
    Not cached across calls: the current month's average moves daily."""
    a, b = currency(from_mp), currency(to_mp)
    if a == b:
        return 1.0
    memo = _memo if _memo is not None else {}
    m = month.replace(day=1)
    for cur in (a, b):
        if (cur, m) not in memo:
            memo[(cur, m)] = _usd_rate_for_month(cur, m)
    ra, rb = memo[(a, m)], memo[(b, m)]
    if not ra or not rb:
        return None
    return ra / rb


GR_PREFIX = 'AMZN.GR.'


def gr_parent_sku(sku: str, known) -> str | None:
    """
    Amazon Grade-and-Resell SKUs look like AMZN.GR.<parent-sku>-<hash>-<cond>.
    They are the same physical unit as the parent, so they cost the same.
    Returns the longest dash-prefix of the body that is in `known` (a set or
    dict of upper-case SKUs), or None.
    """
    s = (sku or '').upper()
    if not s.startswith(GR_PREFIX):
        return None
    parts = s[len(GR_PREFIX):].split('-')
    for i in range(len(parts), 0, -1):
        cand = '-'.join(parts[:i])
        if dict.__contains__(known, cand) if isinstance(known, dict) else cand in known:
            return cand
    return None


class SkuCostMap(dict):
    """
    {SKU_UPPER: cost} that also answers for Grade-and-Resell variants
    (AMZN.GR.<parent>-...) with the parent's cost. Drop-in for a plain dict:
    get(), [] and `in` all fall back to the parent.
    """

    def _key(self, k):
        if dict.__contains__(self, k):
            return k
        return gr_parent_sku(k, self) if isinstance(k, str) else None

    def get(self, k, default=None):
        kk = self._key(k)
        return dict.__getitem__(self, kk) if kk is not None else default

    def __contains__(self, k):
        return self._key(k) is not None

    def __missing__(self, k):
        kk = gr_parent_sku(k, self) if isinstance(k, str) else None
        if kk is None:
            raise KeyError(k)
        return dict.__getitem__(self, kk)


class SourcedCOGS:
    """A COGSEntry from the pool's home marketplace, with its money fields in
    the selling marketplace's currency. Read-only; same attribute names as
    COGSEntry so existing pricing code works unchanged."""

    def __init__(self, entry, factor: float, source_mp: str):
        self._e = entry
        self.product = entry.product
        self.month = entry.month
        self.source_marketplace = source_mp
        self.fx_factor = factor
        for f in _COST_FIELDS:
            v = getattr(entry, f) or 0
            setattr(self, f, Decimal(str(round(float(v) * factor, 4))))

    @property
    def total_cost(self):
        return sum((getattr(self, f) for f in _COST_FIELDS), Decimal('0'))

    def __getattr__(self, name):          # anything else → the real entry
        return getattr(self._e, name)


def cogs_entries(marketplace: str, **filters):
    """COGSEntry rows that price sales in `marketplace` (own rows for a pool's
    home marketplace, the home marketplace's rows otherwise), converted to
    `marketplace`'s currency. Extra Django filters (month=…, month__gte=…)
    are applied to the query. Rows whose month has no FX rate are skipped —
    better a visible "missing COGS" than a cost in the wrong currency."""
    from .models import COGSEntry
    src = cogs_marketplace(marketplace)
    qs = COGSEntry.objects.filter(product__marketplace=src, **filters).select_related('product')
    if src == marketplace and currency(src) == currency(marketplace):
        return list(qs)
    out, memo = [], {}
    for e in qs:
        k = fx_factor(src, marketplace, e.month, memo)
        if k is None:
            continue
        out.append(SourcedCOGS(e, k, src) if k != 1.0 or src != marketplace else e)
    return out

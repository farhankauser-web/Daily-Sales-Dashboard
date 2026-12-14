"""
Where we SELL versus where STOCK is planned.

A *marketplace* is an Amazon storefront we sell and report on: sales, PPC,
P&L and settlements are always per marketplace (usa, ca, uk, de, fr, ...).

A *stock pool* is one physical inventory that a set of marketplaces sells
from. Containers, FBA/AWD stock, runway, loading plans, reorders and the
cash-flow ledger are planned per pool:

    usa  ← usa + ca          Pan-American FBA: Canada sells from US stock
    uk   ← uk                (post-Brexit, separate stock)
    eu   ← de fr it es nl …  Pan-European FBA: one EU stock, held via DE
    ae   ← ae
    sa   ← sa

This module is the ONLY place that list lives. Templates render the region
tabs from it (``{% region_tabs %}``) and Python code asks it for a pool's
marketplaces, currency and inventory account instead of hard-coding them.
Adding a country is one line in MARKETPLACES (plus its SP-API config).
"""
from __future__ import annotations

# code → (label, flag, currency, stock pool)
MARKETPLACES: dict[str, tuple[str, str, str, str]] = {
    'usa': ('USA',         '🇺🇸', 'USD', 'usa'),
    'ca':  ('Canada',      '🇨🇦', 'CAD', 'usa'),
    'uk':  ('UK',          '🇬🇧', 'GBP', 'uk'),
    'de':  ('Germany',     '🇩🇪', 'EUR', 'eu'),
    'fr':  ('France',      '🇫🇷', 'EUR', 'eu'),
    'it':  ('Italy',       '🇮🇹', 'EUR', 'eu'),
    'es':  ('Spain',       '🇪🇸', 'EUR', 'eu'),
    'nl':  ('Netherlands', '🇳🇱', 'EUR', 'eu'),
    'be':  ('Belgium',     '🇧🇪', 'EUR', 'eu'),
    'se':  ('Sweden',      '🇸🇪', 'SEK', 'eu'),
    'pl':  ('Poland',      '🇵🇱', 'PLN', 'eu'),
    'ae':  ('UAE',         '🇦🇪', 'AED', 'ae'),
    'sa':  ('KSA',         '🇸🇦', 'SAR', 'sa'),
}

# code → (label, flag, currency, marketplace whose SP-API account holds the
# pool's FBA stock). Order here is the order of the tabs.
POOLS: dict[str, tuple[str, str, str, str]] = {
    'usa': ('USA', '🇺🇸', 'USD', 'usa'),
    'uk':  ('UK',  '🇬🇧', 'GBP', 'uk'),
    'eu':  ('EU',  '🇪🇺', 'EUR', 'de'),
    'ae':  ('UAE', '🇦🇪', 'AED', 'ae'),
    'sa':  ('KSA', '🇸🇦', 'SAR', 'sa'),
}

DEFAULT_POOL = 'usa'

# Codes a stock pool used to be stored under. 'de' was the EU pool until the
# EU-wide pool replaced it (migration inventory_planning 0015).
LEGACY_POOL_CODES = {'de': 'eu'}


def pool_codes() -> list[str]:
    return list(POOLS)


def pools() -> list[dict]:
    """[{code, label, flag, currency}] in tab order."""
    return [{'code': c, 'label': lb, 'flag': fl, 'currency': cur}
            for c, (lb, fl, cur, _inv) in POOLS.items()]


def normalize_pool(code: str | None) -> str:
    """A pool code from a request or an import: lower-cased, legacy codes
    mapped ('de' → 'eu'), a marketplace mapped to its pool ('ca' → 'usa').
    Unknown codes fall back to the default pool rather than raising, which
    matches what every view did with a missing ?region=."""
    c = (code or '').strip().lower()
    c = LEGACY_POOL_CODES.get(c, c)
    if c in POOLS:
        return c
    if c in MARKETPLACES:
        return MARKETPLACES[c][3]
    return DEFAULT_POOL


def pool_of(marketplace: str) -> str:
    return MARKETPLACES[marketplace.lower()][3]


def pool_marketplaces(pool: str, same_currency: bool = False) -> list[str]:
    """Marketplaces whose demand draws on `pool`. With same_currency, only
    those trading in the pool's own currency: money must never be summed
    across currencies (a CAD payout is not USD)."""
    pool = normalize_pool(pool)
    cur = POOLS[pool][2]
    return [m for m, (_l, _f, mcur, p) in MARKETPLACES.items()
            if p == pool and (not same_currency or mcur == cur)]


def pool_currency(pool: str) -> str:
    return POOLS[normalize_pool(pool)][2]


def pool_label(pool: str) -> str:
    return POOLS[normalize_pool(pool)][0]


def inventory_marketplace(pool: str) -> str:
    """The marketplace whose SP-API account reports this pool's FBA stock."""
    return POOLS[normalize_pool(pool)][3]


def pool_for_inventory_marketplace(marketplace: str) -> str | None:
    """Inverse of inventory_marketplace: 'de' → 'eu', 'ca' → None (Canada
    holds no stock of its own)."""
    for code, (_l, _f, _c, inv) in POOLS.items():
        if inv == marketplace:
            return code
    return None

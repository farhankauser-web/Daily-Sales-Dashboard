"""
Which marketplace a settlement belongs to, and the per-SKU fee writer.

Amazon issues ONE settlement per marketplace (Amazon.de, Amazon.fr, … are
separate settlements, each in its own currency) but tags every settlement of
a unified account with ALL of the account's marketplace ids, so listing
reports "for DE" returns the FR, NL, ES and IT settlements too, and listing
"for USA" returns Canada's. Until 14 Dec 2026 Pulse filed each settlement
under whichever connection listed it: CAD in the USD P&L, EUR in the GBP P&L,
and FR/NL/ES/IT inside "DE". The marketplace-name column inside the file is
the only reliable owner.
"""
from __future__ import annotations

from collections import Counter, defaultdict

# settlement `marketplace-name` (lower-cased) → Pulse marketplace code
SETTLEMENT_MARKETPLACES = {
    'amazon.com': 'usa', 'amazon.ca': 'ca', 'amazon.com.mx': 'mx',
    'amazon.co.uk': 'uk', 'amazon.de': 'de', 'amazon.fr': 'fr',
    'amazon.it': 'it', 'amazon.es': 'es', 'amazon.nl': 'nl',
    'amazon.com.be': 'be', 'amazon.se': 'se', 'amazon.pl': 'pl',
    'amazon.ie': 'ie', 'amazon.ae': 'ae', 'amazon.sa': 'sa',
}


def row_marketplace(row: dict) -> str | None:
    """Pulse code of one settlement row, or None for rows without an Amazon
    marketplace (account-level fees, the totals row, Non-Amazon/MCF)."""
    name = (row.get('marketplace-name') or '').strip().lower()
    return SETTLEMENT_MARKETPLACES.get(name)


def settlement_owner(rows: list[dict]) -> str | None:
    """The marketplace a settlement belongs to: the Amazon marketplace named
    on most of its rows. None when no row names one."""
    counts = Counter(m for m in (row_marketplace(r) for r in rows) if m)
    return counts.most_common(1)[0][0] if counts else None


def fee_aggregates(rows: list[dict]) -> dict:
    """{(sku, posted date): {'units', 'fba_fee_total'}} for one settlement.
    Small: callers that handle many settlements keep THIS, not the rows (the
    Pulse server has under 1 GB of RAM; a USA settlement is tens of thousands
    of rows)."""
    from apps.amazon_api.services import SPAPIClient
    agg: dict = defaultdict(lambda: {'units': 0, 'fba_fee_total': 0.0})
    for fr in SPAPIClient.extract_fba_fee_rows(rows):
        posted = SPAPIClient.parse_settlement_date(fr['posted_date'])
        if not posted:
            continue
        a = agg[(fr['sku'], posted)]
        a['units'] += fr['units']
        a['fba_fee_total'] += fr['fba_fee_total']
    return dict(agg)


def write_sku_fee_actuals(marketplace: str, audit, rows: list[dict]) -> int:
    """Per-(sku, posted date) FBA fulfilment fee from one settlement, upserted
    into SkuFeeActual. Returns the number of (sku, date) aggregates."""
    return write_fee_aggregates(marketplace, audit, fee_aggregates(rows))


def write_fee_aggregates(marketplace: str, audit, agg: dict) -> int:
    from django.db import transaction

    from apps.dashboard.models import SkuFeeActual

    with transaction.atomic():
        for (sku, posted), v in agg.items():
            units = v['units']
            SkuFeeActual.objects.update_or_create(
                marketplace=marketplace, sku=sku, date=posted,
                defaults={'units': units, 'fba_fee_total': v['fba_fee_total'],
                          'fee_per_unit': (v['fba_fee_total'] / units)
                          if units > 0 else 0,
                          'source_settlement': audit})
    return len(agg)

"""
Daily currency conversion to USD for the Global reporting view.

Source: the European Central Bank's euro foreign-exchange reference rates —
free, no API key, published around 16:00 CET on TARGET business days.
ECB quotes everything per 1 EUR, so a USD rate for any other currency is a
cross rate:   GBP→USD = (USD per EUR) / (GBP per EUR).

AED and SAR are pegged to the dollar (3.6725 and 3.75 per USD) and ECB does
not publish them, so they are constants here rather than rows.

Weekends and bank holidays have no rate: a day uses the latest rate published
on or before it. "Today" therefore uses yesterday's rate until ECB publishes
today's in the afternoon.
"""
from __future__ import annotations

import csv
import io
import zipfile
import xml.etree.ElementTree as ET
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

ECB_DAILY_URL   = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml'
ECB_HISTORY_URL = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip'

PEGGED_PER_USD = {'AED': Decimal('3.6725'), 'SAR': Decimal('3.75')}

# A rate older than this (calendar days) is flagged as stale in the UI. Four
# days covers a normal weekend plus one bank holiday (e.g. Easter Monday).
STALE_AFTER_DAYS = 4


def ecb_currencies() -> list[str]:
    """Currencies we sell in that need an ECB rate (everything except USD and
    the dollar-pegged Gulf currencies)."""
    from apps.core.markets import MARKETPLACES
    cur = {m[2] for m in MARKETPLACES.values()}
    return sorted(c for c in cur if c != 'USD' and c not in PEGGED_PER_USD)


# ── Parsing ───────────────────────────────────────────────────────────────────
def parse_ecb_xml(content: bytes) -> dict[date, dict[str, Decimal]]:
    """ECB eurofxref XML → {date: {currency: units per 1 EUR}}."""
    root = ET.fromstring(content)
    out: dict[date, dict[str, Decimal]] = {}
    for el in root.iter():
        if not el.tag.endswith('Cube') or 'time' not in el.attrib:
            continue
        d = date.fromisoformat(el.attrib['time'])
        out[d] = {c.attrib['currency']: Decimal(c.attrib['rate'])
                  for c in el if 'currency' in c.attrib}
    return out


def parse_ecb_csv(text: str) -> dict[date, dict[str, Decimal]]:
    """ECB eurofxref-hist CSV (Date,USD,JPY,…) → same shape as parse_ecb_xml.
    Missing values are 'N/A'; the header and rows end with a stray comma."""
    out: dict[date, dict[str, Decimal]] = {}
    rows = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(rows)]
    for row in rows:
        if not row or not row[0].strip():
            continue
        d = date.fromisoformat(row[0].strip())
        rates = {}
        for cur, val in zip(header[1:], row[1:]):
            val = val.strip()
            if cur and val and val != 'N/A':
                rates[cur] = Decimal(val)
        out[d] = rates
    return out


def parse_ecb_zip(content: bytes) -> dict[date, dict[str, Decimal]]:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        name = next(n for n in z.namelist() if n.endswith('.csv'))
        return parse_ecb_csv(z.read(name).decode('utf-8'))


def usd_rates(per_eur: dict[str, Decimal], currencies: list[str]) -> dict[str, Decimal]:
    """One ECB day (units per EUR) → {currency: USD per 1 unit}. Skips a
    currency ECB did not quote that day; returns {} if USD itself is missing."""
    usd = per_eur.get('USD')
    if not usd:
        return {}
    out = {}
    for c in currencies:
        if c == 'EUR':
            out[c] = usd
        elif per_eur.get(c):
            out[c] = usd / per_eur[c]
    return out


def fetch(url: str, timeout: int = 30) -> bytes:
    import requests
    r = requests.get(url, timeout=timeout,
                     headers={'User-Agent': 'Infinitee-Pulse/1.0 (fx sync)'})
    r.raise_for_status()
    return r.content


# ── Lookup ────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Rate:
    rate: float            # USD per 1 unit of the currency
    as_of: date | None     # ECB publication date used (None for USD / pegs)
    source: str            # 'usd' | 'peg' | 'ecb'
    stale: bool = False    # as_of is more than STALE_AFTER_DAYS before the day


class RateBook:
    """All stored rates for a set of currencies over a window, answering
    `rate(currency, day)` without a query per call.

    A day uses the latest rate on or before it. A day earlier than every
    stored rate gets None — the caller reports that currency as unconverted
    rather than guessing."""

    LOOKBACK_DAYS = 14   # load this much before `start` so a window starting
                         # on a Monday/holiday still finds its carried rate

    def __init__(self, currencies, start: date, end: date):
        from apps.dashboard.models import DailyFXRate
        self._dates: dict[str, list[date]] = {}
        self._vals: dict[str, list[float]] = {}
        need = [c for c in set(currencies) if c != 'USD' and c not in PEGGED_PER_USD]
        if need:
            qs = (DailyFXRate.objects
                  .filter(currency__in=need,
                          date__gte=start - timedelta(days=self.LOOKBACK_DAYS),
                          date__lte=end)
                  .order_by('currency', 'date')
                  .values_list('currency', 'date', 'rate_to_usd'))
            for cur, d, r in qs:
                self._dates.setdefault(cur, []).append(d)
                self._vals.setdefault(cur, []).append(float(r))

    def rate(self, currency: str, day: date) -> Rate | None:
        if currency == 'USD':
            return Rate(1.0, None, 'usd')
        if currency in PEGGED_PER_USD:
            return Rate(float(1 / PEGGED_PER_USD[currency]), None, 'peg')
        ds = self._dates.get(currency)
        if not ds:
            return None
        i = bisect_right(ds, day) - 1
        if i < 0:
            return None
        as_of = ds[i]
        return Rate(self._vals[currency][i], as_of, 'ecb',
                    stale=(day - as_of).days > STALE_AFTER_DAYS)

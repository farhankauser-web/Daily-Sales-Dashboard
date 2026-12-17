"""
One filter for the whole Command Center: region + date window + comparison.

Region   'all' or one marketplace code. 'all' reports in USD (each day at that
         day's ECB rate); a single marketplace reports in its own currency.
Window   presets are anchored to the region's local "today". For 'all' that is
         the EARLIEST local today among the marketplaces, so "yesterday" is a
         complete day everywhere (UAE crosses midnight ~12h before the USA).
         Default preset is 'yesterday': the last complete day.
Compare  previous period of the same length, or the same dates last year
         (shifted 364 days so weekdays line up).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.core.markets import MARKETPLACES

PRESETS = ('yesterday', 'today', '7d', '30d', 'mtd', 'last_month', 'custom')
PRESET_LABELS = {'yesterday': 'Yesterday', 'today': 'Today', '7d': 'Last 7 days', '30d': 'Last 30 days',
                 'mtd': 'Month to date', 'last_month': 'Last month', 'custom': 'Custom'}
MAX_DAYS = 400
CURRENCY_SYMBOL = {'USD': '$', 'CAD': 'C$', 'GBP': '£', 'EUR': '€', 'AED': 'AED ', 'SAR': 'SAR ',
                   'SEK': 'SEK ', 'PLN': 'PLN '}


def regions_for(user) -> list[dict]:
    """Marketplaces the user may see that Pulse is configured for, in registry order."""
    from apps.dashboard.views import _allowed_marketplaces
    allowed = set(_allowed_marketplaces(user))
    out = []
    for code, (label, flag, cur, pool) in MARKETPLACES.items():
        if code in allowed and code in settings.AMAZON_MARKETPLACES:
            out.append({'code': code, 'label': label, 'short': code.upper() if code not in ('usa', 'ae', 'sa') else
                        {'usa': 'USA', 'ae': 'UAE', 'sa': 'KSA'}[code], 'flag': flag, 'currency': cur, 'pool': pool})
    return out


def local_today(mp: str) -> date:
    tz = settings.AMAZON_MARKETPLACES.get(mp, {}).get('timezone', settings.TIME_ZONE)
    return datetime.now(ZoneInfo(tz)).date()


def _window(preset: str, today: date, start: date | None, end: date | None):
    y = today - timedelta(days=1)
    if preset == 'today':
        return today, today
    if preset == '7d':
        return today - timedelta(days=7), y
    if preset == '30d':
        return today - timedelta(days=30), y
    if preset == 'mtd':
        s = today.replace(day=1)
        return s, max(s, y)
    if preset == 'last_month':
        e = today.replace(day=1) - timedelta(days=1)
        return e.replace(day=1), e
    if preset == 'custom' and start and end:
        end = min(end, today)
        if start <= end and (end - start).days < MAX_DAYS:
            return start, end
    return y, y


@dataclass
class Scope:
    region: str
    mps: list
    preset: str
    start: date
    end: date
    compare: str
    today: date
    usd: bool
    currency: str
    regions: list = field(default_factory=list)

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def prev(self) -> tuple[date, date]:
        return self.start - timedelta(days=self.days), self.start - timedelta(days=1)

    @property
    def ly(self) -> tuple[date, date]:
        return self.start - timedelta(days=364), self.end - timedelta(days=364)

    @property
    def cmp(self) -> tuple[date, date]:
        return self.ly if self.compare == 'ly' else self.prev

    @property
    def symbol(self) -> str:
        return CURRENCY_SYMBOL.get(self.currency, self.currency + ' ')

    @property
    def includes_today(self) -> bool:
        return self.end >= self.today

    def as_json(self) -> dict:
        p, l = self.prev, self.ly
        return {'region': self.region, 'marketplaces': self.mps, 'preset': self.preset,
                'preset_label': PRESET_LABELS.get(self.preset, ''),
                'start': self.start.isoformat(), 'end': self.end.isoformat(), 'days': self.days,
                'compare': self.compare, 'prev': [p[0].isoformat(), p[1].isoformat()],
                'ly': [l[0].isoformat(), l[1].isoformat()], 'today': self.today.isoformat(),
                'currency': self.currency, 'symbol': self.symbol, 'usd': self.usd,
                'includes_today': self.includes_today}


def _d(v):
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def parse(params, user) -> Scope:
    """Scope from request.GET (or a config dict). Unknown values fall back to defaults."""
    regions = regions_for(user)
    codes = [r['code'] for r in regions]
    region = params.get('region') or params.get('marketplace') or 'all'
    if region not in codes:
        region = 'all'
    mps = codes if region == 'all' else [region]
    preset = params.get('preset') or 'yesterday'
    if preset not in PRESETS:
        preset = 'yesterday'
    today = min((local_today(m) for m in mps), default=date.today())
    start, end = _window(preset, today, _d(params.get('start')), _d(params.get('end')))
    if preset == 'custom' and (start, end) == _window('yesterday', today, None, None) and not (
            _d(params.get('start')) and _d(params.get('end'))):
        preset = 'yesterday'
    compare = params.get('compare') if params.get('compare') in ('prev', 'ly') else 'prev'
    usd = region == 'all'
    currency = 'USD' if usd else MARKETPLACES[region][2]
    return Scope(region, mps, preset, start, end, compare, today, usd, currency, regions)

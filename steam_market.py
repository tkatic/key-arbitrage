"""Steam Community Market prices -- research only, deliberately not a sell
source for the scanner.

Two findings from live calls decided that, and both are worth knowing before
reading any number this module returns.

**Unusual market names carry no effect.** Steam's `market_hash_name` for an
Unusual is just "Unusual <item>". Searching TF2's market for "Isotope"
returns `total_count: 0`; searching "Unusual" returns 1,782 items, every one
of them named like "Unusual Big Elfin Deal -- $16.10". That $16.10 is the
cheapest listing of *any* effect on that hat, which for a hat whose effects
span two orders of magnitude tells you nothing about the one you care about.
So for Unusuals this is a floor across all effects, never a price for a
specific one. Treating it as an acquisition price would have manufactured
enormous fake profits on exactly the items the scanner looks at hardest.

For everything else -- Strange weapons, keys, Bill's Hat, non-Unusual
cosmetics -- the hash name is exact and the price is real.

**Steam funds are not money.** A sale on the market is charged 15% (10%
Steam, 5% game), and the proceeds land as Steam Wallet credit that cannot be
withdrawn. So a Steam price is not comparable, cash for cash, to a
mannco.store price, and "buy on Steam, sell for keys" isn't the same kind of
trade as the ones the scanner reports. Reported here as a reference point,
with the fee stated, rather than folded into a profit calculation.

Rate limit: strict and undocumented. A burst of five requests got HTTP 429
on every one; spaced ~15s apart they succeed. Hence the delay and the tiny
per-run cache below -- this is a research tool called a handful of times,
not something to loop over a watchlist with.
"""

import time
from dataclasses import dataclass
from typing import Optional

import requests

PRICE_URL = "https://steamcommunity.com/market/priceoverview/"
APP_ID = 440
CURRENCY_USD = 1

# Confirmed live: five back-to-back requests all returned 429; the same
# requests spaced out returned 200. Steam publishes no limit, so this is
# deliberately generous.
REQUEST_DELAY_SECONDS = 15.0
# Steam takes 10% + the game's 5% on every sale, and pays in wallet credit.
SALE_FEE_PERCENT = 15.0

_last_request_at = 0.0
_cache: dict = {}


@dataclass
class SteamQuote:
    market_name: str
    lowest_price: Optional[str]
    median_price: Optional[str]
    volume: Optional[str]
    effect_specific: bool

    def describe(self) -> str:
        if self.lowest_price is None:
            return f"not listed ({self.market_name})"
        parts = [f"{self.lowest_price} lowest"]
        if self.median_price:
            parts.append(f"{self.median_price} median")
        if self.volume:
            parts.append(f"{self.volume} sold/24h")
        note = "" if self.effect_specific else (
            "  -- ANY effect, not this one; a floor across all of them"
        )
        return f"{', '.join(parts)}  [{self.market_name}]{note}"


def market_hash_name(candidate) -> str:
    """Steam's name for this item.

    Unusuals lose the effect entirely, which is the whole caveat in this
    module's docstring -- "Isotope Scattergun" is "Unusual Scattergun" to
    Steam, indistinguishable from every other effect on the same weapon."""
    if candidate.is_unusual:
        return f"Unusual {candidate.base_item}"
    prefix = "" if candidate.craftable else "Non-Craftable "
    from qualities import QUALITY_ID_TO_PREFIX
    quality = QUALITY_ID_TO_PREFIX.get(candidate.quality_id, "")
    return f"{prefix}{quality} {candidate.base_item}".replace("  ", " ").strip()


def lookup(candidate, cfg=None) -> Optional[SteamQuote]:
    """Steam's price for this item, or None if the lookup failed.

    Failure is not an error worth propagating -- Steam rate-limits hard and
    this is a supplementary reference, so a miss just means one fewer line in
    the report."""
    global _last_request_at
    name = market_hash_name(candidate)
    if name in _cache:
        return _cache[name]

    wait = REQUEST_DELAY_SECONDS - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = requests.get(
            PRICE_URL,
            params={"appid": APP_ID, "currency": CURRENCY_USD, "market_hash_name": name},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=25,
        )
        _last_request_at = time.monotonic()
        if resp.status_code == 429:
            return None
        resp.raise_for_status()
        data = resp.json() or {}
    except (requests.RequestException, ValueError):
        _last_request_at = time.monotonic()
        return None

    if not data.get("success"):
        quote = SteamQuote(name, None, None, None, not candidate.is_unusual)
    else:
        quote = SteamQuote(
            market_name=name,
            lowest_price=data.get("lowest_price"),
            median_price=data.get("median_price"),
            volume=data.get("volume"),
            effect_specific=not candidate.is_unusual,
        )
    _cache[name] = quote
    return quote

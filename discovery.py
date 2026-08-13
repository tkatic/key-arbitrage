"""Builds the list of items to scan dynamically from backpack.tf's own
price schema, instead of a hardcoded watchlist.

"Common/liquid" isn't a field this data exposes directly (no listing-count
or trade-volume field in /IGetPrices/v4), so it's approximated with two
knobs:

  - a price band (WATCH_MIN_PRICE_KEYS / WATCH_MAX_PRICE_KEYS) -- excludes
    junk-tier items at the bottom and illiquid, rarely-traded high-end ones
    (e.g. most Unusual Team Captain effects run 60-11000+ keys) at the top.
  - recency of backpack.tf's own price update (WATCH_MAX_AGE_DAYS) -- items
    that trade often get repriced often; something whose price hasn't
    moved in months is a sign nobody's actively trading it.

Either limit is disabled by setting it to 0 (or, for the max price, leaving
it blank) -- see main.py's --max-price / --max-age-days for doing that for a
single run. Be aware of what that costs: these two filters are what keep the
pool in the low hundreds. Without them it's the entire priced universe,
which at one rate-limited request per item is measured in days, not minutes.

By default this covers every quality (not just Unusual) within the price
band -- set UNUSUAL_ONLY=true to restrict back to Unusual-quality items
only. HATS_ONLY=true additionally excludes taunts via a naming heuristic
(TF2/backpack.tf consistently prefixes taunt item names with "Taunt: ") --
this is not a true item-slot check (that would need Valve's full item
schema plus a localization pass, which turned out to be a lot of
machinery for a "no taunts" filter), but it's accurate in practice since
non-taunt, non-cosmetic items essentially never carry a tradable price at
these qualities.

This is a two-step process, kept as two separate functions:

  - discover_eligible(): everything that matches the price band / age /
    quality filters above -- the full candidate pool, uncapped. This is
    typically much larger than any one pass can scan (backpack.tf's rate
    limit is 6 requests/60s on the free tier -- see sources/backpacktf.py),
    so a single pass only ever scans a slice of it.
  - select_batch(): picks that pass's actual slice (size WATCH_MAX_ITEMS),
    preferring items this tool hasn't personally scanned recently (per
    scan_state.py, default cooldown RESCAN_COOLDOWN_HOURS) over ones it
    checked last pass. This is what makes repeated `--once` runs (and
    successive passes of the continuous poll loop) cover different items
    each time instead of re-scanning the same top-N slice forever -- the
    continuous loop, run long enough, works through the *entire* eligible
    pool this way rather than only the ones backpack.tf itself most
    recently repriced.
"""

import time
from typing import List, Optional

from scan_state import ScanState
from sources.bptf_prices import BackpackPrices, PriceCandidate


def discover_eligible(
    bptf_prices: BackpackPrices,
    key_price_in_metal: float,
    min_price_keys: float,
    max_price_keys: float,
    max_age_days: float,
    unusual_only: bool = False,
    hats_only: bool = False,
) -> List[PriceCandidate]:
    """Every candidate matching the price band / age / quality filters,
    uncapped, sorted by backpack.tf's own last_update (most recently
    repriced first) as a liquidity tiebreak within select_batch()."""
    candidates = bptf_prices.get_candidates(unusual_only=unusual_only)
    now = time.time()
    # Both limits are disabled by <= 0 rather than by a separate flag, so
    # "no ceiling" is expressible from .env and from main.py's --max-price /
    # --max-age-days overrides without a magic sentinel value.
    max_age_seconds = max_age_days * 86400 if max_age_days > 0 else None
    max_price_keys = max_price_keys if max_price_keys > 0 else float("inf")

    scored = []
    for c in candidates:
        if hats_only and _is_taunt(c):
            continue

        price_keys = candidate_value_keys(c, key_price_in_metal)
        if price_keys is None:
            continue
        if not (min_price_keys <= price_keys <= max_price_keys):
            continue
        if max_age_seconds is not None and c.last_update:
            if (now - c.last_update) > max_age_seconds:
                continue
        scored.append((c.last_update, c))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [c for _, c in scored]


def select_batch(
    eligible: List[PriceCandidate],
    scan_state: ScanState,
    max_items: int,
    rescan_cooldown_hours: float,
) -> tuple:
    """(batch, due_count). `due_count` is how many of `eligible` haven't been
    scanned within rescan_cooldown_hours -- batch is capped at max_items, so
    due_count can be larger than len(batch) when there's more due work than
    one pass can get through; the rest rolls over to the next pass. Items
    NOT counted in due_count were scanned recently and are genuinely on
    cooldown -- see module docstring."""
    now = time.time()
    cooldown_seconds = max(rescan_cooldown_hours, 0) * 3600

    due = [c for c in eligible if (now - scan_state.last_scanned(c.item_name)) >= cooldown_seconds]
    due.sort(key=lambda c: scan_state.last_scanned(c.item_name))
    return due[:max_items], len(due)


def _is_taunt(c: PriceCandidate) -> bool:
    return c.base_item.startswith("Taunt:")


def candidate_value_keys(c: PriceCandidate, key_price_in_metal: float) -> Optional[float]:
    """c.price_value converted to keys -- backpack.tf's own suggested/accepted
    value for this item, independent of any specific live listing."""
    return _to_keys(c.price_value, c.price_currency, key_price_in_metal)


def _to_keys(value: float, currency: str, key_price_in_metal: float) -> Optional[float]:
    if currency == "keys":
        return value
    if currency == "metal" and key_price_in_metal:
        return value / key_price_in_metal
    return None

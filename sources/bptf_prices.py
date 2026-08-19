"""backpack.tf's own community price schema -- used to dynamically discover
candidate items to scan, instead of a hardcoded watchlist.

GET /IGetPrices/v4 (found via api.backpack.tf/api/swagger.json, which is
served publicly and is more reliable than next.backpack.tf's JS-rendered
docs pages) returns backpack.tf's suggested prices for every priced item,
keyed by base item name -> quality -> tradable status -> craftable status ->
priceindex -> {value, currency, last_update, ...}. For Unusual quality (5),
priceindex is the particle effect ID; for everything else it's essentially
always "0" (other uses -- Strangifiers, Chemistry Sets -- are deliberately
skipped here, see get_candidates()). Cached globally server-side for 900
seconds, so fetching it once per pass is cheap and doesn't meaningfully add
to the 6-requests/60s classifieds rate limit.

Item names aren't handed to us directly:
  - Unusual (quality 5): only a numeric particle ID. classifieds/listings/
    snapshot's sku parameter needs the plain-text effect name (e.g.
    "Circling Peace Sign Team Captain") -- confirmed live that a structured
    "{defindex};5;u{particle_id}" sku returns zero listings for an item
    known to have 20+. effects.py maps particle ID -> name.
  - Every other quality: the base item name needs a quality-word prefix
    (e.g. "Strange Team Captain") except for Unique (the default, no
    prefix) -- see qualities.py.
"""

import time
from dataclasses import dataclass
from typing import List, Optional

import requests

import neterrors
from effects import PARTICLE_ID_TO_NAME
from qualities import QUALITY_ID_TO_PREFIX

BASE_URL = "https://api.backpack.tf/api"
UNUSUAL_QUALITY_ID = 5
# backpack.tf's own spelling, and a valid classifieds sku prefix -- see
# _resolve_item_name() for why craftability has to be part of the name.
NON_CRAFTABLE_PREFIX = "Non-Craftable "
PRICE_CACHE_TTL_SECONDS = 900  # matches backpack.tf's own server-side cache

# This one request gates the entire pass -- no schema means no watchlist,
# so a single dropped packet would otherwise cost a whole scan. Retried a
# few times before giving up, unlike the per-item requests in analyzer.py
# (where one failure only costs that item).
FETCH_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (5.0, 20.0)


class SchemaUnavailable(RuntimeError):
    """The price schema couldn't be fetched and no usable copy was cached.
    Carries a short human-readable reason (see neterrors.describe) rather
    than a raw urllib3 traceback -- callers print it directly."""


@dataclass
class PriceCandidate:
    item_name: str  # e.g. "Circling Peace Sign Team Captain" -- ready to use as a classifieds sku
    base_item: str
    quality_id: int
    is_unusual: bool
    price_value: float
    price_currency: str
    last_update: int
    craftable: bool = True
    # backpack.tf's own priceindex for this entry -- the particle id for
    # Unusuals, "0" otherwise. Kept because the price-history API keys on it
    # (see research.py); nothing in the scan loop uses it.
    priceindex: str = "0"


class BackpackPrices:
    def __init__(self, api_key: str, token: str = ""):
        self.api_key = api_key
        self.token = token
        self._session = requests.Session()
        self._cache = None
        self._cache_at = 0.0

    def _fetch(self) -> dict:
        now = time.monotonic()
        if self._cache is not None and (now - self._cache_at) < PRICE_CACHE_TTL_SECONDS:
            return self._cache

        # Confirmed live during development with key=<api_key> (matches the
        # documented apiKey security scheme). token is a fallback for
        # anyone who only set BPTF_TOKEN, not the verified path.
        params = {"key": self.api_key} if self.api_key else {"token": self.token}

        # Callers print an unterminated "fetching price schema..." line
        # before calling this, so the first thing said here has to close it
        # -- but only the first, or every later line gets a blank one above.
        pending_newline = ["\n"]

        def _report(message: str):
            print(f"{pending_newline[0]}  {message}")
            pending_newline[0] = ""

        resp = None
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                resp = self._session.get(f"{BASE_URL}/IGetPrices/v4", params=params, timeout=30)
                resp.raise_for_status()
                break
            except requests.RequestException as exc:
                reason = neterrors.describe(exc)
                last_attempt = attempt == FETCH_ATTEMPTS
                if not last_attempt and neterrors.is_transient(exc):
                    delay = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                    _report(f"[retry {attempt}/{FETCH_ATTEMPTS - 1}] {reason} -- retrying in {delay:.0f}s")
                    time.sleep(delay)
                    continue
                # An expired copy of a pricelist that backpack.tf itself only
                # refreshes every 900s is far better than no pass at all --
                # prices barely move in the minutes involved, and the
                # alternative is scanning nothing.
                if self._cache is not None:
                    age_minutes = (now - self._cache_at) / 60
                    _report(f"[warn] {reason} -- reusing the cached price schema from "
                            f"{age_minutes:.0f} min ago")
                    return self._cache
                if pending_newline[0]:
                    print()  # close the caller's "fetching..." line before the error
                raise SchemaUnavailable(reason) from exc

        data = resp.json()
        response = data.get("response", data)
        if not response.get("success"):
            raise RuntimeError(f"IGetPrices/v4 failed: {response.get('message')}")

        self._cache = response
        self._cache_at = now
        return response

    def get_candidates(self, unusual_only: bool = False) -> List[PriceCandidate]:
        """All priced candidates, or just Unusual-quality ones if
        unusual_only=True. Filtering by price band / age / hats-only
        happens downstream in discovery.py -- this just resolves every
        priced (quality, priceindex) entry to a queryable item name."""
        response = self._fetch()
        items = response.get("items", {})
        candidates: List[PriceCandidate] = []
        unknown_particle_ids = set()

        for base_item, doc in items.items():
            prices = doc.get("prices")
            for quality_id, unusual in _iter_pairs(prices):
                try:
                    quality_id = int(quality_id)
                except (TypeError, ValueError):
                    continue

                is_unusual = quality_id == UNUSUAL_QUALITY_ID
                if unusual_only and not is_unusual:
                    continue
                if not is_unusual and quality_id not in QUALITY_ID_TO_PREFIX:
                    continue  # unsupported quality (e.g. Decorated War Paint) -- see qualities.py

                tradable = unusual.get("Tradable") if isinstance(unusual, dict) else None
                if not tradable:
                    continue

                for craft_status in ("Craftable", "Non-Craftable"):
                    priceindex_dict = tradable.get(craft_status)
                    if not priceindex_dict:
                        continue
                    craftable = craft_status == "Craftable"

                    for priceindex_str, entry in _iter_pairs(priceindex_dict):
                        if not isinstance(entry, dict):
                            continue

                        item_name = _resolve_item_name(
                            base_item, quality_id, is_unusual, priceindex_str,
                            unknown_particle_ids, craftable,
                        )
                        if item_name is None:
                            continue

                        candidates.append(
                            PriceCandidate(
                                item_name=item_name,
                                base_item=base_item,
                                quality_id=quality_id,
                                is_unusual=is_unusual,
                                price_value=float(entry.get("value", 0) or 0),
                                price_currency=entry.get("currency", ""),
                                last_update=int(entry.get("last_update", 0) or 0),
                                craftable=craftable,
                                priceindex=str(priceindex_str),
                            )
                        )

        if unknown_particle_ids:
            print(
                f"[info] {len(unknown_particle_ids)} unusual effect(s) skipped -- "
                f"unknown particle id, not in effects.py: {sorted(unknown_particle_ids)}"
            )

        return candidates


def _resolve_item_name(
    base_item, quality_id, is_unusual, priceindex_str, unknown_particle_ids, craftable=True
) -> Optional[str]:
    """The classifieds sku for one (quality, craftability, priceindex) entry.

    Craftability has to be part of the name, not dropped: the schema prices
    the two separately and they are genuinely different markets. A live
    example that produced phantom profit before this existed -- the Kritz or
    Treat Canteen is 1.05 keys Craftable and 4 keys Non-Craftable, and both
    entries used to be emitted under the bare name "Kritz or Treat Canteen",
    so the non-craftable price got compared against craftable listings.
    Confirmed live that backpack.tf's classifieds endpoint accepts the
    "Non-Craftable <item>" sku and answers with only non-craftable listings
    (16 of them for that canteen, every one flagged flag_cannot_craft)."""
    if is_unusual:
        try:
            particle_id = int(priceindex_str)
        except (TypeError, ValueError):
            return None
        effect_name = PARTICLE_ID_TO_NAME.get(particle_id)
        if effect_name is None:
            unknown_particle_ids.add(particle_id)
            return None
        name = f"{effect_name} {base_item}"
    else:
        # Non-unusual: priceindex is only meaningful as "0" (a plain item at
        # this quality). Other values are Strangifier/Chemistry Set encodings
        # this project doesn't build names for -- skip rather than guess wrong.
        if priceindex_str not in ("0", 0):
            return None
        prefix = QUALITY_ID_TO_PREFIX.get(quality_id, "")
        name = f"{prefix} {base_item}".strip() if prefix else base_item

    return name if craftable else f"{NON_CRAFTABLE_PREFIX}{name}"


def _iter_pairs(container):
    """PHP (backpack.tf's backend) serializes an assoc array to a JSON
    array instead of an object when its keys are purely sequential
    integers starting at 0 -- confirmed live, e.g. a single "0" entry in a
    Craftable dict comes back as a 1-element JSON list instead of
    {"0": ...}. This iterates either shape uniformly (a list's original
    integer keys are its indices)."""
    if isinstance(container, dict):
        return container.items()
    if isinstance(container, list):
        return enumerate(container)
    return []

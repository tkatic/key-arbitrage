"""quicksell.store integration -- sell-side prices.

quicksell.store publishes no API and is behind Cloudflare: a plain
`requests` GET of any URL on the domain returns HTTP 403 and the "Just a
moment..." interstitial. The reference implementation for this site
(github.com/offish/tf2-arbitrage) works around that with Selenium driving a
real Firefox profile, then hands the resulting cookies to `requests`.

That turns out to be unnecessary. Cloudflare's check here is on the TLS/HTTP2
fingerprint, not on JavaScript execution -- `curl_cffi` with
`impersonate="chrome"` passes it outright, confirmed live: HTTP 200 and real
page content on the same URL that 403s under `requests`. So this stays a
plain HTTP integration with no browser, no driver, and no profile to keep
alive. If that ever stops working, a headless browser is the fallback, but
it isn't needed today.

The internal endpoint the site's own frontend uses (found via the reference
implementation above, confirmed live):

  POST https://quicksell.store/api/load_inventory
    {"side": "ours",            <- the site's own stock, i.e. what you can buy
     "filters": {"ours": {...}, "theirs": {...}},
     "loaded": {"ours": <offset>, "theirs": 0}}
    -> {"inv": [ {"name", "scrap", "price": [keys, ref], "effect",
                  "assetid", "data": {"baseName", "quality", ...}}, ... ],
        "currency": {...}}

  No authentication -- browsing the site's stock is public. Paginated in
  pages of 80 via `loaded.ours`. Pagination is offset-based over a live,
  changing inventory, which makes it unreliable in ways that cost real
  coverage -- see the slicing constants below for what that broke and how
  it's handled.

Two things make this cheap to consume:

  - `filters.ours.filter.price` takes a `{from, to}` band in keys, applied
    server-side. Without it, `sort: "l2h"` means 2,000 items of sub-0.15-key
    junk before anything interesting -- confirmed live. Filtering to the
    scanner's own price band instead returns relevant stock immediately.
  - `name` is already in backpack.tf's format, quality prefix and all
    ("Strange Mustachioed Mann", "Genuine Planeswalker Goggles",
    "Non-Craftable ..."), so unlike mannco.store there's no name to
    reconstruct -- see sources/mannco.py for how much work that isn't.

Prices come as `scrap` (integer) as well as a pre-split `price: [keys, ref]`.
The index stores refined metal, which is what quicksell actually quotes;
conversion to keys happens at lookup time against whatever key price the
current run resolved (see keyprices.py). Sanity check from live data: an
item listed at `price: [1, 0]` came back as 571 scrap, i.e. 63.4 ref to the
key -- matching the live market rate.

Keys themselves are currency here rather than stock and never appear in the
inventory at all; they have their own endpoint -- see get_key_offer().
"""

import json
import os
import time
from typing import Optional

from .base import KeyOffer, SellPriceSource, SellQuote

BASE_URL = "https://quicksell.store"
API_URL = f"{BASE_URL}/api"
CACHE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "quicksell_cache.json")
CACHE_VERSION = 2  # v1 stored keys, not ref -- see build_index()

PAGE_SIZE = 80
# Politeness between pages. This is an undocumented internal endpoint with
# no published limit, so it gets a deliberate gap rather than a flood.
PAGE_DELAY_SECONDS = 0.5
PRICE_REFRESH_SECONDS = 3600.0
SCRAP_PER_REF = 9

# The walk is split into price slices rather than run as one offset march
# from 0 to the ceiling. Two live findings forced this:
#
#   1. The inventory changes under the walk. Paging through it takes minutes,
#      stock sells and arrives meanwhile, and offset-based pagination has no
#      defence against that -- measured directly: page 9 of a plain walk came
#      back with 29 of its 80 items already seen on earlier pages. Drift like
#      that shifts everything after it.
#   2. Sorted low-to-high, the interesting stock is *last*. The 0-27 key band
#      is ~20,900 items and the bottom ~6,400 of them are crates and cases,
#      so a walk that stops early loses exactly the Unusuals the scanner is
#      looking for -- and it was stopping early, because a short page was
#      treated as end-of-list when churn can produce one mid-walk. Rebuilt
#      indexes came out at 20,949 listings, then 13,440, then 5,291, the last
#      two containing no Unusuals whatsoever. That is the whole reason
#      quicksell.store started answering "no quote" for most of the pool.
#
# Slicing bounds the damage: each slice is short enough that little churns
# during it, and every price range gets visited regardless of how big the
# ranges below it are. A slice that hits its page cap is halved and retried,
# so a dense range subdivides itself instead of silently truncating.
SLICE_KEYS = 1.0
MIN_SLICE_KEYS = 0.125
MAX_PAGES_PER_SLICE = 60
MAX_SUBDIVIDE_DEPTH = 4


def _empty_filter(**overrides) -> dict:
    f = {
        "name": "",
        "class": [],
        "quality": [],
        "type": [],
        "effect": [],
        "price": {"from": {"keys": 0, "ref": 0}, "to": {"keys": 0, "ref": 0}},
    }
    f.update(overrides)
    return f


def _bptf_name(entry: dict) -> Optional[str]:
    """quicksell's display name, which is already backpack.tf's sku format.

    The one thing it doesn't always carry is the Unusual effect, which
    arrives in its own `effect` field the way mannco.store does it -- so
    that gets folded in, matching how discovery.py names Unusuals
    ("<effect> <base item>")."""
    name = (entry.get("name") or "").strip()
    if not name:
        return None
    effect = (entry.get("effect") or "").strip()
    if effect and not name.startswith(effect):
        return f"{effect} {name}"
    return name


def build_index(items: list) -> dict:
    """{item name: [cheapest_price_ref, url]} from raw load_inventory rows.

    Stored in refined metal, which is what quicksell actually quotes, rather
    than pre-converted to keys. Keys are a moving target -- the key price is
    resolved live per run (see keyprices.py) -- and baking it into a cached
    index would either freeze a stale rate into every price or force a
    ten-minute rebuild every time the rate moved.

    Cheapest per name, for the same reason mannco.store's index does it: the
    site stocks multiple copies of an item at different prices, and the only
    one that answers "what would this cost me" is the lowest."""
    index: dict = {}

    for entry in items:
        if not isinstance(entry, dict):
            continue
        name = _bptf_name(entry)
        if not name:
            continue
        try:
            scrap = float(entry.get("scrap"))
        except (TypeError, ValueError):
            continue
        if scrap <= 0:
            continue

        price_ref = scrap / SCRAP_PER_REF
        existing = index.get(name)
        if existing is None or price_ref < existing[0]:
            # No per-item permalink is exposed by this endpoint -- the site
            # is a single-page inventory browser -- so this points at the
            # search for the item rather than inventing a URL shape.
            index[name] = [price_ref, f"{BASE_URL}/?search={name.replace(' ', '+')}"]
    return index


class QuicksellStore(SellPriceSource):
    name = "quicksell.store"

    def __init__(
        self,
        key_price_in_metal: float,
        min_price_keys: float = 0.0,
        max_price_keys: float = 0.0,
        cache_path: str = CACHE_PATH,
        refresh_seconds: float = PRICE_REFRESH_SECONDS,
    ):
        self.key_price_in_metal = key_price_in_metal
        # Server-side price band, in keys. Matching it to the scanner's own
        # budget keeps the walk short -- see module docstring.
        self.min_price_keys = min_price_keys
        self.max_price_keys = max_price_keys
        self.cache_path = cache_path
        self.refresh_seconds = refresh_seconds
        self._index: Optional[dict] = None
        self._index_at: float = 0.0
        self._blocked_until: float = 0.0
        self._stale_warned = False
        self._load_cache()

    def _load_cache(self):
        if not os.path.exists(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return
        if data.get("cache_version") != CACHE_VERSION:
            return
        self._index = data.get("index")
        self._index_at = data.get("index_at", 0.0)
        self._blocked_until = data.get("blocked_until", 0.0)

    def _save_cache(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = f"{self.cache_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cache_version": CACHE_VERSION,
                    "index": self._index,
                    "index_at": self._index_at,
                    "blocked_until": self._blocked_until,
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
        os.replace(tmp, self.cache_path)

    def _payload(self, loaded: int, lo: float, hi: float) -> dict:
        band = {"from": {"keys": lo, "ref": 0}, "to": {"keys": hi, "ref": 0}}
        return {
            "side": "ours",
            "filters": {
                "ours": {"classies": False, "filter": _empty_filter(price=band), "sort": "l2h"},
                "theirs": {"filter": _empty_filter(showNoPrice=False), "sort": "l2h"},
            },
            "loaded": {"ours": loaded, "theirs": 0},
        }

    def _fetch_inventory(self) -> list:
        # Imported here rather than at module scope so the rest of the
        # project still runs if curl_cffi isn't installed -- this is the
        # only source that needs it, and main.py skips the source entirely
        # when the import fails.
        from curl_cffi import requests as cr

        session = cr.Session(impersonate="chrome")
        # Cloudflare hands out a clearance cookie on the first ordinary page
        # load; the API calls then ride on the same session.
        session.get(f"{BASE_URL}/", timeout=30)
        headers = {"Origin": BASE_URL, "Referer": f"{BASE_URL}/"}

        ceiling = self.max_price_keys if self.max_price_keys > 0 else self.min_price_keys + 100
        print(f"\n  [quicksell.store] refreshing price list "
              f"({self.min_price_keys:.0f}-{ceiling:.0f} keys, a few minutes)...",
              end="", flush=True)

        items: list = []
        seen: set = set()
        truncated: list = []

        lo = self.min_price_keys
        while lo < ceiling:
            hi = min(lo + SLICE_KEYS, ceiling)
            self._fetch_slice(session, headers, lo, hi, items, seen, truncated, depth=0)
            print(f" {len(items)}...", end="", flush=True)
            lo = hi

        print(f" {len(items)} listing(s)")
        if truncated:
            # Named explicitly: a truncated slice is a hole in the middle of
            # the price range, not a clean cut at the top, so it's worth
            # knowing which range is under-covered.
            ranges = ", ".join(f"{a:.2f}-{b:.2f}" for a, b in truncated[:5])
            print(f"  [quicksell.store] {len(truncated)} price slice(s) hit the page cap and may "
                  f"be incomplete: {ranges} keys")
        return items

    def _fetch_slice(self, session, headers, lo, hi, items, seen, truncated, depth):
        """Page through one price slice, appending unseen rows to `items`.

        Ends only on an *empty* page. A short page is explicitly not treated
        as the end: live inventory churn produces those mid-walk, and
        stopping on one is what truncated whole indexes (see the slicing
        comment above). Dedupes on assetid, since the same churn makes rows
        reappear at shifted offsets."""
        loaded = 0
        for page in range(MAX_PAGES_PER_SLICE):
            resp = session.post(
                f"{API_URL}/load_inventory",
                json=self._payload(loaded, lo, hi),
                headers=headers,
                timeout=40,
            )
            resp.raise_for_status()
            batch = (resp.json() or {}).get("inv") or []
            if not batch:
                return
            for row in batch:
                asset_id = row.get("assetid")
                if asset_id is not None and asset_id in seen:
                    continue
                if asset_id is not None:
                    seen.add(asset_id)
                items.append(row)
            loaded += len(batch)
            time.sleep(PAGE_DELAY_SECONDS)

        # Ran out of pages with stock still unread. Halving the slice makes
        # each half's offsets start from zero again, which is the only way
        # to reach past the cap.
        if depth < MAX_SUBDIVIDE_DEPTH and (hi - lo) > MIN_SLICE_KEYS:
            mid = (lo + hi) / 2
            self._fetch_slice(session, headers, lo, mid, items, seen, truncated, depth + 1)
            self._fetch_slice(session, headers, mid, hi, items, seen, truncated, depth + 1)
        else:
            truncated.append((lo, hi))

    def _get_index(self, may_wait: bool = False) -> dict:
        now = time.time()
        if self._index is not None and (now - self._index_at) < self.refresh_seconds:
            return self._index
        if now < self._blocked_until:
            return self._serve_stale("refresh on cooldown")

        try:
            index = build_index(self._fetch_inventory())
        except Exception as exc:
            # Same reasoning as sources/mannco.py: a price list already in
            # hand beats no prices at all, and one failed refresh shouldn't
            # be retried once per item for the rest of the pass.
            self._blocked_until = time.time() + 300.0
            return self._serve_stale(f"refresh failed ({exc})")

        self._index = index
        self._index_at = time.time()
        self._blocked_until = 0.0
        self._stale_warned = False
        self._save_cache()
        return self._index

    def _serve_stale(self, reason: str) -> dict:
        if self._stale_warned:
            return self._index or {}
        self._stale_warned = True
        if self._index is None:
            print(f"\n  [quicksell.store] {reason} -- and nothing is cached yet, so this pass "
                  f"has no quicksell prices", flush=True)
            return {}
        age_min = (time.time() - self._index_at) / 60
        print(f"\n  [quicksell.store] {reason} -- continuing with the cached price list "
              f"({age_min:.0f} min old)", flush=True)
        return self._index

    def get_key_offer(self) -> Optional[KeyOffer]:
        """Keys are currency here, not stock -- they never appear in
        /api/load_inventory, so a name lookup finds nothing. They have their
        own endpoint instead (confirmed live):

            GET /api/keys
            -> {"sellPrice": 66.11, "buyPrice": 63.44, "stock": 13, "refStock": 27}

        `sellPrice` is the side that matters here: what quicksell charges to
        sell you one, in refined. (`buyPrice` is what they'd pay you for
        one -- the spread between them is how the site earns.)"""
        from curl_cffi import requests as cr

        session = cr.Session(impersonate="chrome")
        session.get(f"{BASE_URL}/", timeout=30)
        resp = session.get(
            f"{API_URL}/keys", headers={"Referer": f"{BASE_URL}/keys"}, timeout=25
        )
        resp.raise_for_status()
        data = resp.json() or {}
        sell_price = data.get("sellPrice")
        if sell_price is None:
            return None
        stock = data.get("stock")
        return KeyOffer(
            price_ref=float(sell_price),
            stock=int(stock) if stock is not None else None,
            url=f"{BASE_URL}/keys",
        )

    def get_cached_price_count(self) -> int:
        return len(self._get_index())

    def stocked_names(self) -> list:
        """Every name in the cached inventory index -- see
        SellPriceSource.stocked_names. Bounded by the price band the index
        was built with (WATCH_MIN/MAX_PRICE_KEYS), so anything above your
        budget was never walked and won't appear here."""
        return sorted(self._get_index().keys())

    def get_sell_price(self, item_name: str, may_wait: bool = False) -> Optional[SellQuote]:
        entry = self._get_index(may_wait=may_wait).get(item_name)
        if not entry:
            return None
        price_ref, url = entry[0], entry[1]
        if self.key_price_in_metal <= 0:
            return None
        return SellQuote(
            source_name=self.name,
            item_name=item_name,
            # quicksell prices in metal, not USD -- reported in keys
            # directly so nothing round-trips through a dollar figure that
            # was never quoted. price_usd is filled in for any consumer
            # that still wants one.
            price_keys=price_ref / self.key_price_in_metal,
            price_usd=0.0,
            url=url,
        )

"""backpack.tf integration -- buy order data.

The old v1 API on backpack.tf/api is deprecated and rate-limited (this is
why it stopped working). The current API lives on a separate host,
api.backpack.tf -- confirmed live (returns 401 without auth rather than
failing to connect) and matches the base URL used by the current official
Python wrapper (github.com/offish/backpack-tf), which is the most reliable
first-hand source found during research since next.backpack.tf/developer's
docs page itself is JS-rendered and blocked an unauthenticated fetch.
Generate API key/token at https://next.backpack.tf/developer.

  GET https://api.backpack.tf/api/classifieds/listings/snapshot
      ?sku={item name}&appid=440&token={token}
  currencies look like {"metal": 10, "keys": 11}
  intent: 0 = Buy, 1 = Sell (per backpack.tf forum docs for this endpoint)

Verify this against a live response with `python main.py --test-sources`
before trusting it -- if intent turns out inverted or fields differ, this
is the only place that needs to change.

Rate limit: confirmed first-hand (not a guess) from a live 429 response
body: {"maxWindowRequests": 6, "windowSeconds": 60, "limits": {"default": 6,
"premium": 60}}. Default API keys get 6 requests/60s; backpack.tf Premium
raises that to 60/60s. The earlier default here (a 2s delay, allowing up to
30 req/60s) was wrong and caused 429s -- fixed to 10.5s (safely under 6/60s)
by default; override with BPTF_REQUEST_DELAY_SECONDS (~1.05s is safe under
Premium's 60/60s) once/if you upgrade.

Since buy orders and sell listings for an item come from the same snapshot
response, get_orders()/get_best_orders() below fetch it once and split it
client-side, instead of hitting the endpoint twice per item -- that halves
request usage against this limit.
"""

import time
from dataclasses import dataclass
from typing import List, Optional

import requests

from conditions import is_conditional

BASE_URL = "https://api.backpack.tf/api"
KEY_ITEM_NAME = "Mann Co. Supply Crate Key"


@dataclass
class BuyOrder:
    item_name: str
    keys: float
    metal: float
    steamid: str
    listed_at: Optional[int]
    details: str = ""

    def total_in_keys(self, key_price_in_metal: float) -> float:
        metal_as_keys = (self.metal / key_price_in_metal) if key_price_in_metal else 0.0
        return self.keys + metal_as_keys

    @property
    def is_conditional(self) -> bool:
        """True if this buy order's own listing text suggests it only pays
        this price for a special variant (parts/spells/killstreak/etc.),
        not a plain tradable copy -- see conditions.py."""
        return is_conditional(self.details)


@dataclass
class SellOrder:
    item_name: str
    keys: float
    metal: float
    steamid: str
    listed_at: Optional[int]
    details: str = ""

    def total_in_keys(self, key_price_in_metal: float) -> float:
        metal_as_keys = (self.metal / key_price_in_metal) if key_price_in_metal else 0.0
        return self.keys + metal_as_keys


class BackpackTF:
    def __init__(self, api_key: str, token: str, request_delay_seconds: float = 10.5):
        self.api_key = api_key
        self.token = token
        self.request_delay_seconds = request_delay_seconds
        self._last_request_at = 0.0
        self._session = requests.Session()

    def _throttle(self):
        elapsed = time.monotonic() - self._last_request_at
        wait = self.request_delay_seconds - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def throttle(self):
        """Spend this client's next request slot without making a request.

        For callers that hit api.backpack.tf directly rather than through
        this class -- research.py's price-history fetch is the one -- since
        the 6/60s limit is per key, not per endpoint. One variant researched
        costs a snapshot *and* a history call, so a family sweep that only
        paced the snapshots would still 429."""
        self._throttle()

    def get_listings_snapshot(self, item_name: str, appid: int = 440) -> dict:
        self._throttle()
        params = {"sku": item_name, "appid": appid}
        if self.token:
            params["token"] = self.token
        elif self.api_key:
            params["key"] = self.api_key
        resp = self._session.get(
            f"{BASE_URL}/classifieds/listings/snapshot", params=params, timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def get_orders(self, item_name: str, appid: int = 440, craftable: Optional[bool] = None) -> tuple:
        """One snapshot fetch, split client-side into (buy_orders, sell_orders)
        -- use this instead of get_buy_orders()+get_sell_orders() together,
        which would fetch the same snapshot twice.

        `craftable`, when given, drops listings for the other craftability.
        The sku already selects it (a "Non-Craftable <item>" sku answers
        with only non-craftable listings -- confirmed live), so this is a
        second line of defence rather than the primary filter: mixing the
        two is exactly how phantom profit appears, since backpack.tf prices
        them separately and they can differ by 4x (see
        sources/bptf_prices.py's _resolve_item_name)."""
        data = self.get_listings_snapshot(item_name, appid=appid)
        buy_orders: List[BuyOrder] = []
        sell_orders: List[SellOrder] = []
        for listing in data.get("listings", []):
            if craftable is not None and _listing_craftable(listing) != craftable:
                continue
            currencies = listing.get("currencies", {}) or {}
            steamid = listing.get("steamid") or (listing.get("user") or {}).get("id64", "")
            listed_at = listing.get("listedAt") or listing.get("bump")
            details = listing.get("details", "") or ""
            keys = float(currencies.get("keys", 0) or 0)
            metal = float(currencies.get("metal", 0) or 0)
            if _is_buy_listing(listing):
                buy_orders.append(
                    BuyOrder(
                        item_name=item_name, keys=keys, metal=metal, steamid=steamid,
                        listed_at=listed_at, details=details,
                    )
                )
            else:
                sell_orders.append(
                    SellOrder(
                        item_name=item_name, keys=keys, metal=metal, steamid=steamid,
                        listed_at=listed_at, details=details,
                    )
                )
        return buy_orders, sell_orders

    def get_buy_orders(self, item_name: str, appid: int = 440) -> List[BuyOrder]:
        buy_orders, _ = self.get_orders(item_name, appid=appid)
        return buy_orders

    def get_sell_orders(self, item_name: str, appid: int = 440) -> List[SellOrder]:
        _, sell_orders = self.get_orders(item_name, appid=appid)
        return sell_orders

    def get_best_orders(
        self, item_name: str, key_price_in_metal: float, appid: int = 440,
        craftable: Optional[bool] = None,
    ) -> tuple:
        """(best_buy_order, best_sell_order, conditional_orders) from a
        single snapshot fetch -- the sell order is what you'd pay to
        instantly buy this item on backpack.tf itself: same currency, no
        external site, no fees, P2P.

        Buy orders whose own listing text reads as conditional (only pays
        that price for an item with Strange Parts/a Spell/a specific
        Killstreak tier attached, etc. -- see conditions.py) are excluded
        before picking the highest one, since a plain item bought from a
        cheap sell listing wouldn't satisfy them. The excluded orders are
        returned rather than just counted: the detection is a keyword
        heuristic and some of these requirements are ones you could actually
        meet, so they're worth logging for review -- which needs the listing
        text, not a tally.

        `craftable` is passed through to get_orders() -- see there."""
        buy_orders, sell_orders = self.get_orders(item_name, appid=appid, craftable=craftable)
        clean_buy_orders = [o for o in buy_orders if not o.is_conditional]
        skipped = [o for o in buy_orders if o.is_conditional]
        best_buy = (
            max(clean_buy_orders, key=lambda o: o.total_in_keys(key_price_in_metal))
            if clean_buy_orders else None
        )
        best_sell = min(sell_orders, key=lambda o: o.total_in_keys(key_price_in_metal)) if sell_orders else None
        return best_buy, best_sell, skipped

    def get_best_buy_order(
        self, item_name: str, key_price_in_metal: float, appid: int = 440
    ) -> Optional[BuyOrder]:
        best_buy, _, _ = self.get_best_orders(item_name, key_price_in_metal, appid=appid)
        return best_buy

    def get_best_sell_order(
        self, item_name: str, key_price_in_metal: float, appid: int = 440
    ) -> Optional[SellOrder]:
        _, best_sell, _ = self.get_best_orders(item_name, key_price_in_metal, appid=appid)
        return best_sell

    def get_key_price_in_metal(self) -> float:
        """Cheapest active sell listing for a key, priced in pure refined metal."""
        data = self.get_listings_snapshot(KEY_ITEM_NAME)
        sell_prices_metal = []
        for listing in data.get("listings", []):
            if _is_buy_listing(listing):
                continue
            currencies = listing.get("currencies", {}) or {}
            metal = float(currencies.get("metal", 0) or 0)
            if metal > 0 and not currencies.get("keys"):
                sell_prices_metal.append(metal)
        if not sell_prices_metal:
            raise RuntimeError(
                "Could not determine key price in metal from backpack.tf listings; "
                "inspect a raw snapshot via --test-sources."
            )
        return min(sell_prices_metal)


def _listing_craftable(listing: dict) -> bool:
    """Craftability of the item in a listing, from the `flag_cannot_craft`
    field confirmed present on live snapshot responses. Absent means
    craftable -- that's TF2's default and how backpack.tf represents it
    (the flag only appears to mark the exception)."""
    item = listing.get("item") or {}
    return not item.get("flag_cannot_craft", False)


def _is_buy_listing(listing: dict) -> bool:
    intent = listing.get("intent")
    if isinstance(intent, str):
        return intent.lower() == "buy"
    return intent == 0

"""Shared interfaces for price sources.

Add a new sell-side marketplace (a "quicksell bot" site, another listing
site, etc.) by subclassing SellPriceSource and implementing get_sell_price.
The analyzer only depends on this interface, not on any specific site.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class SellQuote:
    source_name: str
    item_name: str
    price_usd: float
    url: str = ""
    # Set instead of price_usd by sources that quote in keys/metal rather
    # than dollars (quicksell.store does; mannco.store doesn't). The
    # analyzer prefers it when present, so a metal-denominated price never
    # round-trips through a USD figure nobody actually quoted.
    price_keys: Optional[float] = None
    # Checkout fees ALREADY INCLUDED in the price above -- carried only so
    # callers can say so rather than recompute it. A listed price isn't what
    # you pay: mannco.store adds ~14% at checkout, which is the difference
    # between a deal and a loss on a thin margin.
    fee_percent: float = 0.0
    fee_flat_usd: float = 0.0


@dataclass
class KeyOffer:
    """What a source charges for a Mann Co. Supply Crate Key right now.

    Separate from SellQuote because several sites treat keys as *currency*
    rather than as an inventory item -- quicksell.store prices them on a
    dedicated endpoint and they never appear in its item list at all, so
    looking a key up by name there returns nothing. `stock` is part of the
    answer: a price with nothing behind it isn't a place you can actually
    buy a key today."""

    price_ref: Optional[float] = None
    price_usd: Optional[float] = None
    stock: Optional[int] = None
    url: str = ""
    # As on SellQuote: already included in the prices above.
    fee_percent: float = 0.0
    fee_flat_usd: float = 0.0


class SellPriceSource(ABC):
    """A site where you could instantly/quickly sell an item for USD."""

    name: str = "unknown"

    def get_key_offer(self) -> Optional[KeyOffer]:
        """Key price from a dedicated currency endpoint, if this source has
        one. Default None means "no special handling" -- keyprices.py then
        falls back to an ordinary get_sell_price() lookup for the key, which
        is right for sources that stock keys as normal items."""
        return None

    def stocked_names(self) -> List[str]:
        """Every item name this source can currently quote, or [] if it can't
        enumerate its stock.

        Lookup is not enough for research's family sweep, which has to
        *discover* names rather than check one: backpack.tf's community
        schema prices no Unusual weapons at all, so the only evidence that
        "Isotope Bomber Soul Scattergun (Field-Tested)" exists as a distinct,
        differently-priced thing is that a store has one sitting in stock.

        Implementations must answer from whatever is already cached and must
        never trigger a refresh -- the caller is a person waiting at a
        prompt, and quicksell's rebuild alone takes about nine minutes."""
        return []

    @abstractmethod
    def get_sell_price(self, item_name: str, may_wait: bool = False) -> Optional[SellQuote]:
        """Best available instant/quick sell price in USD, or None.

        may_wait=True means the caller would rather block than go without an
        answer -- a source that has to sit out a server-side rate limit is
        allowed to sleep through it instead of returning None. The analyzer
        sets this per item: False when backpack.tf's own listings already
        make the item a deal (the extra quote can't change the outcome, so
        waiting for it would be wasted time), True otherwise, since then a
        missing quote is the difference between finding a deal and silently
        skipping one. Sources that can always answer immediately can ignore
        this."""
        raise NotImplementedError

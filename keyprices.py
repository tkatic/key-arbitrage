"""Where a Mann Co. Supply Crate Key is cheapest to buy right now.

Keys are this project's unit of account -- every price, budget and profit
figure is denominated in them -- so "what does a key actually cost today,
and where" is worth answering directly rather than leaving as the fixed
KEY_PRICE_REF guess in .env. Printed at the start of a pass and again at
the end (including when a pass is cancelled early), since a long scan can
easily outlive the prices it started with.

Quotes arrive in two different currencies and only become comparable after
converting both to USD:

  - backpack.tf and quicksell.store price keys in refined metal, paid by
    in-game trade.
  - mannco.store prices them in dollars.

The metal ones go through REF_PRICE_USD, so a bad value there tilts the
comparison -- which is exactly why the configured rate is printed alongside
the live quotes, as a visible check on it.

Fees are configured, never assumed. Researched rather than guessed: the
"5%" widely quoted for mannco.store is a *seller* fee, and its withdrawal
fees (PayPal 2.75% + $0.50, etc.) apply to cashing out, not to buying. No
buy-side fee is documented for any of these sources, so both knobs default
to 0 and whatever you set is stated in the output rather than folded in
silently. Set KEY_CASH_FEE_PERCENT to whatever your card or payment
processor actually adds if you want that reflected.
"""

from dataclasses import dataclass, replace
from typing import List, Optional

import display
import neterrors

KEY_ITEM_NAME = "Mann Co. Supply Crate Key"

TRADE_PAYMENT = "in-game trade"
CASH_PAYMENT = "cash"


def resolve_live_rates(cfg, quotes: List["KeyQuote"]):
    """cfg with key_price_ref and ref_price_usd replaced by live values.

    These two numbers used to be hand-entered in .env and they underpin
    everything: key_price_ref converts every metal price in the project into
    keys, so a stale value silently skews every profit figure in a run, and
    it does go stale -- a configured 64.11 was already 7.5% off the market
    when this was written.

    Both are derived from quotes already gathered, so this costs no extra
    requests:

      - key_price_ref: the cheapest live metal price for a key, i.e. what a
        key actually costs right now.
      - ref_price_usd: implied by a cash quote for a key against that metal
        price (a key costs $X and Y refined, so one refined is $X/Y). This
        is the only bridge between the two currencies -- nothing here
        publishes a metal-to-dollar rate directly. Deliberately taken
        *before* checkout fees: what metal is worth in dollars is a property
        of the market, not of one store's payment processor. Using the
        fee-inclusive price would inflate the value of every metal-priced
        item in the run by that store's fee.

    Whatever can't be derived keeps its configured value, so a source being
    down degrades to the old behaviour rather than zeroing out the maths."""
    metal_quotes = [q for q in quotes if q.price_ref and q.price_ref > 0]
    cash_quotes = [q for q in quotes if q.payment == CASH_PAYMENT and q.price_usd > 0]

    updates = {}
    live_ref = min(q.price_ref for q in metal_quotes) if metal_quotes else None
    if live_ref:
        updates["key_price_ref"] = live_ref
        if cash_quotes:
            # Cheapest cash price for a key, against the cheapest metal
            # price for the same key -- pre-fee on the cash side, see above.
            updates["ref_price_usd"] = min(
                q.price_usd_before_fee for q in cash_quotes
            ) / live_ref

    return replace(cfg, **updates) if updates else cfg


def reprice(quotes: List["KeyQuote"], cfg) -> List["KeyQuote"]:
    """Recompute the USD figure for metal-quoted sources against a resolved
    ref_price_usd, and re-sort. Needed because rates are derived *from* the
    quotes, so the USD values computed while gathering them used the old
    rate."""
    for q in quotes:
        if q.price_ref is not None:
            q.price_usd = _with_fee(q.price_ref * cfg.ref_price_usd, q.fee_percent)
    quotes.sort(key=lambda q: q.price_usd)
    return quotes


def print_live_rates(cfg, resolved, source_note: str = ""):
    ref_changed = abs(resolved.key_price_ref - cfg.key_price_ref) > 1e-9
    usd_changed = abs(resolved.ref_price_usd - cfg.ref_price_usd) > 1e-12
    display.line(
        "key price (live)",
        f"{resolved.key_price_ref:.2f} ref / ${resolved.key_price_usd:.2f}"
        + (f"   [.env said {cfg.key_price_ref:.2f} ref]" if ref_changed else "")
        + (f"   [ref/usd now ${resolved.ref_price_usd:.4f}]" if usd_changed else "")
        + (f"  {source_note}" if source_note else ""),
    )


@dataclass
class KeyQuote:
    source: str
    price_usd: float           # per key, fee included -- the comparable number
    price_ref: Optional[float]  # per key, when the source quotes in metal
    fee_percent: float
    payment: str
    url: str = ""
    stock: Optional[int] = None  # None = source doesn't report it
    fee_flat_usd: float = 0.0    # per-transaction, so per-key cost depends on quantity
    listed_usd: Optional[float] = None  # pre-fee, when the source charges fees

    @property
    def price_usd_before_fee(self) -> float:
        if self.listed_usd is not None:
            return self.listed_usd
        net = self.price_usd - self.fee_flat_usd
        return net / (1 + self.fee_percent / 100) if self.fee_percent else net

    def price_usd_at_quantity(self, quantity: int) -> float:
        """Per-key cost when buying `quantity` in one transaction. Only
        differs from price_usd when a flat per-transaction fee is involved,
        which it is on mannco.store -- a single key carries the whole $0.53,
        ten keys carry a tenth of it each."""
        listed = self.price_usd_before_fee
        total = listed * quantity * (1 + self.fee_percent / 100) + self.fee_flat_usd
        return total / max(quantity, 1)


def _with_fee(price_usd: float, fee_percent: float) -> float:
    return price_usd * (1 + fee_percent / 100)


def gather_key_quotes(cfg, bptf, sell_sources) -> List[KeyQuote]:
    """Live key prices from every configured source, cheapest first.

    Costs one backpack.tf request; the other sources answer from their
    already-cached price lists. Any source that fails is left out rather
    than failing the whole comparison -- a missing row is obvious in the
    output, and this is informational, not part of deal detection."""
    quotes: List[KeyQuote] = []

    try:
        key_ref = bptf.get_key_price_in_metal()
        if key_ref > 0:
            quotes.append(
                KeyQuote(
                    source="backpack.tf",
                    price_usd=_with_fee(key_ref * cfg.ref_price_usd, cfg.key_trade_fee_percent),
                    price_ref=key_ref,
                    fee_percent=cfg.key_trade_fee_percent,
                    payment=TRADE_PAYMENT,
                    url="https://backpack.tf/classifieds?item=Mann%20Co.%20Supply%20Crate%20Key",
                )
            )
    except Exception as exc:
        print(f"  [warn] no key price from backpack.tf -- {neterrors.describe(exc)}")

    for source in sell_sources:
        # A source that prices keys as currency rather than as stock gets
        # asked on its own terms first -- see SellPriceSource.get_key_offer.
        try:
            offer = source.get_key_offer()
        except Exception as exc:
            print(f"  [warn] no key price from {source.name} -- {neterrors.describe(exc)}")
            continue

        if offer is not None:
            price_ref = offer.price_ref
            if price_ref is not None:
                price_usd = price_ref * cfg.ref_price_usd
                fee = cfg.key_trade_fee_percent
                payment = TRADE_PAYMENT
            elif offer.price_usd:
                price_usd = offer.price_usd
                fee = cfg.key_cash_fee_percent
                payment = CASH_PAYMENT
            else:
                continue
            quotes.append(
                KeyQuote(
                    source=source.name,
                    price_usd=_with_fee(price_usd, fee),
                    price_ref=price_ref,
                    fee_percent=fee,
                    payment=payment,
                    url=offer.url,
                    stock=offer.stock,
                )
            )
            continue

        try:
            quote = source.get_sell_price(KEY_ITEM_NAME)
        except Exception as exc:
            print(f"  [warn] no key price from {source.name} -- {neterrors.describe(exc)}")
            continue
        if quote is None:
            continue

        if quote.price_keys is not None:
            # Quoted in metal. price_keys was derived from that metal figure
            # using cfg.key_price_ref, so multiplying back recovers the
            # source's actual refined price rather than assuming ours.
            price_ref = quote.price_keys * cfg.key_price_ref
            quotes.append(
                KeyQuote(
                    source=source.name,
                    price_usd=_with_fee(price_ref * cfg.ref_price_usd, cfg.key_trade_fee_percent),
                    price_ref=price_ref,
                    fee_percent=cfg.key_trade_fee_percent,
                    payment=TRADE_PAYMENT,
                    url=quote.url,
                )
            )
        elif quote.price_usd > 0:
            # A source that already prices its own checkout fees in (see
            # SellQuote.fee_percent) must not have KEY_CASH_FEE_PERCENT
            # stacked on top -- that would charge the fee twice.
            self_priced = quote.fee_percent or quote.fee_flat_usd
            quotes.append(
                KeyQuote(
                    source=source.name,
                    price_usd=quote.price_usd if self_priced
                    else _with_fee(quote.price_usd, cfg.key_cash_fee_percent),
                    price_ref=None,
                    fee_percent=quote.fee_percent if self_priced else cfg.key_cash_fee_percent,
                    payment=CASH_PAYMENT,
                    url=quote.url,
                    fee_flat_usd=quote.fee_flat_usd,
                )
            )

    quotes.sort(key=lambda q: q.price_usd)
    return quotes


def print_key_prices(quotes: List[KeyQuote], cfg, label: str):
    """The comparison block printed at both ends of a pass."""
    display.section(f"Cheapest keys to buy -- {label}")
    if not quotes:
        print("  no key prices available from any source this pass")
        return

    for rank, q in enumerate(quotes, start=1):
        metal = f"{q.price_ref:6.2f} ref = " if q.price_ref is not None else " " * 14
        fee = f", {q.fee_percent:.2f}% fee applied" if q.fee_percent else ", no fee configured"
        # "Available right now" means stock, not just a price -- a source
        # advertising a rate with nothing behind it isn't somewhere you can
        # actually buy a key today.
        if q.stock is None:
            stock = ""
        elif q.stock <= 0:
            stock = ", OUT OF STOCK"
        else:
            stock = f", {q.stock} in stock"
        line = f"  {rank}. {q.source:<16} {metal}${q.price_usd:5.2f} / key   ({q.payment}{fee}{stock})"
        # Only the cheapest in-stock source is highlighted -- that's the
        # actionable one.
        in_stock = q.stock is None or q.stock > 0
        print(display.deal_alert(line, "flip") if rank == 1 and in_stock else line)
        if q.url:
            print(f"       {q.url}")

    # A flat per-transaction fee makes "price per key" depend on how many
    # you buy, which a single number can't express -- buying one key carries
    # the whole flat charge, buying twenty carries a twentieth each. Spelled
    # out rather than left as a quantity-of-one figure that reads as this
    # source simply being expensive.
    for q in quotes:
        if q.fee_flat_usd:
            per_1 = q.price_usd_at_quantity(1)
            per_10 = q.price_usd_at_quantity(10)
            print(f"     {q.source}: ${q.fee_flat_usd:.2f} flat + {q.fee_percent:.2f}% per "
                  f"transaction -- ${per_1:.2f}/key buying 1, ${per_10:.2f}/key buying 10")

    # Metal and cash prices are only comparable through an exchange rate,
    # and the only bridge available is a key's own price on both sides. So
    # the dollar figures for metal sources are derived, not quoted -- said
    # plainly rather than presented as if every row were directly measured.
    # The ref figures, and the ranking among metal sources, are exact.
    if any(q.price_ref is not None for q in quotes) and any(q.price_ref is None for q in quotes):
        print(f"     metal prices converted at ${cfg.ref_price_usd:.4f}/ref "
              f"(implied by a key's cash price against its metal price)")

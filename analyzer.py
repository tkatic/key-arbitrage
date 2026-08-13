"""Core arbitrage-detection loop.

For each watchlisted item, find the cheapest way to acquire it -- backpack.tf's
own sell listings (same-market: instant P2P trade, no fees) or a configured
cross-market source (mannco.store, etc.) -- then compare that cost against
two different kinds of revenue:

  - FLIP: the highest live backpack.tf buy order (excluding conditional ones
    -- see sources/backpacktf.py / conditions.py). This is instant: someone
    is standing by right now, ready to pay that price for a plain copy of
    the item.
  - HOLD: backpack.tf's own suggested/accepted value for the item (from its
    price schema -- see sources/bptf_prices.py), when it's meaningfully
    higher than the best live buy order. This is NOT instant -- there's no
    standing offer at that price, so you'd have to list the item yourself
    and wait for (or negotiate with) a buyer. It only exists because a
    thinly-traded item's live buy orders often sit well below what it
    actually sells for -- e.g. a real example: a buy order of 134 keys next
    to an accepted value of ~175 keys for the same item. Reported
    separately from flips and always labeled non-instant so it's never
    mistaken for a guaranteed sale.

A result is a deal when revenue_keys - cost_keys >= the relevant threshold
(min_profit_flip_keys for FLIP, min_profit_hold_keys for HOLD -- kept
separate since a hold isn't instant, so it's reasonable to demand a bigger
margin before it counts) AND cost_keys (what you'd have to spend to
acquire the item) fits within budget_keys -- a profitable trade you can't
afford to start isn't actionable. Hold deals are only reported when the
accepted value actually beats the best live buy order (or there is no live
buy order at all) -- otherwise they'd just be a strictly worse, non-instant
duplicate of the flip deal already being reported for the same item.

A deal is also discarded -- not reported, not alerted, not logged -- when
its profit_percent exceeds max_profit_percent (see config.py's
MAX_PROFIT_PERCENT, default 150%). This exists because conditions.py's
keyword detection has repeatedly missed real conditional buy orders (a
"Strange Australium Flame Thrower" buy order at 340 keys against a ~23 key
plain value showed up twice with wording that matched nothing at the time
-- see conditions.py's docstring for both). An implausibly large profit
margin is itself evidence of a missed condition, independent of whatever
conditions.py's keyword list does or doesn't catch -- a genuine, fillable
arbitrage this large would be unusual enough to be suspicious on its own.

Each item is throttled against backpack.tf's rate limit (see
sources/backpacktf.py), so a full pass can take minutes. A progress line is
printed for every item as it starts, before the throttled request -- so the
pause you see between lines is the rate limit being respected, not a hang.

`on_deal_found`, if given, is called with each Deal the moment it's added --
main.py uses this to alert loudly in the console and append to a persistent
log file as deals are found, rather than only surfacing them once the whole
(multi-minute) pass finishes.

Cross-market sources are asked for a quote with `may_wait` set to whether
this item still needs one. backpack.tf's own sell listing is already in
hand by that point, so if it alone clears the profit threshold and the
budget, the item is a deal either way and a source that would have to sit
out a rate-limit cooldown is told to answer immediately or not at all.
Otherwise the quote is the only thing that could turn this item into a
deal, and waiting out the cooldown beats skipping it -- see
sources/mannco.py, where a missing price list used to silently cost every
remaining item in the pass its cross-market price.

Individual item requests are allowed to fail -- one bad response costs that
item and nothing else. A *run* of consecutive failures is treated as
different in kind (see CONSECUTIVE_FAILURE_LIMIT): that's the network or the
rate limit talking, not the items, so the pass stops early and says why
instead of spending the remaining rate-limit delays to fail identically.

Ctrl+C during the scan loop is caught here rather than left to propagate --
deals found before the interrupt are real Python objects sitting in a local
`deals` list, so letting the exception unwind normally would lose them
(and skip the budget/implausible-skip summary lines, and skip sorting).
Instead the loop stops cleanly, `ScanResult.interrupted` is set, and
everything found so far is returned exactly like a normal completion --
main.py tells the two cases apart via that flag and skips queuing another
pass when it's set, rather than looping on.
"""

import time
from dataclasses import dataclass
from typing import List, Optional

import neterrors
from discovery import candidate_value_keys
from sources.backpacktf import BackpackTF, BuyOrder
from sources.base import SellPriceSource
from sources.bptf_prices import PriceCandidate

SAME_MARKET_SOURCE = "backpack.tf"
FLIP = "flip"
HOLD = "hold"

# One failed item is normal and skippable. This many in a row is not the
# items' fault -- the network is down, or the API key is being rate-limited
# by something else (backpack.tf counts requests per key, not per process,
# so a second scan running concurrently 429s both). Seen live: a run where
# the last 42 items each failed identically, taking ~7 minutes to report
# nothing. Bail out and say so instead of grinding through the rest.
CONSECUTIVE_FAILURE_LIMIT = 5


@dataclass
class ScanResult:
    deals: List["Deal"]
    items_scanned: int  # fully-checked items -- see find_deals()
    items_total: int    # size of the watchlist this pass was given
    interrupted: bool    # True if Ctrl+C cut the pass short
    aborted_reason: Optional[str] = None  # set when the pass gave up early (see CONSECUTIVE_FAILURE_LIMIT)


@dataclass
class Deal:
    item_name: str
    deal_type: str  # "flip" (instant, live buy order) or "hold" (manual sale)
    revenue_keys: float
    revenue_note: str
    buy_order: Optional[BuyOrder]  # set for flip deals only
    cost_source_name: str
    cost_keys: float
    cost_url: str
    profit_keys: float
    profit_percent: float

    @property
    def is_same_market(self) -> bool:
        return self.cost_source_name == SAME_MARKET_SOURCE

    @property
    def is_instant(self) -> bool:
        return self.deal_type == FLIP


def find_deals(
    watchlist: List[PriceCandidate],
    bptf: BackpackTF,
    sell_sources: List[SellPriceSource],
    key_price_in_metal: float,
    key_price_usd: float,
    min_profit_flip_keys: float,
    min_profit_hold_keys: float,
    budget_keys: float = 0.0,
    max_profit_percent: float = 0.0,
    scan_state=None,
    on_deal_found=None,
    on_conditional_found=None,
) -> ScanResult:
    deals: List[Deal] = []
    skipped_over_budget = 0
    skipped_implausible = 0
    total = len(watchlist)
    now = time.time()
    items_scanned = 0
    interrupted = False
    aborted_reason = None
    consecutive_failures = 0

    try:
        for idx, candidate in enumerate(watchlist, start=1):
            item_name = candidate.item_name

            # Printed before the (throttled) request fires, so this line shows
            # up immediately -- the gap before the next line is backpack.tf's
            # rate limit being respected, not the scanner hanging.
            print(f"  [{idx}/{total}] {item_name} ...", end="", flush=True)

            try:
                # One request covers both buy and sell listings for this item --
                # backpack.tf's default rate limit (6 requests/60s) is tight
                # enough that fetching them separately would double usage.
                # Conditional buy orders (parts/spell/killstreak-only, etc.) are
                # already excluded from best_buy -- see get_best_orders().
                best_buy, best_sell, conditional_orders = bptf.get_best_orders(
                    item_name, key_price_in_metal, craftable=candidate.craftable
                )
            except Exception as exc:
                reason = neterrors.describe(exc)
                print(f" FAILED -- {reason}")
                consecutive_failures += 1
                if consecutive_failures >= CONSECUTIVE_FAILURE_LIMIT:
                    aborted_reason = (
                        f"{CONSECUTIVE_FAILURE_LIMIT} requests in a row failed ({reason})"
                    )
                    print(
                        f"[error] giving up on this pass -- {aborted_reason}. The remaining "
                        f"{total - idx} item(s) would almost certainly fail the same way. "
                        f"Check your connection, and whether another scan is already running "
                        f"against the same API key (backpack.tf's rate limit is per key, not "
                        f"per process)."
                    )
                    break
                continue
            consecutive_failures = 0

            # Only mark as scanned once we've actually gotten a usable response --
            # a FAILED request above shouldn't put this item on cooldown, so it's
            # retried sooner rather than skipped for RESCAN_COOLDOWN_HOURS.
            if scan_state is not None:
                scan_state.mark_scanned(item_name, now)
            items_scanned = idx

            # Excluded from the comparison, but kept for manual review --
            # see notify.append_conditional_orders_to_file.
            skipped_conditional = len(conditional_orders)
            if conditional_orders and on_conditional_found is not None:
                on_conditional_found(item_name, conditional_orders)

            flip_keys = best_buy.total_in_keys(key_price_in_metal) if best_buy else None
            if flip_keys is not None:
                conditional_note = f" ({skipped_conditional} conditional skipped)" if skipped_conditional else ""
                print(f" buy order {flip_keys:.2f} keys{conditional_note}", end="", flush=True)
            elif skipped_conditional:
                print(f" no usable buy order (skipped {skipped_conditional} conditional-only)", end="", flush=True)
            else:
                print(" no buy order", end="", flush=True)

            hold_keys = candidate_value_keys(candidate, key_price_in_metal)
            age_days = (now - candidate.last_update) / 86400 if candidate.last_update else None
            # Only worth reporting as a distinct revenue path when it actually
            # beats the instant option -- otherwise it's a strictly worse,
            # non-instant duplicate of the flip already being evaluated.
            use_hold = hold_keys is not None and (flip_keys is None or hold_keys > flip_keys)
            if use_hold:
                age_note = f", updated {age_days:.1f}d ago" if age_days is not None else ""
                print(f" | accepted value {hold_keys:.2f} keys{age_note}", end="", flush=True)

            if flip_keys is None and not use_hold:
                print(" -- no revenue side available")
                continue

            cost_candidates = []  # (source_name, cost_keys, url)
            # Whether backpack.tf's own sell listing already makes this item
            # a deal on its own. If it does, a cross-market quote can only
            # add a second (worse or redundant) way to acquire the same
            # item, so a source that would have to sit out a rate limit to
            # answer is told not to bother waiting. If it doesn't, that
            # quote is the whole difference between finding a deal here and
            # skipping the item -- worth blocking for.
            bptf_alone_is_a_deal = False

            if best_sell is not None:
                sell_keys = best_sell.total_in_keys(key_price_in_metal)
                print(f" | backpack.tf {sell_keys:.2f} keys", end="", flush=True)
                affordable = sell_keys > 0 and (budget_keys <= 0 or sell_keys <= budget_keys)
                if affordable:
                    bptf_alone_is_a_deal = (
                        flip_keys is not None and flip_keys - sell_keys >= min_profit_flip_keys
                    ) or (use_hold and hold_keys - sell_keys >= min_profit_hold_keys)
                # Links to the seller's backpack.tf profile (their listings are
                # shown there) -- not a link to the exact listing, since the
                # snapshot API doesn't expose one, but enough to find and
                # message them directly.
                seller_url = f"https://backpack.tf/profiles/{best_sell.steamid}" if best_sell.steamid else ""
                cost_candidates.append((SAME_MARKET_SOURCE, sell_keys, seller_url))
            else:
                print(" | backpack.tf: no sell listing", end="", flush=True)

            for source in sell_sources:
                print(f" | {source.name}...", end="", flush=True)
                try:
                    quote = source.get_sell_price(item_name, may_wait=not bptf_alone_is_a_deal)
                except Exception as exc:
                    print(f" FAILED ({neterrors.describe(exc)})", end="", flush=True)
                    continue
                if quote is None:
                    print(" no quote", end="", flush=True)
                    continue
                # A source that quotes in keys/metal reports that directly;
                # only dollar-denominated sources need the conversion.
                if quote.price_keys is not None:
                    cost_keys = quote.price_keys
                elif key_price_usd > 0:
                    cost_keys = quote.price_usd / key_price_usd
                else:
                    print(" no quote", end="", flush=True)
                    continue
                print(f" {cost_keys:.2f} keys", end="", flush=True)
                cost_candidates.append((source.name, cost_keys, quote.url))

            # cost_keys <= 0 means a malformed/zero-priced listing (seen live --
            # e.g. a $0 sell listing) -- excluded here too so the progress line
            # can't claim a "DEAL" that the actual filtering below would reject.
            usable = [(name, ck, url) for name, ck, url in cost_candidates if ck > 0]
            if not usable:
                print(" -- no usable acquisition price found")
                continue

            # Best profit always comes from the cheapest way to acquire the
            # item, so naming that source here answers "cheapest where?"
            # inline. With three possible sources on the line (backpack.tf,
            # mannco.store, quicksell.store) a bare profit number doesn't
            # say which one it's against.
            cheapest_source, cheapest_cost, _ = min(usable, key=lambda entry: entry[1])
            best_flip_profit = flip_keys - cheapest_cost if flip_keys is not None else None
            best_hold_profit = hold_keys - cheapest_cost if use_hold else None
            tags = []
            if best_flip_profit is not None:
                tags.append(f"flip {best_flip_profit:.2f}" + (" DEAL" if best_flip_profit >= min_profit_flip_keys else ""))
            if best_hold_profit is not None:
                tags.append(f"hold {best_hold_profit:.2f}" + (" DEAL" if best_hold_profit >= min_profit_hold_keys else ""))
            if tags:
                print(f" -- cheapest via {cheapest_source} at {cheapest_cost:.2f} keys"
                      f" -- best profit: " + ", ".join(tags) + " keys")
            else:
                print(" -- no profit")

            for source_name, cost_keys, url in usable:
                if budget_keys > 0 and cost_keys > budget_keys:
                    if (flip_keys is not None and flip_keys - cost_keys >= min_profit_flip_keys) or (
                        use_hold and hold_keys - cost_keys >= min_profit_hold_keys
                    ):
                        skipped_over_budget += 1
                    continue

                if flip_keys is not None:
                    profit = flip_keys - cost_keys
                    if profit >= min_profit_flip_keys:
                        profit_percent = (profit / cost_keys * 100) if cost_keys else 0.0
                        if max_profit_percent > 0 and profit_percent > max_profit_percent:
                            skipped_implausible += 1
                        else:
                            deal = Deal(
                                item_name=item_name,
                                deal_type=FLIP,
                                revenue_keys=flip_keys,
                                revenue_note="live backpack.tf buy order",
                                buy_order=best_buy,
                                cost_source_name=source_name,
                                cost_keys=cost_keys,
                                cost_url=url,
                                profit_keys=profit,
                                profit_percent=profit_percent,
                            )
                            deals.append(deal)
                            if on_deal_found is not None:
                                on_deal_found(deal)

                if use_hold:
                    profit = hold_keys - cost_keys
                    if profit >= min_profit_hold_keys:
                        profit_percent = (profit / cost_keys * 100) if cost_keys else 0.0
                        if max_profit_percent > 0 and profit_percent > max_profit_percent:
                            skipped_implausible += 1
                        else:
                            age_note = f"backpack.tf accepted value, updated {age_days:.1f}d ago" if age_days is not None else "backpack.tf accepted value"
                            deal = Deal(
                                item_name=item_name,
                                deal_type=HOLD,
                                revenue_keys=hold_keys,
                                revenue_note=age_note,
                                buy_order=None,
                                cost_source_name=source_name,
                                cost_keys=cost_keys,
                                cost_url=url,
                                profit_keys=profit,
                                profit_percent=profit_percent,
                            )
                            deals.append(deal)
                            if on_deal_found is not None:
                                on_deal_found(deal)
    except KeyboardInterrupt:
        interrupted = True
        print("\n  ^C -- scan interrupted, wrapping up with partial results...")

    if skipped_over_budget:
        print(
            f"[info] {skipped_over_budget} profitable deal(s) skipped -- "
            f"cost to acquire exceeds your {budget_keys:.0f} key budget"
        )

    if skipped_implausible:
        print(
            f"[info] {skipped_implausible} deal(s) skipped -- profit exceeds "
            f"{max_profit_percent:.0f}%, most likely a missed condition "
            f"(see conditions.py) rather than a real opportunity"
        )

    # Group backpack.tf-sourced deals first -- acquiring via a P2P trade you
    # can pay for directly in keys you already hold, vs. mannco.store, which
    # needs USD. Nothing is hidden, just reordered; stable sort preserves
    # each source's relative order within its own group.
    deals.sort(key=lambda d: d.cost_source_name != SAME_MARKET_SOURCE)
    return ScanResult(
        deals=deals,
        items_scanned=items_scanned,
        items_total=total,
        interrupted=interrupted,
        aborted_reason=aborted_reason,
    )

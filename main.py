"""TF2 unusual buy-order arbitrage scanner.

Usage:
    python main.py --test-sources   # sanity-check each API before trusting it
    python main.py --once           # single rotated batch, print any deals, exit
    python main.py --full           # scan the ENTIRE eligible pool once, then exit
    python main.py                  # poll forever on POLL_INTERVAL_SECONDS
    # Copy this below to test a bunch of passes:
    python main.py --once | Tee-Object -FilePath scan.log

Two different things narrow a pass, and they're worth keeping straight:

  - The rescan cooldown and the per-pass cap decide which *slice* of the
    eligible pool gets scanned this time. `--full` ignores both -- every
    eligible item, in one pass.
  - The discovery filters (price band, age window -- see discovery.py)
    decide what's eligible at all. `--full` does NOT touch those; override
    them per-run with --min-price / --max-price / --max-age-days, where 0
    means "no limit".

So the widest possible sweep is:

    python main.py --full --max-age-days 0 --max-price 0

...which is genuinely everything backpack.tf prices, and at one
rate-limited request per item that runs for days rather than minutes. The
ETA is printed before the scan starts; read it before walking away.

Each pass only scans WATCH_MAX_ITEMS items (rate-limit constrained -- see
sources/backpacktf.py), picked from the full eligible pool via scan_state.py
so that repeated `--once` runs, and successive passes of the continuous
loop above, rotate through *different* items instead of re-checking the
same slice every time. A full rotation -- every eligible item scanned at
least once -- takes multiple passes; `python main.py` (not `--once`, which
only ever runs one pass) is what actually gets you there, since it keeps
looping on its own. Each pass prints a `[rotation]` line reporting where
the current cycle stands: how many items are covered so far, how many are
still due, and an explicit announcement when a pass completes the cycle or
finds one already complete.
"""

import argparse
import sys
import time
from dataclasses import replace

import display
import keyprices
import neterrors
import notify
from analyzer import ScanResult, find_deals
from config import load_config
from discovery import discover_eligible, select_batch
from scan_state import ScanState
from sources.backpacktf import BackpackTF
from sources.bptf_prices import BackpackPrices, SchemaUnavailable
from sources.mannco import MannCoStore


_SPINNER_FRAMES = "|/-\\"


def _format_duration(seconds: float) -> str:
    """Human-scale ETA. Raw seconds stop being readable the moment the
    discovery filters are widened -- an uncapped pool is five digits of
    them -- so this steps up to minutes/hours/days as needed."""
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} hours"
    return f"{seconds / 86400:.1f} days"


def _format_mmss(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _wait_for_next_pass(seconds: float, pass_number: int, deal_count: int):
    """Fills the gap between passes in continuous mode with a live countdown
    + spinner instead of going silent for POLL_INTERVAL_SECONDS -- same
    concern as the per-item progress lines during a scan itself (see
    analyzer.py's find_deals): a long quiet gap looks identical to a hang.
    Redraws one line via carriage return rather than spamming new lines.
    Falls back to a single plain-text line + a plain sleep when stdout
    isn't a real terminal (piped/redirected), since a \\r-redraw only makes
    sense live and would otherwise fill a log file with junk."""
    summary = f"Pass #{pass_number} complete ({deal_count} deal(s) found)."
    if seconds <= 0:
        print(display.rotation_highlight(summary))
        return
    if not sys.stdout.isatty():
        print(f"{summary} Next pass (#{pass_number + 1}) in {seconds:.0f}s...")
        time.sleep(seconds)
        return

    print(display.rotation_highlight(summary))
    end_at = time.monotonic() + seconds
    frame = 0
    try:
        while True:
            remaining = end_at - time.monotonic()
            if remaining <= 0:
                break
            spinner = _SPINNER_FRAMES[frame % len(_SPINNER_FRAMES)]
            countdown = f"  {spinner} next pass (#{pass_number + 1}) in {_format_mmss(remaining)}...   "
            print(f"\r{display.time_highlight(countdown)}", end="", flush=True)
            frame += 1
            time.sleep(min(0.25, remaining))
    finally:
        # Clears the spinner line so whatever prints next (the next pass's
        # header, or a Ctrl+C traceback) doesn't collide with it visually.
        print("\r" + " " * 50 + "\r", end="", flush=True)


def _build_mannco(cfg) -> MannCoStore:
    return MannCoStore(
        cfg.mannco_api_key,
        refresh_seconds=cfg.mannco_price_refresh_seconds,
        max_wait_seconds=cfg.mannco_max_wait_seconds,
        fee_percent=cfg.mannco_fee_percent,
        fee_flat_usd=cfg.mannco_fee_flat_usd,
    )


def _build_quicksell(cfg):
    """quicksell.store, or None if it isn't usable. Needs no key or account,
    but does need curl_cffi installed (see sources/quicksell.py for why) --
    a missing optional dependency downgrades one source rather than
    stopping the scanner."""
    if not cfg.quicksell_enabled:
        return None
    try:
        from sources.quicksell import QuicksellStore
    except ImportError:
        print("  [warn] quicksell.store skipped -- `pip install curl_cffi` to enable it")
        return None
    return QuicksellStore(
        key_price_in_metal=cfg.key_price_ref,
        # Matches the scanner's own band, so the server-side filter does the
        # narrowing instead of walking thousands of sub-key items.
        min_price_keys=cfg.watch_min_price_keys,
        max_price_keys=cfg.watch_max_price_keys,
        refresh_seconds=cfg.quicksell_price_refresh_seconds,
    )


def _discover(cfg, bptf_prices, scan_state):
    eligible = discover_eligible(
        bptf_prices,
        key_price_in_metal=cfg.key_price_ref,
        min_price_keys=cfg.watch_min_price_keys,
        max_price_keys=cfg.watch_max_price_keys,
        max_age_days=cfg.watch_max_age_days,
        unusual_only=cfg.unusual_only,
        hats_only=cfg.hats_only,
    )
    batch, due_count = select_batch(
        eligible,
        scan_state=scan_state,
        max_items=cfg.watch_max_items,
        rescan_cooldown_hours=cfg.rescan_cooldown_hours,
    )
    return eligible, batch, due_count


def test_sources(cfg):
    bptf = BackpackTF(cfg.bptf_api_key, cfg.bptf_token, cfg.bptf_request_delay_seconds)
    bptf_prices = BackpackPrices(cfg.bptf_api_key, cfg.bptf_token)
    scan_state = ScanState()

    display.header("TF2 Arbitrage Scanner -- Source Check")

    display.section("Manual pricing")
    display.line(
        "key price",
        f"{cfg.key_price_ref:.2f} ref  =  ${cfg.key_price_usd:.2f} / key"
        f"  (at ${cfg.ref_price_usd:.4f} / ref)",
    )

    display.section("Dynamic watchlist discovery")
    try:
        candidates = bptf_prices.get_candidates(unusual_only=cfg.unusual_only)
        display.line(
            "price entries found",
            f"{len(candidates)}  (unusual_only={cfg.unusual_only}, hats_only={cfg.hats_only})",
        )
        eligible, watchlist, due_count = _discover(cfg, bptf_prices, scan_state)
        display.line(
            "after price/age/quality filter",
            f"{len(eligible)} item(s) eligible  "
            f"(band: {cfg.watch_min_price_keys:.0f}-{cfg.watch_max_price_keys:.0f} keys, "
            f"max age: {cfg.watch_max_age_days:.0f}d)",
        )
        display.line(
            "due for a rescan",
            f"{due_count} item(s)  (rescan cooldown: {cfg.rescan_cooldown_hours:.0f}h)",
        )
        display.line(
            "this pass's batch",
            f"{len(watchlist)} item(s)  (cap: {cfg.watch_max_items})",
        )
        for c in watchlist[:5]:
            display.line("-", c.item_name, indent=2)
        if len(watchlist) > 5:
            display.line("-", f"... and {len(watchlist) - 5} more", indent=2)
    except Exception as exc:
        display.line("discovery", f"FAILED -- {exc}", ok=False)
        watchlist = []

    if not watchlist:
        display.line("status", "no candidates to sample -- widen WATCH_MIN/MAX_PRICE_KEYS or WATCH_MAX_AGE_DAYS")
        print()
        return

    item = watchlist[0].item_name

    display.section("backpack.tf")
    try:
        live_key_ref = bptf.get_key_price_in_metal()
        delta = live_key_ref - cfg.key_price_ref
        pct = (delta / cfg.key_price_ref * 100) if cfg.key_price_ref else 0.0
        display.line(
            "key price (live)",
            f"{live_key_ref:.2f} ref   [vs. manual: {delta:+.2f} ref, {pct:+.1f}%]",
        )
    except Exception as exc:
        display.line("key price (live)", f"FAILED -- {exc}", ok=False)

    display.line("sample item", repr(item))
    try:
        # One fetch for both -- see sources/backpacktf.py get_best_orders().
        best_buy, best_sell, conditional_orders = bptf.get_best_orders(item, cfg.key_price_ref)
        skipped_conditional = len(conditional_orders)
        if best_buy is not None:
            display.line(
                "best buy order",
                f"{best_buy.total_in_keys(cfg.key_price_ref):.2f} keys  (steamid {best_buy.steamid})"
                + (f"  [{skipped_conditional} conditional order(s) excluded]" if skipped_conditional else ""),
                indent=2,
            )
        else:
            display.line(
                "best buy order",
                "none -- no active buy listings right now"
                + (f" ({skipped_conditional} conditional-only excluded)" if skipped_conditional else ""),
                indent=2,
            )

        if best_sell is not None:
            display.line(
                "best sell listing",
                f"{best_sell.total_in_keys(cfg.key_price_ref):.2f} keys  (steamid {best_sell.steamid})",
                indent=2,
            )
        else:
            display.line("best sell listing", "none -- no active sell listings right now", indent=2)
    except Exception as exc:
        display.line("orders", f"FAILED -- {exc}", ok=False, indent=2)

    display.section("mannco.store")
    if not cfg.mannco_api_key:
        display.line("status", "skipped, no MANNCO_API_KEY set")
    else:
        mannco = _build_mannco(cfg)
        try:
            count = mannco.get_cached_price_count()
            display.line("price list size", f"{count} items")
            quote = mannco.get_sell_price(item)
            if quote:
                keys_equiv = quote.price_usd / cfg.key_price_usd if cfg.key_price_usd else 0.0
                display.line("quote", f"${quote.price_usd:.2f}  (~ {keys_equiv:.2f} keys)")
            else:
                display.line("quote", f"not found among {count} in-stock items")
        except Exception as exc:
            display.line("quote", f"FAILED -- {exc}", ok=False)

    display.section("quicksell.store")
    quicksell = _build_quicksell(cfg)
    if quicksell is None:
        display.line(
            "status",
            "skipped, QUICKSELL_ENABLED=false" if not cfg.quicksell_enabled
            else "skipped, curl_cffi not installed (pip install curl_cffi)",
        )
    else:
        try:
            count = quicksell.get_cached_price_count()
            display.line(
                "price list size",
                f"{count} items  (band: {cfg.watch_min_price_keys:.0f}-"
                f"{cfg.watch_max_price_keys:.0f} keys)",
            )
            quote = quicksell.get_sell_price(item)
            if quote:
                # Quoted in keys natively -- no USD conversion, unlike mannco.
                display.line("quote", f"{quote.price_keys:.2f} keys")
            else:
                display.line("quote", f"not found among {count} in-stock items")
        except Exception as exc:
            display.line("quote", f"FAILED -- {exc}", ok=False)

    print()


def _apply_key_price(cfg, sell_sources):
    """Push the resolved key price into sources that quote in metal.

    quicksell.store's cached index is denominated in refined (deliberately --
    see sources/quicksell.py), so it needs the current rate to answer in
    keys. Sources that quote in dollars don't care."""
    for source in sell_sources:
        if hasattr(source, "key_price_in_metal"):
            source.key_price_in_metal = cfg.key_price_ref


def _print_closing_key_prices(cfg, bptf, sell_sources, opening_keys):
    """Re-quote keys at the end of a pass, falling back to the opening
    figures. Ctrl+C here is swallowed deliberately: this fires on the
    cancelled path, and a second Ctrl+C while it's re-quoting should end
    the run quietly rather than trade one traceback for another."""
    try:
        closing = keyprices.gather_key_quotes(cfg, bptf, sell_sources)
        # Re-resolve rather than reuse the opening rate: the point of the
        # closing block is to show where the market moved during the pass.
        closing_cfg = keyprices.resolve_live_rates(cfg, closing)
        keyprices.reprice(closing, closing_cfg)
        keyprices.print_key_prices(closing, closing_cfg, "at end of run")
    except KeyboardInterrupt:
        keyprices.print_key_prices(opening_keys, cfg, "as of start of run (cancelled)")
    except Exception as exc:
        print(f"  [warn] couldn't re-check key prices -- {neterrors.describe(exc)}")
        keyprices.print_key_prices(opening_keys, cfg, "as of start of run")


def run_once(cfg, bptf, bptf_prices, sell_sources, scan_state, full=False):
    """One scan pass. full=False scans just the next rotated batch (up to
    WATCH_MAX_ITEMS, respecting the rescan cooldown -- see discovery.py).
    full=True scans the *entire* eligible pool in this single pass, ignoring
    both the per-pass cap and the cooldown -- a complete current snapshot of
    every priced item in the band, at the cost of taking much longer (one
    backpack.tf request per item, rate-limited)."""
    display.header("TF2 Arbitrage Scan" + (" -- FULL" if full else ""))
    display.line("budget", f"{cfg.budget_keys:.0f} keys" if cfg.budget_keys > 0 else "none set")

    # Key price and the metal/USD rate are resolved live here and used for
    # the rest of the pass -- they used to be hand-entered constants, and
    # since key_price_ref converts every metal figure in the project into
    # keys, a stale one skewed every profit number silently. The .env values
    # remain only as a fallback for whatever can't be derived.
    #
    # Both ends of the pass get the comparison: a --full scan runs for the
    # better part of an hour (much longer with the discovery filters
    # widened), so the prices it started with aren't the ones it ends with.
    env_cfg = cfg
    opening_keys = keyprices.gather_key_quotes(cfg, bptf, sell_sources)
    cfg = keyprices.resolve_live_rates(cfg, opening_keys)
    keyprices.reprice(opening_keys, cfg)
    keyprices.print_live_rates(env_cfg, cfg)
    _apply_key_price(cfg, sell_sources)
    keyprices.print_key_prices(opening_keys, cfg, "at start of run")

    if cfg.key_price_ref <= 0 or cfg.ref_price_usd <= 0:
        # Every price in the pass is denominated against these; without one
        # the arithmetic is meaningless rather than merely imprecise.
        print("[error] no key price available -- every source failed and no fallback is "
              "set in .env. Nothing scanned.")
        print()
        return ScanResult(
            deals=[], items_scanned=0, items_total=0, interrupted=False,
            aborted_reason="no key price available",
        )

    print("  fetching backpack.tf price schema and building watchlist...", end="", flush=True)
    try:
        eligible, batch, due_count = _discover(cfg, bptf_prices, scan_state)
    except SchemaUnavailable as exc:
        # The one request the whole pass depends on -- without the price
        # schema there's no watchlist to scan. Already retried and already
        # reduced to one readable line upstream (see sources/bptf_prices.py
        # and neterrors.py), so just report it and end the pass cleanly
        # rather than letting a raw urllib3 traceback -- API key and all --
        # land in result.log. (The unterminated "fetching..." line above is
        # already closed by whatever _fetch reported before raising.)
        print(f"[error] pass could not start -- {exc}")
        print("        nothing was scanned. Retry once the connection is back; "
              "no state was changed.")
        print()
        return ScanResult(
            deals=[], items_scanned=0, items_total=0, interrupted=False, aborted_reason=str(exc)
        )
    print(" done")
    # 0 disables either limit (see discovery.py), so say so rather than
    # printing a "0-0 keys, updated within 0d" band that reads as a filter
    # matching nothing when it actually means the opposite.
    band = (
        f"{cfg.watch_min_price_keys:.0f}+ keys"
        if cfg.watch_max_price_keys <= 0
        else f"{cfg.watch_min_price_keys:.0f}-{cfg.watch_max_price_keys:.0f} keys"
    )
    freshness = (
        "any age" if cfg.watch_max_age_days <= 0
        else f"updated within {cfg.watch_max_age_days:.0f}d"
    )
    display.line(
        "eligible pool",
        f"{len(eligible)} item(s)  ({band}, {freshness}"
        f"{', unusual only' if cfg.unusual_only else ''}"
        f"{', hats only' if cfg.hats_only else ''})",
    )

    if full:
        # Whole pool, no cap, no cooldown filtering -- the point of --full is
        # a complete sweep, so rotation/batching (which exists precisely
        # because a normal pass can't cover everything) doesn't apply here.
        watchlist = eligible
        print(display.rotation_highlight(
            f"  [full scan] scanning the entire eligible pool -- all {len(eligible)} item(s) "
            f"this pass, ignoring the rescan cooldown"
        ))
    else:
        watchlist = batch
        on_cooldown = len(eligible) - due_count
        deferred = due_count - len(watchlist)
        covered_after = on_cooldown + len(watchlist)  # items within cooldown once this batch is marked scanned
        display.line(
            "this pass",
            f"{len(watchlist)} item(s) scanning  "
            f"({on_cooldown} on {cfg.rescan_cooldown_hours:.0f}h cooldown, "
            f"{deferred} more due but deferred to a later pass)",
        )
        # "Rotation" = working through every eligible item at least once per
        # RESCAN_COOLDOWN_HOURS window -- a single batched pass only covers
        # WATCH_MAX_ITEMS of them (rate-limit constrained), so this line makes
        # the *cumulative* progress across passes visible, since that's not
        # obvious from any one pass's own numbers alone. Only `python main.py`
        # (the continuous loop) runs enough passes to actually finish one; a
        # lone `--once` just reports where the cycle currently stands.
        if len(eligible) == 0:
            pass
        elif deferred == 0 and len(watchlist) > 0:
            print(display.rotation_highlight(
                f"  [rotation] this pass completes a full rotation -- all {len(eligible)} eligible "
                f"item(s) will have been scanned within the last {cfg.rescan_cooldown_hours:.0f}h"
            ))
        elif due_count == 0:
            print(display.rotation_highlight(
                f"  [rotation] full rotation already complete -- all {len(eligible)} eligible item(s) "
                f"were scanned within the last {cfg.rescan_cooldown_hours:.0f}h, nothing new is due yet"
            ))
        else:
            pct = covered_after / len(eligible) * 100
            print(display.rotation_highlight(
                f"  [rotation] {covered_after}/{len(eligible)} item(s) ({pct:.0f}%) covered this cycle "
                f"after this pass -- {deferred} more still due, picked up in future passes"
            ))

    if not watchlist:
        if full:
            print("  no eligible items matched the price/age filter -- nothing to scan")
        else:
            print("  nothing due for a rescan this pass -- everything eligible was checked recently, "
                  "or nothing matched the price/age filter")
        print()
        return ScanResult(deals=[], items_scanned=0, items_total=0, interrupted=False)

    eta_seconds = len(watchlist) * cfg.bptf_request_delay_seconds
    print(f"  scanning {len(watchlist)} item(s) against backpack.tf + sell sources "
          + display.time_highlight(f"(~{_format_duration(eta_seconds)} at current rate limit)") + "...")

    def _on_deal_found(deal):
        # Fires the moment a deal is detected, mid-scan -- not just once the
        # whole (multi-minute) pass finishes -- so it's impossible to miss
        # scrolling past it, and it survives on disk even if this process
        # gets interrupted before the pass completes.
        notify.alert_deal(deal)
        notify.append_deal_to_file(deal)

    def _on_conditional_found(item_name, orders):
        # Deliberately not alerted -- these are excluded from the comparison
        # and go to a separate review pile, not the results.
        notify.append_conditional_orders_to_file(item_name, orders, cfg.key_price_ref)

    result = find_deals(
        watchlist=watchlist,
        bptf=bptf,
        sell_sources=sell_sources,
        key_price_in_metal=cfg.key_price_ref,
        key_price_usd=cfg.key_price_usd,
        min_profit_flip_keys=cfg.min_profit_flip_keys,
        min_profit_hold_keys=cfg.min_profit_hold_keys,
        budget_keys=cfg.budget_keys,
        max_profit_percent=cfg.max_profit_percent,
        scan_state=scan_state,
        on_deal_found=_on_deal_found,
        on_conditional_found=_on_conditional_found,
    )
    deals = result.deals

    display.section(
        f"Results ({len(deals)} deal(s) -- "
        f"flip >= {cfg.min_profit_flip_keys:.2f} keys, hold >= {cfg.min_profit_hold_keys:.2f} keys)"
    )
    if not deals:
        print("  none this pass")
    for deal in deals:
        notify.print_deal(deal)
        notify.send_discord(cfg.discord_webhook_url, deal)

    notify.print_ranked_summary(deals)
    notify.append_ranked_summary_to_file(deals)

    # Fires every pass, deals or not -- the interrupted case is the one
    # that matters most: it's the "how far did the cancelled scan get"
    # answer, printed and saved even when nothing was found.
    notify.print_scan_summary(result.items_scanned, result.items_total, len(deals), result.interrupted)
    notify.append_scan_summary_to_file(result.items_scanned, result.items_total, len(deals), result.interrupted)
    if result.aborted_reason:
        # Distinguishes "scanned everything, found nothing" from "stopped
        # early, so the rest is simply unknown" -- the scan-summary line
        # above shows the item count but not the reason it's short.
        print(display.rotation_highlight(
            f"  [incomplete] pass stopped early -- {result.aborted_reason}"
        ))

    # Reached on a cancelled pass too -- find_deals() catches Ctrl+C itself
    # and returns partial results rather than unwinding (see analyzer.py),
    # so this runs either way. A fresh look is worth one request; if it
    # fails, the opening quotes still beat printing nothing.
    _print_closing_key_prices(cfg, bptf, sell_sources, opening_keys)
    print()
    return result


def _run_pass(cfg, bptf, bptf_prices, sell_sources, scan_state, full=False) -> ScanResult:
    """run_once() behind a last-resort guard. Expected network failures are
    already handled where they happen (retried in sources/bptf_prices.py,
    per-item in analyzer.py, reported by run_once itself); this catches
    everything else so that no single bad pass can end a long-running loop
    with a traceback -- or dump one, API key included, into result.log."""
    try:
        return run_once(cfg, bptf, bptf_prices, sell_sources, scan_state, full=full)
    except Exception as exc:
        reason = neterrors.describe(exc)
        print(f"\n[error] pass failed -- {reason}")
        return ScanResult(
            deals=[], items_scanned=0, items_total=0, interrupted=False, aborted_reason=reason
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run a single rotated batch and exit")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Scan the ENTIRE eligible pool in one pass (no per-pass cap, ignores "
             "the rescan cooldown), then exit. Slower but complete.",
    )
    parser.add_argument(
        "--test-sources",
        action="store_true",
        help="Print raw responses from each source for verification, then exit",
    )
    # One-run overrides for the discovery filters, so widening the net
    # doesn't mean editing .env and remembering to put it back. --full
    # already ignores the rescan cooldown and the per-pass cap; these are
    # the *other* thing narrowing a pass, the price band and age window.
    parser.add_argument(
        "--max-age-days", type=float, metavar="N",
        help="Override WATCH_MAX_AGE_DAYS for this run. 0 = any age, however "
             "long since backpack.tf last repriced it.",
    )
    parser.add_argument(
        "--min-price", type=float, metavar="KEYS",
        help="Override WATCH_MIN_PRICE_KEYS for this run.",
    )
    parser.add_argument(
        "--max-price", type=float, metavar="KEYS",
        help="Override WATCH_MAX_PRICE_KEYS for this run. 0 = no ceiling "
             "(note: deals costing more than BUDGET_KEYS are still skipped).",
    )
    parser.add_argument(
        "--max-items", type=int, metavar="N",
        help="Override WATCH_MAX_ITEMS (the per-pass cap) for this run. "
             "Ignored by --full, which has no cap.",
    )
    parser.add_argument(
        "--reset-rotation",
        action="store_true",
        help="Forget every item's last-scanned time before starting, so the "
             "rotation cycle begins fresh. Deals already found are untouched.",
    )
    args = parser.parse_args()

    cfg = load_config()
    overrides = {
        name: value
        for name, value in (
            ("watch_max_age_days", args.max_age_days),
            ("watch_min_price_keys", args.min_price),
            ("watch_max_price_keys", args.max_price),
            ("watch_max_items", args.max_items),
        )
        if value is not None
    }
    if overrides:
        cfg = replace(cfg, **overrides)
    if not cfg.bptf_token and not cfg.bptf_api_key:
        sys.exit("Set BPTF_TOKEN (preferred) or BPTF_API_KEY in .env before running.")

    if args.test_sources:
        test_sources(cfg)
        return

    # No longer required up front -- both are resolved live at the start of
    # every pass (see keyprices.resolve_live_rates). The .env values are a
    # fallback for whatever can't be derived from a live source.
    if cfg.key_price_ref <= 0 or cfg.ref_price_usd <= 0:
        print("  [note] KEY_PRICE_REF / REF_PRICE_USD unset -- relying entirely on live rates")

    # Built once and reused across every pass -- mannco.store's JWT is cached
    # in-memory per MannCoStore instance and its login endpoint is itself
    # rate-limited, and BackpackPrices' price schema is cached for 900s, so
    # recreating any of these every poll would waste requests or 429.
    bptf = BackpackTF(cfg.bptf_api_key, cfg.bptf_token, cfg.bptf_request_delay_seconds)
    bptf_prices = BackpackPrices(cfg.bptf_api_key, cfg.bptf_token)
    scan_state = ScanState()  # persisted to data/scan_state.json -- see scan_state.py
    if args.reset_rotation:
        cleared = scan_state.clear()
        print(display.rotation_highlight(
            f"  [rotation] reset -- cleared {cleared} item(s) of last-scanned history; "
            f"everything eligible counts as never scanned"
        ))
    sell_sources = []
    if cfg.mannco_api_key:
        sell_sources.append(_build_mannco(cfg))
    quicksell = _build_quicksell(cfg)
    if quicksell is not None:
        sell_sources.append(quicksell)
    if not sell_sources:
        sys.exit("No sell-price sources configured (set MANNCO_API_KEY).")

    if args.full or args.once:
        result = _run_pass(cfg, bptf, bptf_prices, sell_sources, scan_state, full=args.full)
        # Nonzero exit for a pass that couldn't finish, so an unattended
        # caller can tell "scanned everything, found no deals" (0 -- a
        # normal, common outcome) from "the scan never really ran" (1).
        # CLAUDE.md's run-script wrapper records this as `__DONE__ exit=$?`.
        if result.aborted_reason:
            sys.exit(1)
        return

    pass_number = 0
    while True:
        pass_number += 1
        result = _run_pass(cfg, bptf, bptf_prices, sell_sources, scan_state)

        # Ctrl+C during the scan itself is caught inside find_deals() (so
        # partial results survive) rather than raised here -- result.interrupted
        # is how that reaches this loop. Stop polling entirely rather than
        # queuing another pass: a cancel means "stop," not "skip ahead."
        if result.interrupted:
            print("Stopped -- exiting instead of queuing another pass.")
            return

        _wait_for_next_pass(cfg.poll_interval_seconds, pass_number, len(result.deals))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Belt-and-suspenders: Ctrl+C *during an active scan* is already
        # caught inside find_deals() (see analyzer.py -- that's what
        # preserves partial results and the scan summary). This catches
        # everything else -- e.g. during the countdown between passes, or
        # during --test-sources / discovery, before a scan even starts --
        # so a cancel there prints one clean line instead of a traceback.
        print("\nCancelled.")
        sys.exit(0)

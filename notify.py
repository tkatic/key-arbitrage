"""Deal output: console (with a loud color alert) + a persistent local log
file + optional Discord webhook.

DEALS_LOG_PATH (data/deals_found.txt, gitignored) accumulates every deal
ever found, across every run, appended to the moment each one is detected
-- not just at the end of a pass -- so results survive a killed/interrupted
scan and don't require scrolling back through console output to find later.
Each run also appends a ranked (best-profit-first) summary block once it
finishes, so the file itself tells you at a glance which passes found
anything worth acting on.
"""

import os
import time

import requests

import display
from analyzer import Deal, FLIP

DEALS_LOG_PATH = os.path.join(os.path.dirname(__file__), "data", "deals_found.txt")

# Buy orders excluded from the comparison because their listing text reads as
# conditional -- they only pay that price for an item with Strange Parts, a
# Spell, a particular Killstreak, etc. (see conditions.py). They're kept out
# of deal detection deliberately: a plain copy bought from a cheap sell
# listing wouldn't fill them, and treating them as ordinary buy orders is
# what produced fake profit before conditions.py existed.
#
# They aren't worthless, though. Some are genuinely reachable if you already
# hold the right variant, and some are false positives from a keyword
# heuristic. So they get written here instead of being silently dropped --
# a manual-review pile, separate from the real results.
REVIEW_LOG_PATH = os.path.join(os.path.dirname(__file__), "data", "conditional_orders_to_review.txt")


def _revenue_line(deal: Deal) -> str:
    if deal.deal_type == FLIP:
        return f"buy order  : {deal.revenue_keys:.2f} keys  (steamid {deal.buy_order.steamid}) -- instant"
    return f"accepted value : {deal.revenue_keys:.2f} keys  ({deal.revenue_note}) -- NOT instant, find your own buyer"


def _deal_block(deal: Deal) -> str:
    """Plain-text, multi-line description of a deal -- the single source of
    truth for what console output, the log file, and Discord all show, so
    they never drift out of sync with each other."""
    tag = "instant, no fees" if deal.is_same_market else "external market"
    label = "FLIP (instant)" if deal.deal_type == FLIP else "HOLD (you source the buyer)"
    lines = [
        f"{deal.item_name}  [{label}]",
        f"    {_revenue_line(deal)}",
        f"    acquire via: {deal.cost_source_name} ({tag}) -- {deal.cost_keys:.2f} keys",
    ]
    if deal.cost_url:
        lines.append(f"    listing    : {deal.cost_url}")
    lines.append(f"    profit     : {deal.profit_keys:.2f} keys  ({deal.profit_percent:+.1f}%)")
    return "\n".join(lines)


def _rank_line(rank: int, deal: Deal) -> str:
    return (
        f"#{rank}  {deal.item_name}  [{deal.deal_type.upper()}]  "
        f"profit {deal.profit_keys:.2f} keys ({deal.profit_percent:+.1f}%)  "
        f"via {deal.cost_source_name}"
    )


def print_deal(deal: Deal):
    for i, line in enumerate(_deal_block(deal).split("\n")):
        print(f"  * {line}" if i == 0 else f"  {line}")


def alert_deal(deal: Deal):
    """Loud, immediate console notice for the moment a deal is found during
    a scan -- not just buried in the results section once the whole
    (multi-minute) pass finishes. Bold light (bright) green for FLIP, bold
    darker green for HOLD -- same loudness, visually distinct at a glance
    since they're different kinds of commitment (instant vs. not). Plain
    text with no escape codes when output is piped/redirected (see
    display.USE_COLOR)."""
    banner = (
        f">>> DEAL FOUND: {deal.item_name} -- {deal.deal_type.upper()} "
        f"profit {deal.profit_keys:.2f} keys ({deal.profit_percent:+.1f}%) <<<"
    )
    print(display.deal_alert(banner, deal.deal_type))


def append_deal_to_file(deal: Deal, path: str = DEALS_LOG_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"--- {timestamp} ---\n")
        f.write(_deal_block(deal) + "\n\n")


def append_conditional_orders_to_file(item_name: str, orders: list, key_price_in_metal: float,
                                      path: str = REVIEW_LOG_PATH):
    """Record conditional buy orders for an item, with the listing text that
    got them excluded, so the call can be checked by eye.

    The text is what matters here -- it's both the evidence for the exclusion
    and the thing you'd read to decide whether the requirement is one you
    could actually meet."""
    if not orders:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"--- {timestamp}  {item_name} -- {len(orders)} conditional buy order(s) excluded ---\n")
        for order in sorted(orders, key=lambda o: o.total_in_keys(key_price_in_metal), reverse=True):
            price = order.total_in_keys(key_price_in_metal)
            details = " ".join((order.details or "").split()) or "(no listing text)"
            f.write(f"    {price:7.2f} keys  https://backpack.tf/profiles/{order.steamid}\n")
            f.write(f"             \"{details[:300]}\"\n")
        f.write("\n")


def print_ranked_summary(deals: list):
    """Best-to-worst-by-profit summary printed at the end of a run -- the
    console's Results section lists deals in acquisition-source order (see
    analyzer.find_deals), so this is the quick "what actually mattered"
    view without having to scan back through everything above it."""
    if not deals:
        return
    ranked = sorted(deals, key=lambda d: d.profit_keys, reverse=True)
    display.section(f"Top Deals This Run -- ranked by profit ({len(ranked)} total)")
    for i, deal in enumerate(ranked, start=1):
        print(f"  {display.deal_alert(_rank_line(i, deal), deal.deal_type)}")


def append_ranked_summary_to_file(deals: list, path: str = DEALS_LOG_PATH):
    if not deals:
        return
    ranked = sorted(deals, key=lambda d: d.profit_keys, reverse=True)
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"=== RUN SUMMARY {timestamp} -- {len(ranked)} deal(s), ranked best to worst ===\n")
        for i, deal in enumerate(ranked, start=1):
            f.write(_rank_line(i, deal) + "\n")
        f.write("\n")


def _scan_summary_line(items_scanned: int, items_total: int, deal_count: int, interrupted: bool) -> str:
    status = "INTERRUPTED (Ctrl+C)" if interrupted else "complete"
    return (
        f"Scan {status} -- {items_scanned}/{items_total} item(s) checked, "
        f"{deal_count} deal(s) found."
    )


def print_scan_summary(items_scanned: int, items_total: int, deal_count: int, interrupted: bool = False):
    """Fires unconditionally at the end of every pass -- unlike
    print_ranked_summary(), which has nothing to show when there are no
    deals, this always reports how much of the pass actually happened.
    That matters most when interrupted: you get to see, immediately, how
    far the cancelled scan got rather than nothing at all."""
    line = _scan_summary_line(items_scanned, items_total, deal_count, interrupted)
    print(display.rotation_highlight(line) if interrupted else line)


def append_scan_summary_to_file(
    items_scanned: int, items_total: int, deal_count: int, interrupted: bool = False, path: str = DEALS_LOG_PATH
):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"--- {timestamp} {_scan_summary_line(items_scanned, items_total, deal_count, interrupted)} ---\n\n")


def send_discord(webhook_url: str, deal: Deal):
    if not webhook_url:
        return
    tag = "instant, no fees" if deal.is_same_market else "external market"
    label = "FLIP (instant)" if deal.deal_type == FLIP else "HOLD (you source the buyer)"
    if deal.deal_type == FLIP:
        revenue_line = f"Buy order: {deal.revenue_keys:.2f} keys (steamid `{deal.buy_order.steamid}`, instant)"
    else:
        revenue_line = f"Accepted value: {deal.revenue_keys:.2f} keys ({deal.revenue_note}, NOT instant)"
    content = (
        f"**{deal.item_name}** [{label}] -- profit **{deal.profit_keys:.2f} keys "
        f"({deal.profit_percent:+.1f}%)**\n"
        f"{revenue_line}\n"
        f"Acquire via {deal.cost_source_name} ({tag}): {deal.cost_keys:.2f} keys"
    )
    try:
        requests.post(webhook_url, json={"content": content}, timeout=10)
    except requests.RequestException as exc:
        print(f"[warn] failed to send Discord notification: {exc}")

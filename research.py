"""Deep-dive an item -- or a whole family of them: is what it's selling for
today cheap, historically?

The scanner answers a narrow question fast -- can I buy this and immediately
fill a standing buy order at a profit. This answers a slower, different one:
for an item (or every variant of one) I'm interested in, what has it been
worth over time, what is it worth now, and is the current asking price a good
entry?

    python research.py "Burning Flames Team Captain"
    python research.py "Isotope Scattergun" --survey        # every variant, no waiting
    python research.py "Isotope Scattergun" --all           # every variant, in depth
    python research.py Scattergun --all --include Isotope --exclude "Battle Scarred"
    python research.py Scattergun --effects                 # list every priced effect

**Family mode** (`--survey` / `--all`) is the answer to "research all the
Isotope Scatterguns" -- one item name is really dozens of separately-priced
things once war paints, wears and craftability are counted, and no single
lookup covers them. Variant names are discovered from three catalogs at once
(backpack.tf's price schema plus whatever mannco.store and quicksell.store
actually have in stock), because the schema alone would find nothing: it
prices no Unusual weapons at all. `--include` / `--exclude` narrow that set
by any text in the name -- a wear, a paint, an effect, "Non-Craftable".

What it pulls together, per variant:

  - backpack.tf price history (/IGetPriceHistory/v1) -- the actual point of
    the exercise. Confirmed live: a Burning Flames Team Captain returns 17
    points running from 2012 to 2026.
  - backpack.tf's current suggested value, and how stale it is.
  - Live classifieds: the highest non-conditional buy order (what someone
    will pay right now), the cheapest sell listing (what you'd pay), and how
    long each has been sitting there.
  - Cross-market asks from every configured sell source (mannco.store,
    quicksell.store), fees included.
  - Steam Community Market, where it means anything -- see the caveat in
    steam_market.py, which is a big one for Unusuals.

Historical values arrive in mixed currencies: old points are quoted in USD,
newer ones in keys or metal. Only the keys-denominated ones are directly
comparable to a price today, so those drive the percentile and the verdict,
and the rest are reported separately rather than converted through an
exchange rate this project has no historical record of.

Every run is also written to data/research/<item>.txt, since a family sweep
prints more than a terminal scrollback usefully holds.
"""

import argparse
import csv
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import List, Optional

import requests

import display
import keyprices
import main as scanner
import neterrors
import steam_market
from config import load_config
from conditions import is_conditional
from effects import PARTICLE_ID_TO_NAME
from qualities import QUALITY_ID_TO_NAME
from sources.backpacktf import BackpackTF
from sources.bptf_prices import BackpackPrices

HISTORY_URL = "https://api.backpack.tf/api/IGetPriceHistory/v1"
REPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "research")

# A family sweep is bounded by the rate limit, not by patience: each variant
# costs a classifieds snapshot and (if priced) a history call, at
# BPTF_REQUEST_DELAY_SECONDS apiece. 12 is about 4 minutes on the free tier.
DEFAULT_MAX_VARIANTS = 12
# Floor on request spacing during a sweep -- see _research_family for why
# the configured 10.5s isn't enough once a run makes dozens of requests.
FAMILY_MIN_REQUEST_DELAY = 12.0


@dataclass
class HistoryPoint:
    timestamp: int
    value: float
    value_high: Optional[float]
    currency: str

    @property
    def age_days(self) -> float:
        return (time.time() - self.timestamp) / 86400


@dataclass
class HistorySummary:
    """The parts of a price history worth carrying into a comparison table."""
    points: int = 0
    last_date: str = ""
    last_age_days: Optional[float] = None
    last_keys: Optional[float] = None
    low: Optional[float] = None
    median: Optional[float] = None
    high: Optional[float] = None
    percentile: Optional[float] = None


@dataclass
class VariantReport:
    """One row of the family comparison -- and everything the detail block
    printed for that variant, so the summary doesn't refetch anything."""
    name: str
    stocked_on: List[str] = field(default_factory=list)
    suggested_keys: Optional[float] = None
    suggested_age_days: Optional[float] = None
    ask_keys: Optional[float] = None
    ask_source: str = ""
    ask_url: str = ""
    bid_keys: Optional[float] = None
    bid_age_days: Optional[float] = None
    history: Optional[HistorySummary] = None
    deep: bool = False
    note: str = ""

    @property
    def spread(self) -> Optional[float]:
        """Best live buy order minus cheapest ask -- positive means someone
        is already bidding more than it costs to acquire."""
        if self.ask_keys is None or self.bid_keys is None:
            return None
        return self.bid_keys - self.ask_keys


@dataclass
class Variant:
    """A distinct, separately-priced thing matching the query."""
    name: str
    candidate: object          # PriceCandidate, real or synthetic
    stocked_on: List[str] = field(default_factory=list)
    priced_by_bptf: bool = False
    cached_ask: Optional[float] = None   # cheapest cached cross-market ask, keys
    cached_source: str = ""              # which market that ask came from


def fetch_history(api_key: str, base_item: str, quality: str, priceindex: str,
                  craftable: bool = True, throttle=None) -> List[HistoryPoint]:
    # This endpoint shares the account's 6-requests/60s budget with the
    # classifieds snapshot, so a family sweep has to pace it too -- see
    # BackpackTF.throttle.
    if throttle is not None:
        throttle()
    params = {
        "key": api_key,
        "appid": 440,
        "item": base_item,
        "quality": quality,
        "priceindex": priceindex,
        "tradable": "Tradable",
        "craftable": "Craftable" if craftable else "Non-Craftable",
    }
    resp = requests.get(HISTORY_URL, params=params, timeout=30)
    resp.raise_for_status()
    response = (resp.json() or {}).get("response", {})
    if not response.get("success"):
        raise RuntimeError(response.get("message") or "price history unavailable")
    points = []
    for row in response.get("history") or []:
        try:
            points.append(
                HistoryPoint(
                    timestamp=int(row.get("timestamp") or 0),
                    value=float(row.get("value") or 0),
                    value_high=float(row["value_high"]) if row.get("value_high") else None,
                    currency=str(row.get("currency") or ""),
                )
            )
        except (TypeError, ValueError):
            continue
    points.sort(key=lambda p: p.timestamp)
    return points


def find_candidates(candidates, query: str, quality: Optional[str] = None):
    """Every priced entry whose name matches `query`, best match first.

    Exact (case-insensitive) matches win outright; otherwise this falls back
    to substring matching so a partial name like "Patriot Peak" finds every
    effect of it. That fallback is the normal case for the "show me the whole
    market for this hat" use, not an error path."""
    q = query.strip().lower()
    exact = [c for c in candidates if c.item_name.lower() == q]
    if exact:
        matches = exact
    else:
        matches = [c for c in candidates if q in c.item_name.lower()]
        if not matches:
            # Last resort: match the base item, so "Scattergun" finds every
            # Unusual Scattergun even though none is named just that.
            matches = [c for c in candidates if q in c.base_item.lower()]
    if quality:
        want = quality.strip().lower()
        matches = [c for c in matches
                   if QUALITY_ID_TO_NAME.get(c.quality_id, "").lower() == want]
    # Priciest first -- for a hat with many effects, the expensive ones are
    # the ones a "which should I buy" question is usually about.
    matches.sort(key=lambda c: c.price_value, reverse=True)
    return matches


def synthetic_candidate(query: str):
    """A PriceCandidate for an item backpack.tf doesn't price.

    Necessary, not a nicety: backpack.tf's community schema prices **no
    Unusual weapons at all** -- checked across the whole feed, the four
    weapon effects (Hot, Isotope, Cool, Energy Orb) appear on zero items, and
    Scattergun carries only Unique and Strange entries. So "Isotope
    Scattergun" has no suggested value and no price history to fetch, while
    still being a real item with live listings. Without this, researching one
    would just report that it doesn't exist.

    The name is parsed the same way discovery.py builds one, in reverse: an
    optional "Non-Craftable" prefix, then either a known particle effect
    (making it Unusual) or a quality word."""
    from sources.bptf_prices import PriceCandidate

    name = query.strip()
    craftable = True
    if name.lower().startswith("non-craftable "):
        craftable = False
        name = name[len("non-craftable "):].strip()

    # Longest effect name first, so "Cool" can't shadow something longer that
    # merely starts with it.
    for pid, effect in sorted(PARTICLE_ID_TO_NAME.items(), key=lambda kv: -len(kv[1])):
        if name.lower().startswith(effect.lower() + " "):
            return PriceCandidate(
                item_name=query.strip(), base_item=name[len(effect):].strip(),
                quality_id=5, is_unusual=True, price_value=0.0, price_currency="",
                last_update=0, craftable=craftable, priceindex=str(pid),
            )

    for qid, prefix in QUALITY_ID_TO_NAME.items():
        if prefix and name.lower().startswith(prefix.lower() + " "):
            return PriceCandidate(
                item_name=query.strip(), base_item=name[len(prefix):].strip(),
                quality_id=qid, is_unusual=False, price_value=0.0, price_currency="",
                last_update=0, craftable=craftable, priceindex="0",
            )

    return PriceCandidate(
        item_name=query.strip(), base_item=name, quality_id=6, is_unusual=False,
        price_value=0.0, price_currency="", last_update=0, craftable=craftable,
        priceindex="0",
    )


# ---------------------------------------------------------------------------
# Family discovery
# ---------------------------------------------------------------------------

def _terms(query: str) -> List[str]:
    """Query words as word-start patterns.

    Anchored at the front of a word, which is not pedantry: a bare substring
    test for "team" matches "S-team-ing Mean Captain", and a sweep for "Team
    Captain" duly reported a Steaming Mean Captain as one. Only the front is
    anchored, so "scattergun" still matches "Scatterguns" and "tested"
    matches "Field-Tested"."""
    return [re.compile(r"\b" + re.escape(t))
            for t in re.split(r"\s+", query.strip().lower()) if t]


def _alternatives(value: str) -> List[str]:
    """One --include/--exclude value split into OR alternatives on commas.

    Wear is the case that forces this: "the Minimal Wear and Factory New
    ones" is a single condition with two acceptable answers, and no amount of
    ANDed flags expresses it -- --include "Minimal Wear" --include "Factory
    New" asks for a name that is somehow both."""
    return [part.strip().lower() for part in value.split(",") if part.strip()]


def _name_matches(name: str, terms, include: List[str], exclude: List[str]) -> bool:
    """Every query word appears in the name, in any order.

    "Isotope Scattergun" has to match "Isotope Bomber Soul Scattergun
    (Field-Tested)" -- the war paint's name sits *between* the two words the
    query gives, so a whole-phrase test finds nothing at all. What's between
    them is free.

    --include/--exclude are plain substrings on top, so a multi-word phrase
    like "Field-Tested" or "Non-Craftable" filters exactly as written. Each
    flag is ANDed with the others; commas inside one flag are ORed."""
    low = name.lower()
    if not all(t.search(low) for t in terms):
        return False
    for inc in include:
        if not any(alt in low for alt in _alternatives(inc)):
            return False
    for exc in exclude:
        if any(alt in low for alt in _alternatives(exc)):
            return False
    return True


def _cached_ask_keys(cfg, name: str, sell_sources):
    """(cheapest ask in keys, source name) from the *already cached* indexes,
    or (None, "").

    Free -- these are dict lookups into price lists the last scan built, no
    requests -- which is what makes a survey of 300 variants instant while a
    deep pass on 12 takes minutes. The source is carried along because an
    item stocked on both markets is only worth acquiring from the cheaper
    one, and "which one" is the actionable half."""
    best, best_source = None, ""
    for source in sell_sources:
        try:
            quote = source.get_sell_price(name, may_wait=False)
        except Exception:
            continue
        if quote is None:
            continue
        keys = quote.price_keys if quote.price_keys is not None else (
            quote.price_usd / cfg.key_price_usd if cfg.key_price_usd else None)
        if keys and keys > 0 and (best is None or keys < best):
            best, best_source = keys, source.name
    return best, best_source


def _the_key(name: str) -> str:
    """A name with the word "The" and spacing normalised away."""
    return re.sub(r"\s+", " ", re.sub(r"\bthe\b", "", name.lower())).strip()


def _merge_the_aliases(variants: List[Variant]) -> List[Variant]:
    """Collapse "Isotope Bomb Carrier Scattergun" and "Isotope The Bomb
    Carrier Scattergun" into one row.

    The two markets disagree about the leading "The" item by item, so
    sources/mannco.py indexes both spellings on purpose -- which is right for
    a lookup and wrong for a listing, where it doubled a 115-variant sweep
    into 115 rows of the same 60-odd items. No two distinct TF2 items differ
    only by that word, so merging is safe; the shorter spelling wins and the
    cheaper price survives."""
    merged: dict = {}
    for variant in sorted(variants, key=lambda v: (len(v.name), v.name)):
        key = _the_key(variant.name)
        kept = merged.get(key)
        if kept is None:
            merged[key] = variant
            continue
        kept.stocked_on.extend(variant.stocked_on)
        if variant.cached_ask is not None and (
            kept.cached_ask is None or variant.cached_ask < kept.cached_ask
        ):
            kept.cached_ask, kept.cached_source = variant.cached_ask, variant.cached_source
        # A spelling backpack.tf actually prices is worth more than the
        # shorter one -- it's the only one with a history to fetch.
        if variant.priced_by_bptf and not kept.priced_by_bptf:
            kept.candidate, kept.priced_by_bptf = variant.candidate, True
    return list(merged.values())


def collect_variants(cfg, candidates, sell_sources, query: str, quality: Optional[str],
                     include: List[str], exclude: List[str],
                     min_keys: Optional[float], max_keys: Optional[float]) -> List[Variant]:
    """Every distinct variant matching the query, from all catalogs at once.

    Three sources of names, and all three are needed. backpack.tf's schema
    knows what's *priced*; the stores know what's actually *for sale*, which
    for Unusual weapons is the only record that exists. An item can appear in
    one, two or all three."""
    terms = _terms(query)
    want_quality = quality.strip().lower() if quality else None

    by_name: dict = {}
    schema_by_name = {}
    for c in candidates:
        schema_by_name.setdefault(c.item_name, c)
        if want_quality and QUALITY_ID_TO_NAME.get(c.quality_id, "").lower() != want_quality:
            continue
        if _name_matches(c.item_name, terms, include, exclude):
            by_name[c.item_name] = Variant(name=c.item_name, candidate=c, priced_by_bptf=True)

    for source in sell_sources:
        try:
            names = source.stocked_names()
        except Exception as exc:
            print(f"  [{source.name}] couldn't enumerate stock -- {neterrors.describe(exc)}")
            continue
        for name in names:
            if not _name_matches(name, terms, include, exclude):
                continue
            variant = by_name.get(name)
            if variant is None:
                candidate = schema_by_name.get(name)
                if want_quality:
                    # A store name carries no quality field, so this can only
                    # be honoured for variants the schema also knows. Rather
                    # than guess, skip -- an unfiltered extra row would
                    # silently defeat the flag the user asked for.
                    if candidate is None or (
                        QUALITY_ID_TO_NAME.get(candidate.quality_id, "").lower() != want_quality
                    ):
                        continue
                variant = Variant(
                    name=name,
                    candidate=candidate or synthetic_candidate(name),
                    priced_by_bptf=candidate is not None,
                )
                by_name[name] = variant
            variant.stocked_on.append(source.name)

    variants = list(by_name.values())
    for v in variants:
        v.cached_ask, v.cached_source = _cached_ask_keys(cfg, v.name, sell_sources)
    variants = _merge_the_aliases(variants)

    if min_keys is not None:
        variants = [v for v in variants if v.cached_ask is None or v.cached_ask >= min_keys]
    if max_keys is not None:
        variants = [v for v in variants if v.cached_ask is None or v.cached_ask <= max_keys]

    # Cheapest first. The scanner's ordering (priciest first) suits "which
    # effect of this hat is the good one"; a family sweep is a buying
    # question, so the entries you might actually take come first and the
    # --max-variants cut falls on the ones you wouldn't.
    variants.sort(key=lambda v: (
        v.cached_ask is None,
        v.cached_ask if v.cached_ask is not None else 0.0,
        -getattr(v.candidate, "price_value", 0.0),
        v.name,
    ))
    return variants


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def _keys_history(points: List[HistoryPoint]) -> List[HistoryPoint]:
    return [p for p in points if p.currency == "keys" and p.value > 0]


def _percentile_of(value: float, series: List[float]) -> float:
    """Where `value` sits within `series`, 0-100. 0 means cheaper than every
    historical point, 100 dearer than all of them."""
    if not series:
        return float("nan")
    below = sum(1 for v in series if v < value)
    return below / len(series) * 100


def print_history(points: List[HistoryPoint], current_keys: Optional[float]) -> HistorySummary:
    display.section("Price history (backpack.tf suggested values over time)")
    summary = HistorySummary(points=len(points))
    if not points:
        print("  no history recorded for this item")
        return summary

    keyed = _keys_history(points)
    other = [p for p in points if p not in keyed]
    print(f"  {len(points)} recorded point(s), "
          f"{time.strftime('%Y-%m-%d', time.localtime(points[0].timestamp))} to "
          f"{time.strftime('%Y-%m-%d', time.localtime(points[-1].timestamp))}")
    if other:
        # Not converted: this project keeps no historical key/USD rate, and
        # inventing one would quietly fabricate the very trend being judged.
        print(f"  ({len(other)} early point(s) quoted in "
              f"{', '.join(sorted({p.currency for p in other}))} -- shown below but "
              f"excluded from the comparison, no historical exchange rate to convert them)")

    for p in points[-12:]:
        when = time.strftime("%Y-%m-%d", time.localtime(p.timestamp))
        band = f" - {p.value_high:.2f}" if p.value_high and p.value_high != p.value else ""
        marker = "  " if p.currency == "keys" else " *"
        print(f"   {marker} {when}  {p.value:.2f}{band} {p.currency}")

    if not keyed:
        return summary
    values = [p.value for p in keyed]
    last = keyed[-1]
    summary.low, summary.high = min(values), max(values)
    summary.median = statistics.median(values)
    summary.last_keys = last.value
    summary.last_date = time.strftime('%Y-%m-%d', time.localtime(last.timestamp))
    summary.last_age_days = last.age_days
    print()
    print(f"  in keys: low {summary.low:.2f}  median {summary.median:.2f}  "
          f"high {summary.high:.2f}  latest {summary.last_keys:.2f}")
    # "When was this last worth re-checking" is its own signal: a suggested
    # value that hasn't moved in two years is a much weaker reference point
    # than one that moved last week, and nothing else in the report says so.
    print(f"  last change recorded {summary.last_date} "
          f"({summary.last_age_days:.0f} days ago) at {summary.last_keys:.2f} keys")
    # Guarded rather than assumed positive. A malformed 0-key listing that
    # reached here once didn't merely add a wrong line -- it inverted the
    # verdict, reporting a ~1000-key item as "cheaper than 100% of recorded
    # points". Callers filter those out now (see research_one), but this is
    # the number someone acts on, so it refuses nonsense on its own too.
    if current_keys is not None and current_keys > 0:
        pct = _percentile_of(current_keys, values)
        summary.percentile = pct
        cheaper_than = 100 - pct
        print(display.rotation_highlight(
            f"  today's cheapest ask ({current_keys:.2f} keys) sits at the "
            f"{_ordinal(pct)} percentile of that history -- cheaper than "
            f"{cheaper_than:.0f}% of recorded points"
        ))
    return summary


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def _suggested_keys(cfg, candidate) -> Optional[float]:
    if not candidate.price_value:
        return None
    if candidate.price_currency == "keys":
        return candidate.price_value
    return candidate.price_value / cfg.key_price_ref if cfg.key_price_ref else None


def _age_days(timestamp) -> Optional[float]:
    if not timestamp:
        return None
    return (time.time() - float(timestamp)) / 86400


def _ordinal(value: float) -> str:
    n = int(round(value))
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _rate_limited(exc) -> bool:
    response = getattr(exc, "response", None)
    return response is not None and getattr(response, "status_code", None) == 429


def _with_retry(call, label: str):
    """Run `call`, and on a backpack.tf 429 wait out the window and try once
    more.

    A family sweep is long enough that losing a variant's entire live-market
    section to one rate-limited request is a real loss, and it happens: the
    price-schema fetch is not paced by the classifieds client, so a sweep can
    start one request over budget and stay there."""
    try:
        return call()
    except Exception as exc:
        if not _rate_limited(exc):
            raise
        print(f"    [{label}] rate-limited by backpack.tf -- waiting 60s to retry once")
        time.sleep(60)
        return call()


def _ago(days: Optional[float]) -> str:
    if days is None:
        return "unknown age"
    if days < 1:
        return f"{days * 24:.0f}h ago"
    return f"{days:.0f}d ago"


def survey_one(cfg, variant: Variant) -> VariantReport:
    """One row, no network at all -- cached store indexes plus the price
    schema already in memory."""
    report = VariantReport(
        name=variant.name,
        stocked_on=list(dict.fromkeys(variant.stocked_on)),
        suggested_keys=_suggested_keys(cfg, variant.candidate),
        suggested_age_days=_age_days(getattr(variant.candidate, "last_update", 0)),
        ask_keys=variant.cached_ask,
        ask_source=variant.cached_source,
    )
    if not variant.priced_by_bptf:
        report.note = "unpriced by bptf"
    return report


def research_one(cfg, bptf, candidate, sell_sources, unpriced=False,
                 stocked_on=None, use_steam=True) -> VariantReport:
    qname = QUALITY_ID_TO_NAME.get(candidate.quality_id, str(candidate.quality_id))
    display.header(candidate.item_name)
    display.line("quality", f"{qname}{'' if candidate.craftable else ' (Non-Craftable)'}")

    suggested_keys = _suggested_keys(cfg, candidate)
    age_days = _age_days(candidate.last_update)
    report = VariantReport(
        name=candidate.item_name,
        stocked_on=list(dict.fromkeys(stocked_on or [])),
        suggested_keys=suggested_keys,
        suggested_age_days=age_days,
        deep=True,
    )
    # Parenthesised deliberately: written without the brackets, the age note
    # binds to the "unpriced" branch alone and silently disappears from every
    # item that actually has a price -- which is exactly the item you wanted
    # to know the age of.
    value_text = f"{suggested_keys:.2f} keys" if suggested_keys else "unpriced"
    if age_days is not None:
        value_text += f"   (last repriced {_ago(age_days)})"
    display.line("backpack.tf value", value_text)

    # --- what it costs and what it fetches, right now ---
    display.section("Live market")
    asks = []   # (source, keys, url)
    best_bid = None
    try:
        best_buy, best_sell, conditional = _with_retry(
            lambda: bptf.get_best_orders(
                candidate.item_name, cfg.key_price_ref, craftable=candidate.craftable
            ),
            "classifieds",
        )
        if best_buy is not None:
            best_bid = best_buy.total_in_keys(cfg.key_price_ref)
            report.bid_keys = best_bid
            report.bid_age_days = _age_days(best_buy.listed_at)
            display.line("highest buy order",
                         f"{best_bid:.2f} keys  (steamid {best_buy.steamid}, "
                         f"listed {_ago(report.bid_age_days)})")
        else:
            display.line("highest buy order", "none live right now")
        if conditional:
            # Same exclusion the scanner makes -- these pay more but only for
            # a spelled/parted/killstreak copy, so they are not a price for
            # the plain item (see conditions.py).
            top = max(o.total_in_keys(cfg.key_price_ref) for o in conditional)
            display.line(
                "conditional orders",
                f"{len(conditional)} excluded, up to {top:.2f} keys "
                f"-- they want spells/parts/killstreak, not a plain copy",
            )
        sell_keys = best_sell.total_in_keys(cfg.key_price_ref) if best_sell else 0.0
        if best_sell is not None and sell_keys > 0:
            asks.append(("backpack.tf", sell_keys,
                         f"https://backpack.tf/profiles/{best_sell.steamid}"))
            display.line("cheapest sell listing",
                         f"{sell_keys:.2f} keys  (backpack.tf, listed "
                         f"{_ago(_age_days(best_sell.listed_at))})")
        elif best_sell is not None:
            # A 0-key listing is malformed, not free -- the scanner drops
            # these too (see analyzer.py's `usable` filter).
            display.line("cheapest sell listing", "listed at 0 keys -- malformed, ignored")
        else:
            display.line("cheapest sell listing", "none live on backpack.tf")
    except Exception as exc:
        display.line("classifieds", f"FAILED -- {neterrors.describe(exc)}", ok=False)

    for source in sell_sources:
        try:
            quote = source.get_sell_price(candidate.item_name, may_wait=True)
        except Exception as exc:
            display.line(source.name, f"FAILED -- {neterrors.describe(exc)}", ok=False)
            continue
        if quote is None:
            display.line(source.name, "not in stock")
            continue
        cost = quote.price_keys if quote.price_keys is not None else (
            quote.price_usd / cfg.key_price_usd if cfg.key_price_usd else None)
        if cost is None:
            continue
        asks.append((source.name, cost, quote.url))
        fee = " (fees included)" if quote.fee_percent or quote.fee_flat_usd else ""
        display.line(source.name, f"{cost:.2f} keys{fee}")

    if use_steam and cfg.steam_market_enabled:
        steam = steam_market.lookup(candidate, cfg)
        if steam is not None:
            display.line("Steam Market", steam.describe())

    current_ask = min((k for _, k, _ in asks), default=None)
    if asks:
        cheapest = min(asks, key=lambda a: a[1])
        report.ask_keys, report.ask_source, report.ask_url = (
            cheapest[1], cheapest[0], cheapest[2])
        display.section("Where to buy")
        for name, keys, url in sorted(asks, key=lambda a: a[1]):
            mark = ">>" if name == cheapest[0] else "  "
            print(f"  {mark} {name:<16} {keys:8.2f} keys   {url}")
        if best_bid is not None:
            spread = best_bid - cheapest[1]
            verdict = "instantly flippable" if spread > 0 else "no instant flip"
            print(f"     spread vs. best buy order: {spread:+.2f} keys ({verdict})")

    if unpriced:
        # The history API keys on the same (item, quality, priceindex) that
        # the price schema does, so an item the schema doesn't carry has no
        # history either -- asking anyway just spends a request to get an
        # HTTP 400 back. Confirmed live.
        display.section("Price history")
        print("  none -- backpack.tf doesn't price this item, so it has no recorded "
              "history to compare against.")
        print("  The live figures above are the whole picture for it.")
        report.note = "unpriced by bptf"
        return report

    try:
        history = _with_retry(
            lambda: fetch_history(
                cfg.bptf_api_key, candidate.base_item,
                QUALITY_ID_TO_NAME.get(candidate.quality_id, ""),
                candidate.priceindex, candidate.craftable, throttle=bptf.throttle,
            ),
            "price history",
        )
    except Exception as exc:
        display.section("Price history")
        print(f"  unavailable -- {neterrors.describe(exc)}")
        return report
    report.history = print_history(history, current_ask)
    return report


def _short(text: str, width: int) -> str:
    # ASCII "..." rather than an ellipsis character: this prints to a Windows
    # console whose default code page mangles anything outside cp1252, and a
    # replacement glyph in the middle of every truncated item name is worse
    # than three dots.
    return text if len(text) <= width else text[:width - 3] + "..."


def _source_label(name: str) -> str:
    """"mannco.store" -> "mannco" -- the host is the only distinguishing part
    and the table is already wide."""
    return name.split(".")[0]


def print_summary(reports: List[VariantReport], deep: bool, log: Optional[dict] = None):
    if not reports:
        return
    log = log or {}
    priors = {r.name: _prior_observation(log, r.name, r.ask_keys) for r in reports}
    # Only widens the table once there's something to put in it -- on a first
    # run every cell would be empty.
    show_prior = any(priors.values())
    display.header(f"Comparison -- {len(reports)} variant(s)")
    name_w = 54
    header = f"  {'variant':<{name_w}} {'ask':>8} {'from':<10}"
    if deep:
        header += f" {'best bid':>9} {'spread':>8} {'vs.hist':>8} {'last move':>11}"
    else:
        header += f" {'bptf value':>11} {'repriced':>10}"
    if show_prior:
        header += f" {'first seen':>14}"
    print(header)
    print("  " + "-" * (len(header) - 2))

    def sort_key(r: VariantReport):
        # Cheap relative to its own history first, then simply cheap. A
        # variant with no history to judge against can't be ranked on the
        # first, so it sorts after everything that can -- absent evidence is
        # not evidence of a bargain.
        pct = r.history.percentile if r.history and r.history.percentile is not None else None
        return (pct is None, pct if pct is not None else 0.0,
                r.ask_keys is None, r.ask_keys if r.ask_keys is not None else 0.0)

    for r in sorted(reports, key=sort_key if deep else
                    (lambda r: (r.ask_keys is None, r.ask_keys or 0.0))):
        ask = f"{r.ask_keys:8.2f}" if r.ask_keys is not None else "       -"
        src = _short(_source_label(r.ask_source) if r.ask_source else
                     ",".join(_source_label(s) for s in r.stocked_on) or "-", 10)
        row = f"  {_short(r.name, name_w):<{name_w}} {ask} {src:<10}"
        if deep:
            bid = f"{r.bid_keys:9.2f}" if r.bid_keys is not None else "        -"
            spread = f"{r.spread:+8.2f}" if r.spread is not None else "       -"
            pct = (f"{r.history.percentile:7.0f}%"
                   if r.history and r.history.percentile is not None else "       -")
            moved = (f"{r.history.last_date:>11}"
                     if r.history and r.history.last_date else "          -")
            row += f" {bid} {spread} {pct} {moved}"
        else:
            val = f"{r.suggested_keys:11.2f}" if r.suggested_keys is not None else "          -"
            age = (f"{r.suggested_age_days:9.0f}d"
                   if r.suggested_age_days is not None else "         -")
            row += f" {val} {age}"
        if show_prior:
            row += f" {priors.get(r.name, ''):>14}"
        flippable = r.spread is not None and r.spread > 0
        print(display.flip_alert(row) if flippable else row)

    if show_prior:
        print()
        print("  'first seen' is the oldest ask this tool recorded for that variant and "
              "how it has moved since")
        print(f"  -- built up run by run in {os.path.relpath(PRICE_LOG_PATH)}, "
              f"not fetched from anywhere.")

    if deep:
        flips = [r for r in reports if r.spread is not None and r.spread > 0]
        if flips:
            print()
            print(display.flip_alert(
                f"  {len(flips)} variant(s) have a live buy order above the cheapest ask "
                f"-- highlighted above."))
        print()
        print("  'vs.hist' is where today's cheapest ask sits in that variant's own")
        print("  price history (0% = cheaper than every point ever recorded, 100% =")
        print("  dearer than all of them). 'last move' is when backpack.tf last")
        print("  changed its suggested value -- an old date means a weak reference.")
    else:
        print()
        print("  Survey only: cached store prices, no live classifieds and no history.")
        print("  Re-run with --all to price the shortlist against buy orders and history.")


# ---------------------------------------------------------------------------
# Output capture
# ---------------------------------------------------------------------------

PRICE_LOG_PATH = os.path.join(REPORT_DIR, "price_log.csv")


def _load_price_log() -> dict:
    """{item name: [(unix_ts, ask_keys), ...]} recorded by previous runs.

    This exists because for some items no retrospective data is available to
    fetch at any price. backpack.tf's price feed carries no war-painted
    weapons whatsoever -- 29 "War Paint" entries across the whole schema,
    every one of them a case or a key -- so an Isotope war paint has no
    suggested value, no history, and nothing to take a percentile against.
    Recording what each sweep saw is the only way that series ever comes into
    existence; it starts empty and is worth something a week later."""
    log: dict = {}
    if not os.path.exists(PRICE_LOG_PATH):
        return log
    try:
        with open(PRICE_LOG_PATH, "r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    ask = float(row["ask_keys"])
                    ts = float(row["timestamp"])
                except (TypeError, ValueError, KeyError):
                    continue
                if ask > 0:
                    log.setdefault(row.get("item", ""), []).append((ts, ask))
    except OSError:
        return {}
    for series in log.values():
        series.sort()
    return log


def _append_price_log(reports: List[VariantReport]):
    rows = [r for r in reports if r.ask_keys or r.bid_keys]
    if not rows:
        return
    exists = os.path.exists(PRICE_LOG_PATH)
    try:
        os.makedirs(os.path.dirname(PRICE_LOG_PATH), exist_ok=True)
        with open(PRICE_LOG_PATH, "a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            if not exists:
                writer.writerow(["timestamp", "date", "item", "ask_keys",
                                 "ask_source", "bid_keys", "suggested_keys"])
            now = time.time()
            for r in rows:
                writer.writerow([
                    f"{now:.0f}", time.strftime("%Y-%m-%d %H:%M", time.localtime(now)),
                    r.name,
                    f"{r.ask_keys:.4f}" if r.ask_keys is not None else "",
                    r.ask_source,
                    f"{r.bid_keys:.4f}" if r.bid_keys is not None else "",
                    f"{r.suggested_keys:.4f}" if r.suggested_keys is not None else "",
                ])
    except OSError as exc:
        print(f"  (couldn't write {PRICE_LOG_PATH}: {exc})")


def _prior_observation(log: dict, name: str, ask_now: Optional[float]) -> str:
    """Short "what this cost the first time it was seen" note, or ""."""
    series = log.get(name) or []
    if not series:
        return ""
    ts, ask = series[0]
    days = (time.time() - ts) / 86400
    age = "<1d" if days < 1 else f"{days:.0f}d"
    change = (ask_now - ask) / ask * 100 if ask_now and ask_now > 0 else 0.0
    # A "+0%" against an observation from ten minutes ago is noise dressed as
    # a finding -- the column earns its width only once something moved.
    if abs(change) < 0.5:
        return f"{ask:.1f} {age}"
    return f"{ask:.1f} {age} {change:+.0f}%"


_ANSI = re.compile(r"\033\[[0-9;]*m")


class _Tee:
    """Mirrors stdout into a report file, colour codes stripped.

    display.py decides on colour once at import time from whether stdout is a
    terminal, so it can't know about this -- and a family sweep prints more
    than a scrollback usefully holds, which is why the file exists at all."""

    def __init__(self, stream, handle):
        self._stream = stream
        self._handle = handle

    def write(self, text):
        self._stream.write(text)
        self._handle.write(_ANSI.sub("", text))
        return len(text)

    def flush(self):
        self._stream.flush()
        self._handle.flush()

    def isatty(self):
        return self._stream.isatty()

    def __getattr__(self, item):
        return getattr(self._stream, item)


def _report_path(query: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", query.strip().lower()).strip("_") or "research"
    return os.path.join(REPORT_DIR, f"{slug}.txt")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def research(cfg, query: str, quality: Optional[str], effect_list: bool, limit: int,
             family: bool = False, survey: bool = False, include=None, exclude=None,
             max_variants: int = DEFAULT_MAX_VARIANTS, min_keys=None, max_keys=None,
             use_steam: bool = True, record: bool = True):
    include = list(include or [])
    exclude = list(exclude or [])
    bptf = BackpackTF(cfg.bptf_api_key, cfg.bptf_token, cfg.bptf_request_delay_seconds)
    bptf_prices = BackpackPrices(cfg.bptf_api_key, cfg.bptf_token)
    # Research is interactive, so no source is allowed to go and rebuild a
    # price list mid-query -- quicksell's full walk takes about nine minutes,
    # which is not something to spring on someone who asked one question.
    # Whatever the last scan cached is used as-is; a stale or missing list
    # costs one line of the report, not the report.
    from dataclasses import replace as _replace
    cached_only = _replace(cfg, quicksell_price_refresh_seconds=float("inf"),
                           mannco_price_refresh_seconds=float("inf"))
    sell_sources = []
    if cfg.mannco_api_key:
        sell_sources.append(scanner._build_mannco(cached_only))
    quicksell = scanner._build_quicksell(cached_only)
    if quicksell is not None:
        sell_sources.append(quicksell)

    display.header(f"Market research -- {query}")
    # Filters describe a *set*, so passing one without a mode is a request
    # for family mode -- and the alternative is worse than magic: they'd be
    # silently ignored on the single-item path, which looks like the filter
    # not working rather than the mode not being on.
    if (include or exclude or min_keys is not None or max_keys is not None) and not (
        family or survey
    ):
        survey = True
        print("  (filters describe a set, so this is running as --survey; "
              "add --all for the deep pass)")
    if include or exclude:
        if include:
            print(f"  must contain: {', '.join(include)}")
        if exclude:
            print(f"  excluding:    {', '.join(exclude)}")

    print("  fetching backpack.tf price schema...", end="", flush=True)
    candidates = bptf_prices.get_candidates()
    print(" done")

    # Key price live, same as a scan -- everything below is denominated in
    # keys, so a stale rate would skew the whole report. Resolved before
    # anything is priced, including the cached cross-market asks that decide
    # which variants make the shortlist.
    opening = keyprices.gather_key_quotes(cfg, bptf, sell_sources)
    cfg = keyprices.resolve_live_rates(cfg, opening)
    keyprices.reprice(opening, cfg)
    scanner._apply_key_price(cfg, sell_sources)
    keyprices.print_live_rates(load_config(), cfg)

    if family or survey:
        return _research_family(cfg, bptf, candidates, sell_sources, query, quality,
                                include, exclude, max_variants, min_keys, max_keys,
                                survey, use_steam, record)

    matches = find_candidates(candidates, query, quality)
    unpriced = False
    if not matches:
        # Not necessarily a typo: backpack.tf prices no Unusual weapons at
        # all, so "Isotope Scattergun" lands here legitimately. Research it
        # from live listings rather than refusing.
        matches = [synthetic_candidate(query)]
        unpriced = True
        print(f"\n  backpack.tf publishes no suggested price for {query!r} "
              f"-- researching live listings only.")
        print("  (Its community pricing covers no Unusual weapons at all, so for those "
              "this is expected, not a typo.)")

        # An unpriced item is very often a *family* rather than one thing --
        # the stores stock "Isotope Bomber Soul Scattergun (Field-Tested)",
        # never a plain "Isotope Scattergun" -- so say so instead of
        # researching a name nobody lists.
        stocked = collect_variants(cfg, candidates, sell_sources, query, quality,
                                   include, exclude, min_keys, max_keys)
        stocked = [v for v in stocked if v.name.lower() != query.strip().lower()]
        if stocked:
            print(f"\n  {len(stocked)} variant(s) of it ARE in stock across "
                  f"{', '.join(s.name for s in sell_sources)}:")
            for v in stocked[:8]:
                price = f"{v.cached_ask:.2f} keys" if v.cached_ask else "price unknown"
                print(f"     {price:>16}   {v.name}")
            if len(stocked) > 8:
                print(f"     ... and {len(stocked) - 8} more")
            print(display.rotation_highlight(
                f'\n  Run:  python research.py "{query}" --survey     '
                f"(all {len(stocked)}, instant, cached prices)"))
            print(display.rotation_highlight(
                f'   or:  python research.py "{query}" --all         '
                f"(top {max_variants} in depth, live buy orders + history)"))

        # A near-miss on the name looks identical to a genuinely unpriced
        # item, and the difference matters a lot -- "Patriot's Peak" finds
        # nothing because the hat is called "Patriot Peak", with no
        # apostrophe. Worth saying so rather than quietly researching an
        # item that doesn't exist.
        import difflib
        close = difflib.get_close_matches(query, [c.item_name for c in candidates], n=5, cutoff=0.75)
        if close:
            print("\n  Did you mean one of these? (they ARE priced by backpack.tf)")
            for name in close:
                print(f"     {name}")

    if not unpriced and (effect_list or len(matches) > 1):
        display.section(f"Priced variants matching {query!r} ({len(matches)} found)")
        for c in matches[:40]:
            qname = QUALITY_ID_TO_NAME.get(c.quality_id, str(c.quality_id))
            keys = c.price_value if c.price_currency == "keys" else c.price_value / cfg.key_price_ref
            age = (time.time() - c.last_update) / 86400 if c.last_update else None
            age_note = f"repriced {age:.0f}d ago" if age is not None else "no date"
            print(f"   {keys:9.2f} keys  {qname:<10} {c.item_name}   ({age_note})")
        if len(matches) > 40:
            print(f"   ... and {len(matches) - 40} more")
        if effect_list:
            return 0
        print()
        print(f"  researching the top {min(limit, len(matches))} by value; "
              f"name one exactly to research just that one, or --all for every variant.")

    log = _load_price_log()
    reports = [research_one(cfg, bptf, candidate, sell_sources, unpriced, use_steam=use_steam)
               for candidate in matches[:limit]]
    if len(reports) > 1:
        print_summary(reports, deep=True, log=log)
    if record:
        _append_price_log(reports)
    return 0


def _research_family(cfg, bptf, candidates, sell_sources, query, quality, include,
                     exclude, max_variants, min_keys, max_keys, survey, use_steam,
                     record=True):
    for source in sell_sources:
        try:
            count = source.get_cached_price_count()
        except Exception as exc:
            print(f"  [{source.name}] cached prices unavailable -- {neterrors.describe(exc)}")
            continue
        if not count:
            print(f"  [{source.name}] has no cached price list yet -- run a scan first, "
                  f"or its variants won't be discovered.")

    variants = collect_variants(cfg, candidates, sell_sources, query, quality,
                                include, exclude, min_keys, max_keys)
    if not variants:
        display.section("No variants found")
        print(f"  Nothing matching {query!r} in backpack.tf's price schema or in any")
        print("  cached store inventory. Every word of the query has to appear in the")
        print("  item's name, so try fewer words, and check spelling against the store")
        print('  ("Patriot Peak" has no apostrophe).')
        return 0

    in_stock = [v for v in variants if v.stocked_on]
    display.section(f"Variants matching {query!r} ({len(variants)} found, "
                    f"{len(in_stock)} in stock now)")

    log = _load_price_log()
    if survey:
        reports = [survey_one(cfg, v) for v in variants]
        print_summary(reports, deep=False, log=log)
        if record:
            _append_price_log(reports)
        return 0

    shortlist = variants[:max_variants]
    # BPTF_REQUEST_DELAY_SECONDS=10.5 puts exactly 6 requests in a 60-second
    # window, which is the free tier's limit rather than under it -- and the
    # price-schema fetch isn't paced by this client, so a sweep can start one
    # over budget and stay there. Confirmed live: the second variant of a
    # two-variant sweep lost its whole live-market section to a 429. A sweep
    # is dozens of requests long, so it buys a margin; a single-item run,
    # which is a couple of requests total, keeps the configured pace.
    if bptf.request_delay_seconds < FAMILY_MIN_REQUEST_DELAY:
        print(f"  pacing backpack.tf at {FAMILY_MIN_REQUEST_DELAY:.1f}s/request for this "
              f"sweep (configured {bptf.request_delay_seconds:.1f}s is exactly at the "
              f"6/60s limit, not under it)")
        bptf.request_delay_seconds = FAMILY_MIN_REQUEST_DELAY
    # Two rate-limited calls per priced variant (snapshot + history), one for
    # the rest. Stated up front because the wait is the whole cost of this
    # mode and it is silent while it happens.
    requests_needed = sum(2 if v.priced_by_bptf else 1 for v in shortlist)
    estimate = requests_needed * bptf.request_delay_seconds
    print(f"  researching {len(shortlist)} of them in depth "
          f"({requests_needed} backpack.tf requests, "
          f"~{estimate / 60:.0f} min at {bptf.request_delay_seconds:.1f}s each)")
    if len(variants) > len(shortlist):
        print(f"  {len(variants) - len(shortlist)} cheaper-first leftovers skipped "
              f"-- raise --max-variants to include them")

    reports = []
    for index, variant in enumerate(shortlist, start=1):
        print(display.rotation_highlight(
            f"\n[{index}/{len(shortlist)}] {variant.name}"))
        try:
            report = research_one(cfg, bptf, variant.candidate, sell_sources,
                                  unpriced=not variant.priced_by_bptf,
                                  stocked_on=variant.stocked_on, use_steam=use_steam)
        except KeyboardInterrupt:
            # Partial results still beat none after several minutes of
            # waiting, so the summary is printed for what got done.
            print("\n  interrupted -- summarising what was researched so far")
            break
        except Exception as exc:
            print(f"  failed -- {neterrors.describe(exc)}")
            continue
        reports.append(report)

    print_summary(reports, deep=True, log=log)
    if record:
        _append_price_log(reports)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("item", help='Item name or fragment, e.g. "Isotope Scattergun"')
    parser.add_argument("--quality", help="Restrict to one quality (Unusual, Strange, Unique...)")
    parser.add_argument("--effects", action="store_true",
                        help="Just list every priced variant matching the name, then exit")
    parser.add_argument("--limit", type=int, default=1,
                        help="How many matching variants to research in depth (default 1). "
                             "Each costs a backpack.tf request, so this is rate-limited.")
    parser.add_argument("--all", "--family", dest="family", action="store_true",
                        help="Research EVERY variant matching the name -- war paints, wears, "
                             "effects, craftability -- discovered from backpack.tf's schema "
                             "plus live store stock, cheapest first, capped by --max-variants.")
    parser.add_argument("--survey", action="store_true",
                        help="Like --all but instant: cached store prices only, no live "
                             "classifieds and no history. Use it to see the field and pick "
                             "what's worth the slow pass.")
    parser.add_argument("--include", action="append", default=[], metavar="TEXT",
                        help="Only variants whose name contains TEXT. Repeatable (ANDed); "
                             'comma-separated alternatives inside one flag are ORed, e.g. '
                             '--include "Factory New,Minimal Wear"')
    parser.add_argument("--exclude", action="append", default=[], metavar="TEXT",
                        help="Drop variants whose name contains TEXT. Repeatable, and "
                             'comma-separated the same way, e.g. --exclude "Battle '
                             'Scarred,Well-Worn"')
    parser.add_argument("--paints", action="store_true",
                        help="Only UNAPPLIED War Paints, not weapons wearing one. "
                             'Shorthand for --include "War Paint" (excluding cases and '
                             'keys); invert it with --exclude "War Paint".')
    parser.add_argument("--max-variants", type=int, default=DEFAULT_MAX_VARIANTS,
                        help=f"Cap on variants researched in depth by --all "
                             f"(default {DEFAULT_MAX_VARIANTS}). Ignored by --survey, "
                             f"which is free and shows everything.")
    parser.add_argument("--min-keys", type=float, default=None,
                        help="Skip variants whose cheapest cached ask is below this")
    parser.add_argument("--max-keys", type=float, default=None,
                        help="Skip variants whose cheapest cached ask is above this "
                             "-- the usual way to keep a sweep inside a budget")
    parser.add_argument("--no-steam", action="store_true",
                        help="Skip Steam Market lookups (15s each, and meaningless for "
                             "Unusuals -- see steam_market.py)")
    parser.add_argument("--no-record", action="store_true",
                        help="Don't append this run's prices to data/research/price_log.csv. "
                             "That log is the only price history that exists for items "
                             "backpack.tf doesn't carry -- war paints have none at all -- "
                             "so it accumulates by default.")
    parser.add_argument("--out", metavar="PATH",
                        help="Where to write the report copy "
                             "(default data/research/<item>.txt)")
    args = parser.parse_args()

    cfg = load_config()
    if not cfg.bptf_api_key and not cfg.bptf_token:
        sys.exit("Set BPTF_TOKEN or BPTF_API_KEY in .env first.")

    if args.paints:
        # An unapplied paint is named "<paint> War Paint (<wear>)" while a
        # weapon wearing one is named "<paint> <weapon> (<wear>)" -- verified
        # across 323 live Isotope variants, where every one of the 63
        # occurrences of "War Paint" was followed directly by the wear and
        # none was a weapon. The case and key are the only other items
        # carrying the words, and they're neither.
        args.include.append("War Paint")
        args.exclude.append("War Paint Case,War Paint Key")

    path = args.out or _report_path(args.item)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    original = sys.stdout
    with open(path, "w", encoding="utf-8") as handle:
        sys.stdout = _Tee(original, handle)
        try:
            code = research(cfg, args.item, args.quality, args.effects, max(1, args.limit),
                            family=args.family, survey=args.survey, include=args.include,
                            exclude=args.exclude, max_variants=max(1, args.max_variants),
                            min_keys=args.min_keys, max_keys=args.max_keys,
                            use_steam=not args.no_steam, record=not args.no_record)
        finally:
            sys.stdout = original
    print(f"\nReport written to {path}")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)

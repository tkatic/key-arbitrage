# TF2 Unusual Buy-Order Arbitrage Scanner

Dynamically discovers common/liquid unusuals (no hardcoded list) and
reports ones where you can acquire an item for meaningfully less than what
it's worth. Alert-only: it never logs into Steam or trades anything, it
just prints (and optionally Discord-webhooks) opportunities for you to act
on manually.

Two kinds of "worth" are checked, and every reported deal is labeled with
which one applies -- see "Flip vs. hold deals" below, this is the
distinction you called out with the Green Energy Patriot Peak example
(bought for 168 keys against a 175-key accepted value, even though the live
buy order at the time was only 134 keys and the sell order 225).

Profit is measured in **keys**, both as an absolute amount and as a percent
of what you'd spend acquiring the item -- since that's the actual unit
liquidity/spread is judged in for this economy. Threshold is
`MIN_PROFIT_FLIP_KEYS` for flips and `MIN_PROFIT_HOLD_KEYS` for holds
(decimals fine -- e.g. `1.33`, `1.8`) -- kept separate since a hold isn't
instant, so it's reasonable to demand a bigger margin before it counts as
worth doing.

## How it works

1. **Discover candidates dynamically** (`discovery.py` +
   `sources/bptf_prices.py`): pull backpack.tf's own community price
   schema (`/IGetPrices/v4`, globally cached server-side for 900s), filter
   to entries within a price band (`WATCH_MIN/MAX_PRICE_KEYS`) and a
   recency window on when backpack.tf last repriced them
   (`WATCH_MAX_AGE_DAYS`) as a liquidity proxy, then take the
   `WATCH_MAX_ITEMS` most recently updated. See "Dynamic watchlist
   discovery" below for why this replaced a hardcoded list and what the
   liquidity proxy actually is (and isn't). Each candidate already carries
   backpack.tf's suggested value from this same fetch -- no extra request
   needed for the "hold" comparison below.
2. For each candidate, fetch backpack.tf's current buy-order listings and
   take the highest one *that isn't conditional* -- see "Conditional buy
   orders" below, this matters a lot in practice.
3. Find the cheapest way to acquire the item right now:
   - **backpack.tf's own cheapest sell listing** -- same market, same
     currency (no USD-conversion rounding), instant P2P trade, no fees.
     This is the comparison you called out as the best one, and it's
     checked first for every item.
   - **mannco.store** (and any other configured cross-market source),
     quoted in USD and converted to keys via `KEY_PRICE_REF * REF_PRICE_USD`.
4. Compare that acquisition cost against two revenue paths (see "Flip vs.
   hold deals"): the live buy order (**flip**) and backpack.tf's suggested
   value (**hold**), when the latter is actually the better of the two.
5. A result is reported when `revenue_keys - cost_keys >= MIN_PROFIT_FLIP_KEYS`
   (flip) or `>= MIN_PROFIT_HOLD_KEYS` (hold) AND `cost_keys <= BUDGET_KEYS`.
   Each one lists the profit both in keys and as a percent of the
   acquisition cost, and which deal type it is. Profitable deals that cost
   more than your budget to start are skipped (a count is logged so they're
   not silently invisible), and deals with an implausibly large profit
   percent are discarded outright (see "Conditional buy orders" ->
   `MAX_PROFIT_PERCENT`).

There's no live TF2 key/ref/usd rate API wired in -- `rates.calculator.tf`
turned out to be an unrelated fiat-currency exchange rate service (EUR/GBP/
JPY/etc., not TF2 economy data), confirmed by actually fetching it. Rather
than chain another uncertain source, key pricing is manual input you keep
current, per your call.

## Flip vs. hold deals

Comparing acquisition cost only against the live buy order missed deals
like your Patriot Peak example: you bought it for 168 keys, and it was
genuinely worth ~175 keys, but the *live buy order at the time* was only
134 keys -- 34 keys below what you actually paid. A tool that only checks
"does the current buy order beat the acquisition cost" would never surface
that as a deal, even though it was a real one. On a thinly-traded item, the
live buy order and the item's actual accepted value can diverge a lot,
because there just aren't many people bidding.

So every candidate is now checked against two separate revenue numbers:

- **FLIP** -- the highest live, non-conditional backpack.tf buy order.
  Instant: someone is standing by right now to pay that price for a plain
  copy of the item. Reported deals show `buy order: X keys (steamid ...)`.
- **HOLD** -- backpack.tf's own suggested/accepted value for the item
  (from the same `/IGetPrices/v4` data used for discovery), used *only*
  when it's actually higher than the best live buy order (or there's no
  live buy order at all). This is **not instant** -- there's no standing
  offer at that price. It means the item is generally accepted to be worth
  that much, but you'd have to list it yourself and wait for, or negotiate
  with, a buyer. Reported deals are explicitly labeled `HOLD (you source
  the buyer)` in the console and Discord output, and show the accepted
  value's own last-update age so you can judge how fresh that number is.

Hold deals are real opportunities but a different kind of commitment than a
flip -- you're tying up keys until you find a buyer, not cashing out
immediately. They're never merged into or mistaken for flip deals; if both
exist for the same item, only the (better, since flip beats a stale-buy-
order-based hold by definition) hold case is added on top of the flip, and
if hold doesn't beat flip it isn't shown at all, since it'd be a strictly
worse, non-instant version of the same trade.

## Making deals hard to miss

You didn't want to have to dig through console output to find the
important result. Three things now happen the moment a deal is found --
mid-scan, not just once the whole (multi-minute) pass finishes -- see
`notify.py`:

- **A loud console alert.** `>>> DEAL FOUND: <item> -- FLIP profit 5.00
  keys (+33.3%) <<<` prints the instant a deal is detected, on top of the
  normal per-item progress line -- bold light (bright) green for FLIP
  deals, bold darker green for HOLD deals, so the two are visually
  distinct at a glance without reading the label (they're a different kind
  of commitment: instant vs. not -- see "Flip vs. hold deals"). The same
  distinction applies to the ranked summary below. Color is skipped
  automatically -- output stays plain text -- whenever stdout isn't a real
  terminal (piped to a file, `| Tee-Object`, etc., following the
  [NO_COLOR](https://no-color.org) convention: also set the `NO_COLOR` env
  var yourself to force it off even in a real terminal). On Windows,
  `display.py` enables ANSI/VT100 escape processing at startup via a
  well-known no-dependency trick (`os.system("")`) rather than pulling in
  `colorama` -- confirmed both escape sequences are correct
  (`\x1b[1m\x1b[92m...\x1b[0m` for FLIP -- bold + bright green + reset;
  `\x1b[1m\x1b[32m...\x1b[0m` for HOLD -- bold + darker green + reset).
- **A persistent local log.** Every deal, from every run, gets appended to
  `data/deals_found.txt` (gitignored) the moment it's found, with the same
  information the console shows: item, deal type, revenue side, where to
  acquire it, and profit. This is real, not batched -- results survive a
  killed or interrupted scan, and the file itself becomes a running history
  you can search without re-running anything.
- **A ranked summary, both places.** Once a pass finishes, a "Top Deals
  This Run" section prints to console -- and appends to the same log file
  -- sorted best-profit-first, independent of the Results section above it
  (which stays sorted acquisition-source-first, backpack.tf before
  mannco.store, per your earlier preference). Confirmed live with synthetic
  deals: the log file correctly accumulates individual entries followed by
  a `=== RUN SUMMARY ... ===` block ranking them.

Timing and rotation-progress lines got the same treatment -- not just
deals -- since a wall of same-colored status text buries the parts worth
actually reading. `display.py` has two more semantic colors alongside the
green deal alert:

- **Bold bright cyan** for anything about time: the `(~262s at current
  rate limit)` scan-duration estimate, and the countdown/spinner between
  passes in continuous mode (`  / next pass (#6) in 04:32...`).
- **Bold bright yellow** for rotation progress: every `[rotation]` line
  (see "Running a full rotation" above), and each pass's `Pass #N complete
  (M deal(s) found).` summary line in continuous mode.

Same rules as the deal alert -- skipped automatically when stdout isn't a
real terminal, respects `NO_COLOR`. Confirmed live (forcing color on since
this environment's own tools aren't a real terminal) that both new colors
render the correct escape sequences (`\x1b[1m\x1b[96m...\x1b[0m` for cyan,
`\x1b[1m\x1b[93m...\x1b[0m` for yellow) and that the countdown spinner's
`\r`-redraw still clears itself correctly with color codes wrapped around
each frame.

## Conditional buy orders

You caught this one with a real example: a "Strange Byte'd Beak" buy order
priced at 24.19 keys, whose listing text read "BEST RATES FOR PARTS! Buying
Strange Part Combos/Spells... I PAY +1 KEY MORE than others for good
combos!" -- that price only pays out for an item with Strange Parts and/or
a Halloween Spell attached. The cheapest sell listings for the same item
were ~15.4 keys for plain copies, so the tool was reporting an ~8.75 key
"profit" that was never actually fillable: a plain item bought from those
sell listings doesn't satisfy that buy order's condition.

backpack.tf's API has no structured field for this -- it only exists as
free text in a listing's `details`, written by the trader. `conditions.py`
detects it with a keyword denylist (`spell`, `strange part`, `killstreak`,
`festiv`, `collector's`, `australium`, `war paint`, `only accepting`, `must
have`, etc. -- see the file for the full list and reasoning), tuned for
precision over recall: narrow trading-specific terms rather than broad
ones like "paint" or "unusual" that would false-positive on ordinary
listing text. `sources/backpacktf.py`'s `get_best_orders()` excludes any
buy order that matches before picking the highest one, and reports how
many were excluded (visible in both `--test-sources` and the per-item scan
line). Verified against the exact listing above: 2 of 19 buy orders for
that item were conditional (24.19 and 20.00 keys, both matched on
"parts"/"spell" language); after excluding them, the best genuine buy
order correctly resolved to 15.44 keys -- in line with the real sell
listings, and the false "deal" is gone.

**Stylized Unicode evaded the keyword match entirely.** A second example
you caught: a "Strange Australium Flame Thrower" buy order at 340 keys
against a ~22-23.7 key suggested value for a plain copy -- 340 = 167 keys
for a Halloween Fire spell + 35 keys for Exorcism, a spell-combo price. Its
details used stylized Unicode for emphasis -- "𝗦𝗣𝗘𝗟𝗟𝗘𝗗" (Mathematical
Sans-Serif Bold) instead of plain "SPELLED" -- which are different Unicode
codepoints entirely, not just a case difference, so `re.IGNORECASE` never
matched it; `is_conditional()` returned `False` on a genuinely conditional
listing. This kind of stylized text is common flair in TF2 listings (bold/
italic/fullwidth Unicode blocks), not an evasion attempt, but it broke a
plain-ASCII keyword match all the same.

Rather than patch that one case, `conditions.py`'s `_normalize()` now runs
every listing through a broader pipeline before matching, and the keyword
patterns themselves got wider too (see the file's module docstring for the
full reasoning):

1. `unicodedata.normalize("NFKC", ...)` -- folds compatibility-decomposable
   Unicode back to plain ASCII: Mathematical Alphanumeric Symbols (the
   "𝗦𝗣𝗘𝗟𝗟𝗘𝗗" case above), fullwidth forms, superscripts, *and* circled/
   enclosed letters and digits -- confirmed live that NFKC does cover
   circled letters (e.g. "Ⓢ" -> "S"), correcting an earlier assumption
   here that they weren't covered.
2. Strip zero-width/invisible formatting characters (zero-width space,
   zero-width joiners, word joiner, BOM, soft hyphen) that traders
   sometimes insert between letters for stylized spacing -- these have no
   compatibility decomposition, so NFKC leaves them untouched.
3. Fold a small lookalike table: small-caps Latin (e.g. "ꜱᴘᴇʟʟ") and the
   handful of Cyrillic/Greek letters that are near-perfect visual
   substitutes for Latin ones (e.g. Cyrillic "е" for Latin "e") -- neither
   has a Unicode compatibility decomposition either, but both are common
   stylistic choices in trading listings.
4. Each keyword is matched via a small character-class regex that also
   accepts common leetspeak digit/symbol substitutions per letter (e.g.
   `spell` also matches `5p3ll`, `$pell`, `k1llstreak`) -- this is what
   makes the *compiled pattern* bigger while keeping the source keyword
   list a plain, readable set of words.

Confirmed live across 10 cases, including all of the above plus two
explicit false-positive checks (an ordinary listing, and one containing
plain prices/currency like "26 keys 9.77 ref" that shouldn't trip a
leetspeak-tolerant match) -- all passed correctly.

**Two more real misses, both on the same item.** You kept an eye on a live
"Strange Australium Flame Thrower" buy order (340 keys against a ~23 key
plain-copy value) and it slipped past keyword detection twice, in two
different listings:

- `"ANY KS will try to pay more than others"` -- no keyword matched, since
  "KS" (common trader shorthand for "killstreak") isn't the substring
  "killstreak". Added as a new `_CONDITION_WORD_KEYWORDS` list, matched
  whole-word only (`\bks\b`, no leetspeak fuzzing) rather than folded into
  the substring list -- a bare 2-letter substring match would false-
  positive on ordinary words (confirmed live it correctly ignores "risks",
  "desks", "talks", etc., which all contain "ks").
- Unusual-weapon buy orders that name a specific required particle effect,
  e.g. `"Effect: Isotope"` -- you flagged wanting `Effect: Isotope`,
  `Effect: Cool`, and `Effect: Hot` specifically (all three are real,
  already-mapped weapon-only effects, `effects.py` particle IDs 701-703).
  Rather than list those three by name, `effect:` itself was added as a
  keyword -- the colon-anchored phrase covers *any* named effect a picky
  buy order might specify (there are dozens), while staying narrow enough
  not to match ordinary sentences using the word "effect" alone (confirmed
  live: `"no effect on price"` / `"no longer in effect"` don't match). This
  also generalizes your broader point -- flipping *unusual weapons*
  specifically is unlikely to work via backpack.tf buy orders, since
  they're almost always priced per-effect, which is exactly this kind of
  condition.

**A blunter backstop: `MAX_PROFIT_PERCENT`** (config.py, default 150%,
0/blank disables it). Given how easily a real conditional buy order has
slipped through keyword detection -- twice, on the same item, in this
conversation alone -- `analyzer.py` now also discards any deal whose
profit_percent exceeds this threshold outright, regardless of whether
`conditions.py` caught it. The reasoning: a genuinely fillable arbitrage
margin that large would itself be unusual enough to be suspicious, so
treating it as "almost certainly a missed condition" is the safer default
than reporting it as real. Confirmed live with a synthetic 340-vs-23-key
scenario (a 1378% margin): correctly discarded with a
`[info] 1 deal(s) skipped -- profit exceeds 150%...` message, while a
normal 20%-margin deal in the same pass was correctly kept.

This is still a keyword heuristic, not a semantic parser -- some genuinely
conditional listings can slip through if their wording doesn't match any
keyword, or if they use an obfuscation trick well outside normal trading
stylization. And sell listings aren't filtered the same way (a cheap sell
listing is much less likely to be conditional than misleadingly high,
since special attributes generally make an item *more* expensive, not
cheaper). Precisely because of that gap, this tool stays alert-only:
always read the actual listing before trading on anything it reports.

## Dynamic watchlist discovery

You flagged that a hardcoded watchlist (which had Team Captain effects in
it -- expensive, illiquid, exactly the wrong kind of item for this) wasn't
the goal, and that it doesn't need to be Unusual-only -- any item quality
in the price band is fair game. `discovery.py` replaces the watchlist
entirely: every pass, it pulls backpack.tf's own price schema and builds
the scan list fresh, across every quality by default.

**How candidates are found**: `sources/bptf_prices.py` calls
`/IGetPrices/v4`, discovered via `api.backpack.tf/api/swagger.json` (the
JS-rendered `next.backpack.tf/developer` docs page blocked an
unauthenticated fetch during research, but this raw spec is public and
authoritative). It returns backpack.tf's suggested price for every priced
item, keyed by base item name -> quality -> tradable/craftable -> priceindex
(the particle effect ID for Unusual, essentially always "0" for everything
else) -> `{value, currency, last_update}`. Response is cached server-side
for 900s, so fetching it once per scan pass is effectively free against
the rate limit.

**Scope -- `UNUSUAL_ONLY` / `HATS_ONLY`** (both default `false`): by
default every quality is scanned (Unusual, Strange, Vintage, Genuine,
Community, Valve, Self-Made, Haunted, Collector's -- IDs confirmed against
Valve's own `schema_overview`, see `qualities.py`; Decorated War Paints are
skipped since naming them needs pattern/wear data this project doesn't
have). Set `UNUSUAL_ONLY=true` to go back to Unusual-only. `HATS_ONLY=true`
additionally drops taunts -- via a naming heuristic (backpack.tf
consistently prefixes taunt item names `"Taunt: "`), not a true item-slot
check. A real slot check would need Valve's full item schema (localized
item names, defindex -> slot mapping) which turned out to be substantially
more machinery than a "no taunts" filter justified -- see `discovery.py`'s
`_is_taunt()` if you want to swap in something more precise later. Live
test during development, all qualities, both flags off: 37,830 total
priced candidates found across qualities `{0: 8, 1: 181, 3: 133, 5: 32476,
6: 3033, 11: 1548, 13: 160, 14: 291}` (Unusual still dominates by sheer
volume, but "Strange Angel of Death" and "Strange Byte'd Beak" showed up
in the filtered results too -- confirming non-Unusual items now flow
through). `HATS_ONLY=true` correctly dropped every taunt from that same run.

**Why price + recency, not a real liquidity metric**: this endpoint has no
listing-count or trade-volume field (the "Count" column on
`next.backpack.tf/pricelist` comes from somewhere else in their stack, not
this API). Two proxies stand in:
- **Price band** (`WATCH_MIN_PRICE_KEYS`-`WATCH_MAX_PRICE_KEYS`, default
  5-25, the upper bound falls back to `BUDGET_KEYS` if unset) -- this is
  what excludes Team Captain-tier effects, most of which run 60-11,000+
  keys and trade rarely.
- **`WATCH_MAX_AGE_DAYS`** (default 3) -- backpack.tf only re-suggests a
  price when it sees fresh trade data, so a recent `last_update` is a
  reasonable stand-in for "people are actually trading this right now."
- Whatever's left is the **eligible pool** -- typically much larger than
  any one pass can scan, since each candidate costs one backpack.tf
  classifieds request and that endpoint is rate-limited (see "Rate
  limits"). Live test during development, band 5-25 keys: 119 eligible
  candidates, including "Purple Energy Snack Stack", "Disco Beat Down
  Katyusha", "Searing Plasma Hazard Headgear" -- exactly the cheap/liquid
  tier from your screenshot, no Team Captains. Which `WATCH_MAX_ITEMS`
  (default 25) of those 119 actually get scanned each pass is decided by
  rotation -- see below.

**Rotation across passes -- `RESCAN_COOLDOWN_HOURS`**: early on,
`WATCH_MAX_ITEMS` was both the eligible-pool cap *and* the per-pass scan
count, so every pass -- and every `--once` invocation -- re-scanned the
exact same top-N-by-`last_update` slice. You caught this: repeated runs
weren't making progress through the rest of the eligible pool. Fixed by
splitting the two apart and adding `scan_state.py`, which persists
per-item last-scanned timestamps to `data/scan_state.json` (gitignored,
safe to delete any time to reset rotation):

- Each pass asks `scan_state.py` which eligible items haven't been scanned
  in the last `RESCAN_COOLDOWN_HOURS` (default 24), sorts those
  oldest-checked-first (never-checked = oldest), and takes the next
  `WATCH_MAX_ITEMS` of them.
- Every item actually scanned gets marked with the current time immediately
  after a successful fetch (a failed request doesn't start its cooldown, so
  it's retried next pass instead of being skipped for 24h).
- `python main.py --once`, run repeatedly, therefore scans a *different*
  batch each time -- confirmed live: two consecutive `--once` runs with
  `WATCH_MAX_ITEMS=5` against the same 119-item pool scanned two disjoint
  sets of 5, with the second run correctly reporting the first 5 as "on 24h
  cooldown."
- `python main.py` (the continuous poll loop) uses the same mechanism every
  pass, so left running it works through the *entire* eligible pool over
  time -- much more than `WATCH_MAX_ITEMS` in aggregate -- rather than only
  ever touching the same slice. A single pass still only scans up to
  `WATCH_MAX_ITEMS` items (the rate limit doesn't go away), but nothing
  eligible is ignored forever.
- The per-pass status line reports all three numbers so it's clear what
  happened: how many are eligible in total, how many are genuinely on
  cooldown, and how many are due but got deferred to a later pass purely
  because of the per-pass cap.

**Running a full rotation**: a single pass only ever covers up to
`WATCH_MAX_ITEMS` items (the rate limit doesn't go away), so one full
rotation -- every eligible item scanned at least once -- takes several
passes. `python main.py --once` only runs one pass and exits; it's
`python main.py` (no flag), left running, that actually completes a
rotation on its own, since it keeps looping every `POLL_INTERVAL_SECONDS`
without you re-invoking it. Each pass now prints an explicit `[rotation]`
line so this is visible without doing the math yourself:

- Mid-rotation: `[rotation] 30/180 item(s) (17%) covered this cycle after
  this pass -- 150 more still due, picked up in future passes`
- The pass that finishes the cycle: `[rotation] this pass completes a full
  rotation -- all 180 eligible item(s) will have been scanned within the
  last 24h`
- Any pass after that, until cooldowns start expiring: `[rotation] full
  rotation already complete -- all 180 eligible item(s) were scanned
  within the last 24h, nothing new is due yet`

Once a rotation completes, passes go quiet (0 items scanning) until
`RESCAN_COOLDOWN_HOURS` starts expiring on the oldest-scanned items, at
which point the next rotation begins picking those back up.

**Effect names**: `/IGetPrices/v4` only gives numeric particle IDs, but
backpack.tf's classifieds `sku` parameter needs the plain-text name (e.g.
"Circling Peace Sign Team Captain") -- confirmed live that a structured
numeric sku returns zero listings for an item known to have 20+. `effects.py`
bridges this with a static ID -> name table (333 entries, sourced from
[mninc/tf2-effects](https://github.com/mninc/tf2-effects), spot-checked
against a live listing during development -- particle id 18 came back as
"Circling Peace Sign" on a real Team Captain listing, matching the table
exactly). Valve adds new effects occasionally; if a pass logs skipped
unknown particle IDs, refresh `effects.py` from that source. In practice a
live run skipped 269 of ~32,000 Unusual price entries this way, mostly
very high particle IDs (30000+) that look like a separate ID range for
Unusual taunts not fully covered by that particular list -- a known,
disclosed gap, not a silent one.

To go back to a fixed set of items instead of discovery, or to combine
both, call `find_deals()` in `main.py` with your own list of
`PriceCandidate` objects (`sources/bptf_prices.py`) concatenated with (or
instead of) `_discover(cfg, bptf_prices)`'s result -- `analyzer.py` needs
each candidate's `item_name` plus its backpack.tf suggested `price_value`/
`price_currency`/`last_update` for the hold-deal comparison, not just a
bare name.

## Setup

```
cd tf2_arbitrage
pip install -r requirements.txt
```

`.env` already exists locally with your mannco.store key (`.env.example` is
the shareable template -- keep secrets out of that one). Fill in the rest:

- **BPTF_TOKEN** (preferred) or **BPTF_API_KEY** — generate both at
  `https://next.backpack.tf/developer` (log in first). Note: the API calls
  themselves go to `api.backpack.tf`, not `backpack.tf/api` -- the old host
  is deprecated/rate-limited, which is why it stopped working. Confirmed
  live (returns 401 without auth, not a connection failure) and matches the
  current official Python wrapper's base URL.
- **MANNCO_API_KEY** — already set in `.env`. Confirmed working end-to-end
  during development (see "Verify before trusting this").
- **KEY_PRICE_REF** / **REF_PRICE_USD** — manual, update periodically.
- **BUDGET_KEYS** — already set to 25 in `.env`. Max keys you're willing to
  spend acquiring a single item to flip. Set to 0/blank to disable the cap.
- **MIN_PROFIT_FLIP_KEYS** / **MIN_PROFIT_HOLD_KEYS** — already set to 0.5
  / 1.5 in `.env`. Decimals are fine. Hold's threshold is higher since it's
  not instant -- see "Flip vs. hold deals."
- **MAX_PROFIT_PERCENT** — already set to 150 in `.env`. Deals more
  profitable than this are discarded as implausible -- see "Conditional
  buy orders" above. Set to 0/blank to disable.
- **BPTF_REQUEST_DELAY_SECONDS** — already set to 10.5 in `.env` (safe for
  the free tier). See "Rate limits" below before changing it.
- **WATCH_MIN_PRICE_KEYS** / **WATCH_MAX_PRICE_KEYS** / **WATCH_MAX_AGE_DAYS**
  / **WATCH_MAX_ITEMS** / **UNUSUAL_ONLY** / **HATS_ONLY** / **RESCAN_COOLDOWN_HOURS**
  — already set in `.env`. See "Dynamic watchlist discovery" above,
  particularly "Rotation across passes" for `RESCAN_COOLDOWN_HOURS`.
- **DISCORD_WEBHOOK_URL** — optional, if you want deals posted to Discord
  instead of/alongside the console.

Rotation state lives in `data/scan_state.json`, and mannco.store's cached
JWT + price list lives in `data/mannco_cache.json` (both gitignored,
created automatically) -- delete the whole `data/` folder any time to
reset rotation and force a fresh mannco.store login.

## Running

```
python main.py --test-sources   # do this first -- see "Verify before trusting" below
python main.py --once           # single pass; run again any time for the next rotated batch
python main.py --full           # the entire eligible pool in one pass, then exit
python main.py                  # polls every POLL_INTERVAL_SECONDS (default 300s), forever
```

### Scanning everything

Two separate things narrow a pass, and it's worth keeping them straight:

- **Which slice of the pool gets scanned** -- the rescan cooldown
  (`RESCAN_COOLDOWN_HOURS`) and the per-pass cap (`WATCH_MAX_ITEMS`).
  **`--full` ignores both**: every eligible item, one pass, no rotation.
- **What counts as eligible in the first place** -- the discovery filters
  (price band, age window). `--full` does *not* touch these. Override them
  for a single run instead of editing `.env`:

```
python main.py --full --max-age-days 0              # any age, still within the price band
python main.py --full --max-price 0                 # any price, still recently repriced
python main.py --full --max-price 0 --max-age-days 0  # literally everything backpack.tf prices
```

`0` means "no limit" for both. What that actually costs, measured live at
`BPTF_REQUEST_DELAY_SECONDS=10.5`:

| filters | eligible pool | one full pass takes |
|---|---|---|
| default (0-27 keys, 7d) | 272 | ~48 min |
| `--max-price 0` | 602 | ~1.8 hours |
| `--max-age-days 0` | 18,283 | ~2.2 days |
| both `0` | 37,617 | ~4.6 days |

The age filter is doing most of the narrowing, and it's the one most worth
keeping -- an item backpack.tf hasn't repriced in a year is exactly the
illiquid thing you don't want to get stuck holding. Dropping the price
ceiling is the cheap one, and `BUDGET_KEYS` still stops you being shown
deals you can't afford to start.

The ETA is printed before every scan begins (`~4.6 days at current rate
limit`) -- read it before walking away. Other one-run overrides:
`--min-price KEYS`, `--max-items N` (the per-pass cap, ignored by
`--full`), and `--reset-rotation`, which forgets every item's last-scanned
time so the cycle starts fresh. `--reset-rotation` only clears
`data/scan_state.json`; deals already found in `data/deals_found.txt` are
untouched.

Prefer `python main.py` over scripting repeated `--once` calls if you want
this running continuously: each `--once` invocation is a fresh process, so
its backpack.tf request throttle (`BPTF_REQUEST_DELAY_SECONDS`) starts over
at 0 -- launching one right after another can 429 if the previous process's
requests are still inside backpack.tf's rolling rate-limit window (confirmed
live). The continuous loop keeps one process alive, so its throttle timing
is respected correctly across every pass.

**The gap between passes isn't silent.** `POLL_INTERVAL_SECONDS` (default
300s) used to just be a bare `time.sleep()` -- a multi-minute quiet gap
that looked identical to a hang, the same concern the per-item scan
progress lines already solve for the scan itself. `_wait_for_next_pass()`
in `main.py` now prints a one-line summary (`Pass #3 complete (1 deal(s)
found).`) followed by a live, redrawn-in-place countdown with a spinner:
`  / next pass (#4) in 04:32...`. Confirmed live that the redraw sequence
is well-formed (`\r` + cycling `|/-\` + countdown, clearing itself once the
wait ends) and that it correctly falls back to one plain-text line + a
normal sleep when stdout isn't a real terminal (piped output, e.g. via
`| Tee-Object`, would otherwise fill with `\r`-redraw junk).

**Cancelling early (Ctrl+C) doesn't lose results or dump a traceback.**
You flagged both: cancelling mid-scan showed nothing about what had been
found so far, and cancelling during the between-passes countdown printed
an ugly traceback instead of just stopping. Fixed at two layers (see
`analyzer.py`'s `find_deals()` docstring and `main.py`'s
`if __name__ == "__main__":` block):

- **Mid-scan** -- `find_deals()` catches `KeyboardInterrupt` around its own
  loop rather than letting it propagate, so deals already found (and
  already alerted/logged in real time -- see "Making deals hard to miss")
  aren't lost. It returns a `ScanResult` (`deals`, `items_scanned`,
  `items_total`, `interrupted`) exactly like a normal completion, so
  `run_once()` runs its usual Results / ranked-summary / log-file steps on
  whatever was found before stopping -- no special-casing needed there.
  A new `Scan INTERRUPTED (Ctrl+C) -- 2/25 item(s) checked, 2 deal(s)
  found.` line -- printed *and* appended to `data/deals_found.txt` --
  reports progress unconditionally, even when zero deals were found, since
  that's exactly the case a silent ranked-summary (which has nothing to
  print when there are no deals) would otherwise hide. In continuous mode,
  `result.interrupted` also tells the poll loop to stop entirely instead
  of queuing another pass -- a cancel means stop, not skip ahead.
- **Anywhere else** (the between-passes countdown, `--test-sources`,
  discovery, before a scan even starts) -- a top-level `try/except
  KeyboardInterrupt` around `main()` prints one clean `Cancelled.` line and
  exits, instead of the raw traceback you saw before.

Confirmed live end-to-end with a simulated interrupt partway through a
pass: the first 2 of 25 items completed normally (deals found, alerted,
logged), the interrupt on item 3 was caught cleanly, and `run_once()`
still printed and logged the full Results section, ranked summary, and the
new `Scan INTERRUPTED...` line -- all with no traceback.

## Verify before trusting this

- **backpack.tf** (`sources/backpacktf.py`): base URL fixed to
  `api.backpack.tf`, confirmed live. The listings/snapshot endpoint shape
  itself (param names, `intent` "buy"/"sell" as a string, `currencies`
  field) was confirmed against real authenticated responses during
  development (19+ live buy orders parsed correctly on multiple items) --
  run `--test-sources` any time you want to eyeball it again.
- **`/IGetPrices/v4`** (`sources/bptf_prices.py`): confirmed live, including
  a PHP JSON-serialization quirk where a price dict with purely sequential
  integer keys starting at 0 comes back as a JSON array instead of an
  object -- `_get_by_key()`/`_iter_pairs()` handle both shapes.
- **mannco.store** (`sources/mannco.py`): confirmed for real, not a guess --
  fetched mannco's own published OpenAPI spec
  (`https://docs.mannco.store/openapi.json`) and made a live login call
  with your key during development. `POST /user/login` and
  `GET /item/prices` both work, though the live `/item/prices` response
  turned out to be a bare JSON array rather than the `{"content": [...]}`
  envelope the docs show -- `_fetch_prices()` handles both shapes now.
  `price` is in **cents**, settled against live data rather than assumed: a
  craftable Mann Co. Supply Crate Key comes back as `177`, and a key goes
  for about $2. See "Matching mannco's item names" below for the three
  naming bugs that made this source look empty for months.

No marketplace.tf integration -- it needs a seller account you don't have,
so it's been left out entirely rather than kept around as dead code.

If anything's parsing wrong, paste the `--test-sources` output back and
it's a localized fix in one file.

## Adding another sell-side source ("quicksell bots", etc.)

You mentioned quicksell bots generically -- there's no single API for
those, they're usually individual bot owners with their own storefronts.
To add one, subclass `SellPriceSource` in `sources/base.py`:

```python
from sources.base import SellPriceSource, SellQuote

class MyBotSource(SellPriceSource):
    name = "my-bot"

    def get_sell_price(self, item_name):
        # fetch/scrape, return SellQuote(...) or None
        ...
```

Then add an instance to `sell_sources` in `main.py`'s `run_once()`. The
analyzer and notifier don't need to change.

## Rate limits

- **backpack.tf**: confirmed first-hand from a live 429 response body --
  `{"maxWindowRequests": 6, "windowSeconds": 60, "limits": {"default": 6,
  "premium": 60}}`. Free tier: 6 requests/60s. Premium: 60/60s ($7/month or
  paid in keys, per backpack.tf's own store). `BPTF_REQUEST_DELAY_SECONDS`
  defaults to 10.5s, safely under the free-tier limit; drop it to ~1.05s if
  you buy Premium. Each watchlist item costs exactly **one** classifieds
  request per pass (`get_best_orders()` fetches buy and sell listings
  together, since they come from the same snapshot response -- fetching
  them separately would double usage for no reason). `/IGetPrices/v4` for
  discovery adds one more request per pass, but it's cached 900s
  server-side so it barely counts. At the free-tier default, a full pass
  over N discovered items takes roughly `N * 10.5` seconds just for
  backpack.tf classifieds calls -- e.g. `WATCH_MAX_ITEMS=25` is ~4.4
  minutes, which is why the default poll interval is 300s with room to
  spare only up to about 28 items. Whether Premium is worth it depends on
  how high you raise `WATCH_MAX_ITEMS` and how fast you want a pass to
  complete; either tier works with this scanner.
- **mannco.store**: `/item/prices` is hard rate-limited server-side to **1
  request per 5 minutes per API key** (documented at
  `docs.mannco.store/api-reference/authentication`, confirmed live). `/user/login`
  turns out to be rate-limited too -- **1 login per hour** -- despite that
  *not* being documented; confirmed from a live 429 with proper
  `X-RateLimit-Limit: 1` / `Retry-After` headers, resetting exactly on the
  UTC hour. Both used to reset every time this script restarted, since the
  JWT and price list only lived in memory -- so repeated `--once` runs (the
  new rotation behavior encourages exactly this) would immediately 429 on
  login, once per watchlist item, even though the previous process had a
  perfectly good session seconds earlier. Fixed by persisting both to
  `data/mannco_cache.json` (see `sources/mannco.py`'s module docstring):
  - The JWT is cached and reused across process runs for its full ~31-day
    lifetime (mannco's own docs recommend exactly this), not re-fetched
    every launch. Confirmed live: a second `MannCoStore` instance loaded a
    previous one's cached JWT + price list and served a quote in 0.0s with
    zero network calls.
  - The price list is persisted too, so the 5-minute limit is respected
    *across* runs, not just within one long-lived process. It is refreshed
    once an hour (`MANNCO_PRICE_REFRESH_SECONDS`), **not** every 5 minutes.
    Matching the refresh interval to the rate limit was the wrong reading
    of it: the whole list is one request, a store's prices don't move
    meaningfully within an hour, and refreshing every 5 minutes meant a
    48-minute scan refreshed ~9 times -- nine chances to eat a 429 that
    then cost every remaining item its cross-market quote. At hourly, a
    normal pass makes **zero** requests to mannco.
  - **A rate limit no longer means "no quote".** Two things changed. First,
    an existing price list is never discarded because a refresh failed --
    it keeps being served, with one `[mannco.store] ... continuing with the
    cached price list (12 min old)` notice per episode rather than one per
    item. Second, when a refresh really is due and mannco says to back off,
    the scanner will **sit and wait out the timer** rather than skip the
    quote -- but only when the quote can still change the answer. The rule
    (see `analyzer.py`): if backpack.tf's own sell listing already makes
    the item a deal within budget, a cross-market price can't change that,
    so it moves on immediately. If it doesn't, that quote is the only thing
    that could turn the item into a deal, and waiting beats skipping.
    Bounded by `MANNCO_MAX_WAIT_SECONDS` (default 1 hour, mannco's worst
    case since its login limit resets on the hour); set it to 0 to go back
    to never blocking. The wait announces itself before it starts -- a
    silent multi-minute pause mid-scan is indistinguishable from a hang.
  - Cooldowns are remembered rather than rediscovered: a 429 records when
    it's safe to try again and persists that, so one rate-limited refresh
    no longer turns into one failed request per item for the rest of the
    pass.
  - If login genuinely does get rate-limited (e.g. the very first run
    landing in an already-exhausted hour), the `Retry-After` value is
    parsed and persisted as a cooldown -- every subsequent attempt across
    every process fails fast locally with a clear wait time instead of
    hammering mannco with repeated 429s. Confirmed live: a fresh instance
    that hit this returned its error in 0.0s, no HTTP call made.
  - mannco's JWTs are IP-bound per their docs; a 401/403 on `/item/prices`
    triggers one forced re-login + retry rather than a hard failure, in
    case the cached token stopped being valid (network change, etc.).
  With hourly refreshes, `POLL_INTERVAL_SECONDS` no longer interacts with
  mannco's limit at all -- most passes reuse the cached list and make no
  mannco requests whatsoever.

Raise `POLL_INTERVAL_SECONDS` further if you raise `WATCH_MAX_ITEMS` a lot.

## quicksell.store

A second cross-market source, added because mannco.store alone could only
price 44% of the eligible pool. No API key and no account -- but the site
publishes no API and sits behind Cloudflare, so plain `requests` gets an
HTTP 403 and a "Just a moment..." interstitial on every URL.

The reference implementation for this site
([offish/tf2-arbitrage](https://github.com/offish/tf2-arbitrage)) solves
that with Selenium driving a real Firefox profile and then handing its
cookies to `requests`. **That turns out to be unnecessary.** Cloudflare's
check here keys on the TLS/HTTP2 fingerprint rather than on JavaScript
execution, so `curl_cffi` with `impersonate="chrome"` passes it outright --
confirmed live, HTTP 200 and real content from the same URL that 403s under
`requests`. No browser, no driver, no profile to keep alive. A headless
browser remains the fallback if that ever stops working.

The endpoint its own frontend uses is `POST /api/load_inventory`, unauthenticated,
paginated 80 at a time, with a **server-side price band filter** that matters
a lot: sorted low-to-high without it, you wade through 2,000 items of
sub-0.15-key crates before anything interesting. Item names come back
already in backpack.tf's format, quality prefix and `Non-Craftable` and all
-- so unlike mannco there is no name to reconstruct.

Measured live on a 271-item pool:

| | items priced |
|---|---|
| mannco.store | 119 |
| quicksell.store | 64 |
| **either** | **151 (56%)** |

32 of those are items mannco couldn't price at all. quicksell is also
frequently the cheaper side -- e.g. a Circling Peace Sign Scotsman's Stove
Pipe at 19.79 keys against mannco's 28.88.

Cost: walking the whole 0-27 key band is ~20,900 listings over ~262
requests, about 5 minutes, producing ~10,000 distinct priced items. That's
cached to `data/quicksell_cache.json` and refreshed hourly
(`QUICKSELL_PRICE_REFRESH_SECONDS`), shared across runs, and it prints
progress while it walks. Set `QUICKSELL_ENABLED=false` to turn it off.

quicksell quotes in metal, not dollars, so `SellQuote` grew a `price_keys`
field that the analyzer prefers when present -- a metal-denominated price
never round-trips through a USD figure nobody quoted.

## Researching an item, or a whole family of them (research.py)

The scanner asks "can I flip this right now". `research.py` asks the slower
question: for an item I'm interested in, what has it been worth over time,
and is today's asking price a good entry?

```
python research.py "Scorching Flames Patriot Peak"
python research.py "Isotope Scattergun"
python research.py "Patriot Peak" --effects     # every priced effect, cheapest first
```

### Family mode: "research all the Isotope Scatterguns"

One item name is really dozens of separately-priced things once war paints,
wears, killstreak tiers and craftability are counted. `--survey` and `--all`
research the whole set instead of one name:

```
python research.py "Isotope Scattergun" --survey                 # instant, cached prices
python research.py "Isotope Scattergun" --all --max-keys 60      # in depth, within budget
python research.py Scattergun --all --include Isotope --exclude "Battle Scarred"
python research.py Isotope --paints --include "Factory New,Minimal Wear" --max-keys 200
```

Passing any filter without `--survey`/`--all` implies `--survey` and says so —
filters describe a set, and on the single-item path they'd otherwise be
silently ignored, which looks like a broken filter rather than a missing mode.

| flag | what it does |
| --- | --- |
| `--survey` | Every variant, no waiting: cached store prices only, no classifieds, no history. Use it to see the field. |
| `--all` | Deep pass on the shortlist -- live buy orders, cross-market asks, full price history, per variant. |
| `--include TEXT` / `--exclude TEXT` | Substring filters on the name: a wear, a paint, `Non-Craftable`, a killstreak tier. Repeatable flags are ANDed; commas inside one flag are ORed, so `--include "Factory New,Minimal Wear"` means either wear. |
| `--max-keys` / `--min-keys` | Bound the sweep by cached ask price -- the usual way to keep it inside a budget. |
| `--max-variants N` | Cap on how many get the deep pass (default 12). Cheapest first, so the cut lands on the ones you wouldn't buy. |
| `--paints` | Only **unapplied** War Paints, not weapons wearing one. Shorthand for `--include "War Paint"` minus the case and key; invert with `--exclude "War Paint"`. |
| `--no-steam` | Skip Steam lookups (15s each, and meaningless for Unusuals). |
| `--no-record` | Don't append this run's prices to `data/research/price_log.csv` (see below). |
| `--out PATH` | Report copy location; defaults to `data/research/<item>.txt`. Every run writes one. |

Variant names are discovered from **three catalogs at once** -- backpack.tf's
price schema plus whatever mannco.store and quicksell.store actually have in
stock. The schema alone finds nothing here, since it prices no Unusual weapons
(below); the only record that "Isotope Bomber Soul Scattergun (Field-Tested)"
exists as a distinct, differently-priced thing is that a store has one.

A live sweep of `Isotope Scattergun` found 115 names, 60 distinct variants
after merging the `The` spellings the two markets disagree about, 26 of them
under 60 keys. The deep pass ends in a ranked table:

```
  variant                                        ask from      best bid  spread  vs.hist  last move
  Green Confetti Team Captain                 119.89 mannco       95.00  -24.89      83%  2025-04-28
  Steaming Team Captain                       131.86 mannco      135.00   +3.14     100%  2025-07-10
  Purple Confetti Team Captain                137.83 mannco      115.00  -22.83     100%  2026-04-07
```

`vs.hist` is where today's cheapest ask sits in that variant's *own* price
history (0% = cheaper than every point ever recorded); `last move` is when
backpack.tf last changed its suggested value, so an old date flags a weak
reference rather than a firm one. Rows whose live buy order exceeds the
cheapest ask are highlighted.

### War paints have no price history anywhere, so the tool records its own

Checked against the raw `/IGetPrices/v4` feed, not inferred: **29 entries
contain "War Paint" and all 29 are cases and keys.** No skinned weapon appears
at any quality — not the Unusual version, not the Decorated base. Since
`/IGetPriceHistory/v1` keys on that same schema, there is no history to fetch
for an Isotope war paint and never has been; `--all` on one correctly reports
"none" rather than inventing a comparison.

So every run appends what it saw to `data/research/price_log.csv`
(timestamp, item, ask, source, bid, suggested value), and later runs show a
`first seen` column — the oldest ask recorded for that variant and how it has
moved since. It starts empty and is worth something a week later. This is the
only retrospective series that exists for these items; `--no-record` opts out.

A survey of `Isotope` filtered to Factory New and Minimal Wear returned 323
variants for sale, from 24.21 keys up, all 323 logged.

Two things that bit during development and are now handled:

- **Query words match at word starts, not anywhere.** A plain substring test
  for `Team Captain` matched "S-**team**-ing Mean Captain", and duly reported
  it as a Team Captain variant.
- **`BPTF_REQUEST_DELAY_SECONDS=10.5` is exactly at the 6/60s limit, not under
  it** -- and the price-schema fetch isn't paced by the classifieds client, so
  a sweep starts one request over budget. Family mode paces at 12s and retries
  a 429 once after waiting out the window. A single-item run keeps the
  configured pace.

It combines backpack.tf's price history (`/IGetPriceHistory/v1`), its current
suggested value, live classifieds (best buy order and cheapest sell listing,
conditional orders excluded and counted), every configured cross-market ask
with fees included, and Steam Market where that means anything. Real output:

```
backpack.tf value  : 775.00 keys
highest buy order  : 605.00 keys
mannco.store       : 1016.88 keys (fees included)
  in keys: low 160.00  median 405.00  high 1300.00  latest 775.00
  today's cheapest ask (1016.88 keys) sits at the 86th percentile of that
  history -- cheaper than 14% of recorded points
```

Three things worth knowing:

- **backpack.tf prices no Unusual weapons at all.** Checked across the whole
  feed: the four weapon effects (Hot, Isotope, Cool, Energy Orb) appear on
  zero items, and Scattergun carries only Unique and Strange entries. So
  "Isotope Scattergun" has no suggested value and no history -- it's
  researched from live listings instead, and says so rather than claiming the
  item doesn't exist.
- **Near-miss names are called out.** "Scorching Flames Patriot's Peak" finds
  nothing because the hat is "Patriot Peak", no apostrophe. Rather than
  silently researching a non-existent item, close matches are suggested.
- **Nothing rebuilds a price list mid-query.** quicksell's full walk takes
  about nine minutes; research uses whatever the last scan cached, so a stale
  list costs one line of the report rather than a nine-minute stall.

Old history points are quoted in USD and newer ones in keys. Only the
keys-denominated points drive the percentile -- this project keeps no
historical key/USD rate, and inventing one would fabricate the very trend
being judged.

## Steam Community Market

Used by `research.py` only, deliberately never by the scanner, for two
reasons both confirmed live:

- **Unusual market names carry no effect.** Steam's `market_hash_name` for an
  Unusual is just `Unusual <item>`. Searching TF2's market for "Isotope"
  returns `total_count: 0`; searching "Unusual" returns 1,782 items named like
  "Unusual Big Elfin Deal -- $16.10". That price is the cheapest listing of
  *any* effect, which on a hat whose effects span two orders of magnitude
  says nothing about the one you care about. Treating it as an acquisition
  price would manufacture enormous fake profits.
- **Steam funds aren't money.** A sale is charged 15% and pays out as
  non-withdrawable wallet credit.

For non-Unusual items the hash name is exact and the price is real, so it
appears as a reference line. `STEAM_MARKET_ENABLED=false` turns it off.

## Craftable vs. Non-Craftable

backpack.tf prices these separately and they are separate markets, so the
scanner treats them as different items. It didn't always: both schema
entries used to be emitted under the same bare name, which produced
phantom profit. The Kritz or Treat Canteen is the example that surfaced it:

| | backpack.tf value | mannco.store |
|---|---|---|
| Craftable (Unique) | 1.05 keys | $3.94 |
| **Non-Craftable** | **4 keys** | **$18.99** |

A 4x difference on the same base item. The old code emitted two candidates
both called `Kritz or Treat Canteen`, so the 4-key non-craftable value got
compared against craftable listings and a ~3 key "hold profit" appeared out
of nothing.

Non-craftable items now carry backpack.tf's own `Non-Craftable ` prefix
throughout -- and that prefix is a **valid classifieds sku**, confirmed
live: querying `Non-Craftable Kritz or Treat Canteen` returns 16 listings,
every one flagged `flag_cannot_craft`, while the bare name returns 0. So
these aren't dropped, they're scanned correctly as the separate items they
are. Three places had to agree:

- `sources/bptf_prices.py` builds the prefixed name and records
  `PriceCandidate.craftable`.
- `sources/backpacktf.py` filters snapshot listings by each listing's own
  `flag_cannot_craft`, as a second line of defence behind the sku.
- `sources/mannco.py` indexes its uncraftable rows under the same prefix
  (it used to discard them -- safe but lossy, and unnecessary once the two
  markets have distinct names).

Verified end-to-end after the fix:

```
Kritz or Treat Canteen ... no buy order | accepted value 1.05 keys | mannco.store 2.05 keys
Non-Craftable Kritz or Treat Canteen ... buy order 3.00 keys | accepted value 4.00 keys
```

## Matching mannco's item names

A full scan once reported `mannco.store... no quote` for all 247 items in
the pool while those items were plainly listed on the site. Three separate
bugs, all in how `sources/mannco.py` turned the price list into a lookup:

1. **Unusuals could never match.** mannco keeps the particle effect in its
   own field -- `{"name": "Unusual Tyrant's Helm", "effect": "★ Orbiting
   Fire"}` -- while backpack.tf's classifieds sku, and therefore this whole
   project, calls that item "Orbiting Fire Tyrant's Helm". The lookup was a
   plain name match, so **zero** Unusuals ever hit, and Unusuals are most of
   the watchlist. `_bptf_names()` now recomposes mannco's shape into
   backpack.tf's when the index is built.
2. **45,000 rows were being thrown away.** The index was `{row["name"]:
   row}`, but `name` identifies an *item*, not a listing -- the live
   response has 79,504 rows under 34,517 distinct names, so all but the
   last row per name was silently dropped. This wasn't just lost coverage,
   it produced **wrong prices**: "Earbuds" has rows at $17.29, $329,
   $699.99 and $1060, and the dict kept $1060 -- which is exactly the
   "Earbuds ... 551.14 keys" line in an earlier scan log. The index now
   keeps the cheapest row per name, which is the only one that answers
   "what would this cost me".
3. **Uncraftable copies shadowed craftable ones.** Same collision, e.g. an
   uncraftable Mann Co. Supply Crate Key ($4.61) hiding the craftable one
   ($1.77). Uncraftables are now excluded outright rather than
   deprioritized -- they're a different item, they won't fill a buy order
   placed for a craftable one, and quoting their lower price would
   manufacture deals that can't actually be completed (the same failure
   mode as the conditional buy orders above).

Items are also indexed under one alias with a leading "The" added or
removed, since the two sites disagree about it item by item ("The Team
Captain" vs "Team Captain"). Exact names always beat aliases.

Measured against a live 272-item eligible pool afterwards: **120 items
quoted (44%), including 100 of 251 Unusuals**, up from 0 Unusuals. The
remaining misses are genuine -- mannco simply isn't stocking that
effect/item combination right now, which is normal for Unusuals.

The on-disk cache carries a `cache_version`; a cache written in the old
format is discarded rather than misread. The JWT inside it is kept
regardless, since it's format-independent and rate-limited to one login per
hour.

## When the network fails

A pass makes hundreds of HTTP calls over ~40 minutes, so some of them will
fail. Failures are handled by how much they actually cost you:

- **The price-schema fetch** (`/IGetPrices/v4`) gates the entire pass -- no
  schema means no watchlist -- so it's retried up to twice with backoff
  (5s, 20s) before giving up. If it still fails but a previous copy is
  cached, that copy is reused with a `[warn]` rather than losing the pass:
  backpack.tf only refreshes this pricelist every 900s anyway, so a
  slightly stale one is worth far more than scanning nothing.
- **A single item's request** costs only that item. It's reported as
  `FAILED` and the scan moves on -- and the item is deliberately *not*
  marked scanned, so rotation picks it up again soon instead of putting it
  on the 24h cooldown.
- **Five item requests failing in a row** is treated as a different thing
  entirely: that's the network or the rate limit talking, not the items.
  The pass stops there and says so. This came from a real run where the
  last 42 items each failed identically with a 429, spending ~7 minutes to
  learn nothing -- caused by two scans running at once against the same API
  key (backpack.tf counts requests per key, not per process).

Every one of these prints **one short line**, not a raw exception. A
requests/urllib3 failure stringifies into a three-clause wall of internals
that also contains the full request URL -- and backpack.tf takes the API key
as a *query parameter*, so printing the raw error leaks your credentials
into `result.log`. `neterrors.py` translates the exception into a diagnosis
(`can't reach api.backpack.tf -- DNS lookup failed (no internet
connection?)`) and redacts `key=` / `token=` out of anything it doesn't
recognize.

`--once` and `--full` **exit nonzero** when a pass couldn't finish, so an
unattended caller can tell "scanned everything, found no deals" (exit 0 -- a
normal and common result) from "the scan never really ran" (exit 1).

## What this deliberately does NOT do

- No Steam login, no sending/accepting trade offers, no moving real items
  or money. It's a decision-support tool, not an auto-trader.
- No real liquidity/volume modeling -- backpack.tf's own price schema
  doesn't expose a listing-count field, so "common/liquid" is approximated
  with a price band + repricing-recency proxy (see "Dynamic watchlist
  discovery"), tunable via `WATCH_*` env vars, not something the API tells
  us directly.

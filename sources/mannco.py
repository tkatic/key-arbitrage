"""mannco.store integration -- sell-side prices.

Confirmed against mannco.store's published OpenAPI spec
(https://docs.mannco.store/openapi.json, server https://api.mannco.store)
and a live login call during development -- unlike backpack.tf's listing
shape, this one isn't a guess:

  POST /user/login {"apiKey": ...}
    -> {"err": false, "success": true, "content": {"jwt": "..."}}

  GET /item/prices?game=440&outofstock=0   (Authorization: Bearer <jwt>)
    -> the docs show this wrapped as {"err", "success", "content": [...]},
       but a live call returned a bare JSON array of
       {"name": ..., "craftable": 1, "effect": "", "url": ..., "assetcount": N, "price": ...}
       instead -- _get_prices() below handles both shapes.
    Rate limit: 1 request per 5 minutes PER API KEY, documented directly on
    this endpoint (https://docs.mannco.store/api-reference/authentication).

Persisting the JWT and price cache to disk (data/mannco_cache.json) --
Confirmed live 429s on /user/login when running `python main.py --once`
twice in quick succession: each process used to hold its JWT and price
cache only in memory, so every fresh process re-logged-in and re-fetched
prices from scratch, even seconds after a previous process already had a
valid session. mannco's own auth docs say to do exactly the opposite --
"Store the JWT securely... it expires ~31 days after issue" -- so both are
now cached to disk and reused across process runs, not just within one:
a second `--once` launched moments later reuses the first's JWT and (if
still within PRICE_REFRESH_SECONDS) its price list, with zero requests
to mannco at all. This also finally respects the "1 request per 5 minutes"
limit *across* runs, not just within a single long-lived process. Note
mannco's JWTs are IP-bound per their docs -- a network change invalidates
the cached token, handled below by re-authenticating once on a 401/403.

/user/login turns out to be rate-limited too, despite not being documented
on https://docs.mannco.store/api-reference/authentication -- confirmed
live via a real 429 body with proper rate-limit headers:
`X-RateLimit-Limit: 1`, `Retry-After: 481`, `X-RateLimit-Reset` landing
exactly on the next UTC hour boundary -- i.e. 1 login per hour, reset on
the hour. Since the JWT cache above already means login only happens once
every ~31 days in normal use, this should rarely matter -- it mostly bit
during this project's own rapid-fire testing before the cache existed. But
in case it's ever hit for real (e.g. the very first run happening to land
in an already-exhausted window), the Retry-After value is parsed and
persisted as `login_blocked_until`, so every subsequent call -- across
processes -- fails fast locally with a clear wait time instead of hammering
mannco with repeated 429s (confirmed live: previously this fired once per
watchlist item per pass, since a failed first fetch left the price cache
empty and every following item retried auth from scratch).

`price` is in **cents** -- previously an open question (the docs' example
`"price": 1` is a placeholder, too small to tell), now settled against live
data: a craftable Mann Co. Supply Crate Key comes back as `177`, and a key's
street price is around $2. $1.77 is a real listing; $177 is not.

Matching backpack.tf's item names to mannco's is the whole difficulty here,
and three separate mismatches were making this source look almost useless --
every one of 247 items in a full scan came back "no quote" for Unusuals,
which is what prompted the investigation:

  1. mannco splits the particle effect into its own field. An Unusual is
     `{"name": "Unusual Tyrant's Helm", "effect": "★ Orbiting Fire"}`,
     where backpack.tf's classifieds sku -- and therefore everything else in
     this project -- calls it "Orbiting Fire Tyrant's Helm". A direct name
     lookup could never match a single Unusual, which is most of the
     watchlist. _bptf_names() below recomposes mannco's shape into
     backpack.tf's.
  2. `name` is not unique -- it identifies an *item*, not a listing. The
     live response has 79,504 rows under 34,517 distinct names, so keying a
     dict by name (what this used to do) silently dropped 45k rows and kept
     whichever happened to come last. Live example: "Earbuds" has four rows
     at $17.29, $329, $699.99 and $1060 -- the old code quoted $1060, the
     most expensive one, when $17.29 was there the whole time. The index
     keeps the **cheapest** row per name now, which is the only one that
     matters when the question is "what would it cost me to acquire this".
  3. Craftable and Uncraftable variants share a name too, and collided the
     same way -- an uncraftable Mann Co. Supply Crate Key ($4.61) was
     shadowing the craftable one ($1.77). They're genuinely different items
     that trade at genuinely different prices, so they're indexed under
     different names now: non-craftable rows get the same "Non-Craftable "
     prefix backpack.tf uses (see sources/bptf_prices.py). Mixing them is
     the same class of mistake as the conditional buy orders in
     conditions.py -- a price you can't actually transact at.

The index is also keyed under one alias per item, adding or removing a
leading "The" ("The Team Captain" <-> "Team Captain"), since the two sites
disagree about that on a lot of items. Exact names always win over aliases.
"""

import json
import os
import time
from typing import Optional

import requests

from .base import SellPriceSource, SellQuote

BASE_URL = "https://api.mannco.store"
JWT_REFRESH_MARGIN_SECONDS = 3600
JWT_LIFETIME_SECONDS = 30 * 24 * 3600  # ~31 days per docs
CACHE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "mannco_cache.json")
DEFAULT_RETRY_AFTER_SECONDS = 300.0  # fallback if a 429 response has neither header

# How long a fetched price list is used before even *trying* to refresh.
# The server-side limit is 1 request per 5 minutes, but matching the TTL to
# the limit (what this used to do) was the wrong reading of it: it meant a
# 48-minute scan refreshed ~9 times, and every one of those was a chance to
# get a 429 that cost quotes for the rest of the pass. A store's prices
# don't move meaningfully within an hour, and the whole list arrives in one
# request, so one refresh per hour -- shared across runs via the disk
# cache -- is both plenty fresh and almost impossible to rate-limit.
PRICE_REFRESH_SECONDS = 3600.0

# Longest this will sit and wait out a server-side cooldown when the caller
# says waiting is preferable to going without (see may_wait). mannco's
# /user/login limit resets on the hour, so an hour is the realistic worst
# case; anything longer than this is treated as "not worth blocking on".
MAX_WAIT_SECONDS = 3600.0

# Bumped whenever the on-disk index changes shape *or* how it spells its
# keys -- an older cache is discarded rather than misread. v1 stored the raw
# name->row dict that lost 45k rows to name collisions (see module
# docstring); v2 keyed craftable rows only, so v3's "Non-Craftable " names
# would never have matched anything in it.
CACHE_VERSION = 3

UNUSUAL_PREFIX = "Unusual "
# Must match sources/bptf_prices.py's NON_CRAFTABLE_PREFIX -- both sides
# have to spell a non-craftable item the same way for the lookup to meet.
NON_CRAFTABLE_PREFIX = "Non-Craftable "


class RateLimited(RuntimeError):
    """A 429 from mannco, carrying how long the server said to wait. Kept
    distinct from other failures because it's the one kind that's worth
    sitting out rather than giving up on -- see MannCoStore.get_sell_price's
    may_wait."""

    def __init__(self, endpoint: str, retry_after: float):
        super().__init__(f"mannco.store {endpoint} rate-limited -- retry in {retry_after:.0f}s")
        self.endpoint = endpoint
        self.retry_after = retry_after


def _parse_retry_after(resp) -> float:
    """Seconds to wait before retrying, from a 429's Retry-After header (or
    X-RateLimit-Reset as a fallback) -- confirmed live that mannco.store
    sends both on /user/login 429s."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(float(retry_after), 0.0)
        except ValueError:
            pass
    reset = resp.headers.get("X-RateLimit-Reset")
    if reset:
        try:
            return max(float(reset) - time.time(), 0.0)
        except ValueError:
            pass
    return DEFAULT_RETRY_AFTER_SECONDS


def _base_variants(base: str) -> list:
    """The item name as given, plus the same name with a leading "The"
    added or removed -- backpack.tf and mannco disagree about it item by
    item ("The Team Captain" vs "Team Captain"). Exact form first; callers
    treat the rest as lower-priority aliases."""
    base = base.strip()
    if not base:
        return []
    if base.startswith("The "):
        return [base, base[4:]]
    # "The Taunt: Spin-to-Win" is not a name either site would ever use --
    # skipping the alias keeps a few thousand dead keys out of the index.
    if base.startswith("Taunt:"):
        return [base]
    return [base, f"The {base}"]


def _bptf_names(entry: dict) -> list:
    """backpack.tf-style name(s) this mannco row should answer to, exact
    form first, or [] if it maps to nothing this project ever looks up.

    Unusuals are the interesting case: mannco keeps the particle effect in
    its own `effect` field with a leading star ("★ Orbiting Fire") on top of
    an "Unusual <base item>" name, while backpack.tf's classifieds sku --
    which is what discovery.py builds and analyzer.py searches by -- is
    "<effect> <base item>". Recomposed here rather than at lookup time so
    it costs one pass over the price list instead of one per query."""
    name = (entry.get("name") or "").strip()
    if not name:
        return []

    effect = (entry.get("effect") or "").replace("★", "").strip()
    if not effect:
        names = _base_variants(name)
    elif not name.startswith(UNUSUAL_PREFIX):
        # "Strange Unusual <item>" and friends: real items, but backpack.tf's
        # price schema doesn't produce names in that shape (see
        # sources/bptf_prices.py), so nothing would ever query for them. Left
        # out rather than guessed at.
        return []
    else:
        names = [f"{effect} {base}" for base in _base_variants(name[len(UNUSUAL_PREFIX):])]

    # Craftability is part of the name on the backpack.tf side, so it has to
    # be here too. These used to be dropped instead, which was safe but
    # lossy; now that the two markets have distinct names they can't be
    # confused for each other, so a non-craftable price is real information
    # about a real (separately priced, sometimes 4x different) item.
    if not entry.get("craftable"):
        return [f"{NON_CRAFTABLE_PREFIX}{n}" for n in names]
    return names


def _cheapest(index: dict, key: str, price_cents: float, url: str):
    """Keeps the lowest-priced row per name. mannco's `name` identifies an
    item, not a listing -- the same item appears once per price tier it has
    stock at -- and the cheapest is the only one that answers "what would
    this cost me to acquire"."""
    existing = index.get(key)
    if existing is None or price_cents < existing[0]:
        index[key] = [price_cents, url]


def build_index(items: list) -> dict:
    """{backpack.tf-style name: [cheapest_price_cents, url]} from a raw
    /item/prices response."""
    exact: dict = {}
    aliases: dict = {}

    for entry in items:
        if not isinstance(entry, dict):
            continue
        try:
            price_cents = float(entry.get("price"))
        except (TypeError, ValueError):
            continue
        if price_cents <= 0:
            continue

        names = _bptf_names(entry)
        if not names:
            continue
        url = entry.get("url", "") or ""
        _cheapest(exact, names[0], price_cents, url)
        for alias in names[1:]:
            _cheapest(aliases, alias, price_cents, url)

    # An alias never displaces a name mannco actually uses -- it only fills
    # a gap where the two sites spell the same item differently.
    for key, value in aliases.items():
        exact.setdefault(key, value)
    return exact


class MannCoStore(SellPriceSource):
    name = "mannco.store"

    def __init__(
        self,
        api_key: str,
        game_appid: int = 440,
        cache_path: str = CACHE_PATH,
        refresh_seconds: float = PRICE_REFRESH_SECONDS,
        max_wait_seconds: float = MAX_WAIT_SECONDS,
        fee_percent: float = 0.0,
        fee_flat_usd: float = 0.0,
    ):
        self.api_key = api_key
        self.game_appid = game_appid
        self.cache_path = cache_path
        self.refresh_seconds = refresh_seconds
        self.max_wait_seconds = max_wait_seconds
        # Checkout processing fees, applied to every quote this source
        # returns -- see _checkout_price(). Not a display detail: an
        # understated acquisition cost turns losses into "deals".
        self.fee_percent = fee_percent
        self.fee_flat_usd = fee_flat_usd
        self._session = requests.Session()
        self._jwt: Optional[str] = None
        self._jwt_obtained_at: float = 0.0
        self._price_cache: Optional[dict] = None
        self._price_cache_at: float = 0.0
        self._login_blocked_until: float = 0.0
        self._prices_blocked_until: float = 0.0
        # One "serving stale prices" notice per episode, not one per item --
        # a pass asks for hundreds of quotes and they'd all report the same
        # thing. Reset once a refresh succeeds.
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
        # Only reuse a cached session/price list that belongs to this API
        # key -- switching keys shouldn't silently reuse a different
        # account's JWT or (potentially region/account-specific) prices.
        if data.get("api_key") != self.api_key:
            return
        self._jwt = data.get("jwt")
        self._jwt_obtained_at = data.get("jwt_obtained_at", 0.0)
        self._login_blocked_until = data.get("login_blocked_until", 0.0)
        # Persisted so a cooldown one process ran into is respected by the
        # next one -- the limit is per API key, so it outlives any one run.
        self._prices_blocked_until = data.get("prices_blocked_until", 0.0)
        # A cache written by an older format is dropped, not reinterpreted --
        # the JWT above is still worth keeping (it's format-independent and
        # expensive to replace, 1 login/hour), only the prices are re-fetched.
        if data.get("cache_version") == CACHE_VERSION:
            self._price_cache = data.get("price_cache")
            self._price_cache_at = data.get("price_cache_at", 0.0)

    def _save_cache(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = f"{self.cache_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cache_version": CACHE_VERSION,
                    "api_key": self.api_key,
                    "jwt": self._jwt,
                    "jwt_obtained_at": self._jwt_obtained_at,
                    "price_cache": self._price_cache,
                    "price_cache_at": self._price_cache_at,
                    "login_blocked_until": self._login_blocked_until,
                    "prices_blocked_until": self._prices_blocked_until,
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
        os.replace(tmp, self.cache_path)

    def _wait_out(self, seconds: float, endpoint: str) -> bool:
        """Sleep off a server-side cooldown, if the caller allowed waiting
        and it's short enough to be worth it. Says so on the way in -- a
        silent multi-minute pause mid-scan is indistinguishable from a hang,
        and this one is deliberate. Ctrl+C still interrupts normally.
        Returns True if the wait actually happened."""
        if seconds <= 0:
            return True
        if seconds > self.max_wait_seconds:
            return False
        print(f"\n  [mannco.store] rate-limited on {endpoint} -- waiting {seconds:.0f}s "
              f"for the timer to reset rather than skipping the quote", flush=True)
        time.sleep(seconds)
        return True

    def _ensure_authenticated(self, force: bool = False, may_wait: bool = False):
        now = time.time()
        if not force and self._jwt and (now - self._jwt_obtained_at) < (
            JWT_LIFETIME_SECONDS - JWT_REFRESH_MARGIN_SECONDS
        ):
            return

        # Checked regardless of `force` -- this reflects a real, server-
        # enforced cooldown (confirmed live via a 429 with Retry-After), not
        # something a forced re-auth should be allowed to bypass locally.
        remaining = self._login_blocked_until - now
        if remaining > 0:
            if not (may_wait and self._wait_out(remaining, "/user/login")):
                raise RateLimited("/user/login", remaining)

        resp = self._session.post(
            f"{BASE_URL}/user/login", json={"apiKey": self.api_key}, timeout=15
        )
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp)
            self._login_blocked_until = time.time() + retry_after
            self._save_cache()
            # One retry after sitting out the cooldown -- mannco's login
            # limit resets on the hour, so this is a real wait, not a spin.
            if may_wait and self._wait_out(retry_after, "/user/login"):
                self._login_blocked_until = 0.0
                resp = self._session.post(
                    f"{BASE_URL}/user/login", json={"apiKey": self.api_key}, timeout=15
                )
                if resp.status_code == 429:
                    retry_after = _parse_retry_after(resp)
                    self._login_blocked_until = time.time() + retry_after
                    self._save_cache()
                    raise RateLimited("/user/login", retry_after)
            else:
                raise RateLimited("/user/login", retry_after)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"mannco.store login failed: {data.get('content')}")
        jwt = (data.get("content") or {}).get("jwt")
        if not jwt:
            raise RuntimeError(f"Unexpected login response shape from mannco.store: {data}")
        self._jwt = jwt
        self._jwt_obtained_at = time.time()
        self._login_blocked_until = 0.0
        self._save_cache()

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._jwt}"}

    def _request_prices(self):
        return self._session.get(
            f"{BASE_URL}/item/prices",
            params={"game": self.game_appid, "outofstock": 0},
            headers=self._auth_headers(),
            timeout=20,
        )

    def _fetch_prices(self, may_wait: bool = False) -> list:
        resp = self._request_prices()
        if resp.status_code in (401, 403):
            # Cached JWT (possibly loaded from a previous process, or from
            # before an IP change -- mannco's JWTs are IP-bound per their
            # docs) is no longer accepted. Re-authenticate once and retry,
            # rather than failing on a session that looked valid locally.
            self._ensure_authenticated(force=True, may_wait=may_wait)
            resp = self._request_prices()
        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp)
            self._prices_blocked_until = time.time() + retry_after
            self._save_cache()
            # Documented limit: 1 request/5min/key. Waiting it out beats
            # going without -- a missing price list costs every remaining
            # item in the pass its cross-market quote, and 5 minutes is
            # nothing next to a scan measured in hours.
            if not (may_wait and self._wait_out(retry_after, "/item/prices")):
                raise RateLimited("/item/prices", retry_after)
            self._prices_blocked_until = 0.0
            resp = self._request_prices()
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp)
                self._prices_blocked_until = time.time() + retry_after
                self._save_cache()
                raise RateLimited("/item/prices", retry_after)
        resp.raise_for_status()
        data = resp.json()

        # Docs show this wrapped as {"err", "success", "content": [...]}, but
        # a live call returned a bare JSON array instead -- handle both.
        if isinstance(data, list):
            return data
        if not data.get("success", True):
            raise RuntimeError(f"mannco.store /item/prices failed: {data.get('content')}")
        return data.get("content") or data.get("items") or []

    def _age_note(self) -> str:
        if not self._price_cache_at:
            return "age unknown"
        age = time.time() - self._price_cache_at
        if age < 5400:
            return f"{age / 60:.0f} min old"
        if age < 172800:
            return f"{age / 3600:.1f} hours old"
        return f"{age / 86400:.1f} days old"

    def _serve_stale(self, reason: str) -> dict:
        """Fall back to the price list already on hand. Prices this old are
        worth far more than no prices at all -- the alternative is every
        remaining item in the pass silently reporting "no quote", which is
        exactly the failure that made this source look useless.

        Said once per episode rather than once per item: a pass asks for
        hundreds of quotes and they would all report the same thing."""
        if self._stale_warned:
            return self._price_cache or {}
        self._stale_warned = True
        if self._price_cache is None:
            print(f"\n  [mannco.store] {reason} -- and nothing is cached yet, so this pass "
                  f"has no mannco prices at all", flush=True)
            return {}
        print(f"\n  [mannco.store] {reason} -- continuing with the cached price list "
              f"({self._age_note()})", flush=True)
        return self._price_cache

    def _get_prices(self, may_wait: bool = False) -> dict:
        """The {backpack.tf-style name: [cheapest_price_cents, url]} index.

        Refreshed at most once per `refresh_seconds` and shared across
        processes via the disk cache, so a normal pass makes zero requests
        to mannco. When a refresh is due but the server says to back off,
        `may_wait` decides between sitting the cooldown out (the caller
        needs this quote) and carrying on with the prices already in hand
        (it doesn't) -- either way the existing list is never thrown away
        just because a refresh failed."""
        now = time.time()
        if self._price_cache is not None and (now - self._price_cache_at) < self.refresh_seconds:
            return self._price_cache

        # A cooldown a previous attempt (or a previous process) already ran
        # into -- checked before spending a request to be told the same
        # thing, which is what used to turn one 429 into one per item.
        remaining = self._prices_blocked_until - now
        if remaining > 0 and not (may_wait and self._wait_out(remaining, "/item/prices")):
            return self._serve_stale(f"refresh on cooldown for another {remaining:.0f}s")

        try:
            self._ensure_authenticated(may_wait=may_wait)
            index = build_index(self._fetch_prices(may_wait=may_wait))
        except RateLimited as exc:
            return self._serve_stale(
                f"{exc.endpoint} rate-limited for another {exc.retry_after:.0f}s"
            )
        except Exception as exc:
            if self._price_cache is None:
                raise
            # Don't retry a broken refresh on every subsequent item.
            self._prices_blocked_until = time.time() + DEFAULT_RETRY_AFTER_SECONDS
            return self._serve_stale(f"refresh failed ({exc})")

        self._price_cache = index
        self._price_cache_at = time.time()
        self._prices_blocked_until = 0.0
        self._stale_warned = False
        self._save_cache()
        return self._price_cache

    def get_cached_price_count(self) -> int:
        """Number of names the index can answer for (fetches and builds it
        if needed). Not the same as mannco's item count -- Unusuals are
        indexed once per effect, and most items also carry a "The" alias."""
        return len(self._get_prices())

    def stocked_names(self) -> list:
        """Every backpack.tf-style name in the cached price list -- see
        SellPriceSource.stocked_names. Note this includes the "The <item>"
        aliases build_index() adds, so a caller enumerating variants will see
        both spellings of some items and should dedupe on price/url if that
        matters."""
        return sorted(self._get_prices().keys())

    def _checkout_price(self, listed_usd: float) -> float:
        """What a listed price actually costs at checkout.

        mannco adds processing fees on top of the subtotal rather than
        folding them into listed prices, and the fee is a flat charge plus a
        percentage. Fitted to four real checkouts:

            subtotal $ 3.50 -> $0.66 processing   (2 keys)
            subtotal $ 5.28 -> $0.74 processing   (3 keys)
            subtotal $ 7.61 -> $0.83 processing   (Bill's Hat)
            subtotal $25.88 -> $1.57 processing   (Strange Disciplinary Action)

        Least squares over those gives $0.5219 + 4.0509%, which reproduces
        all four to the cent. (Note the flat term is not a whole number of
        cents -- a search restricted to whole cents finds no fit at all, so
        it's presumably a percentage-of-something rounded downstream.)

        Getting this shape right matters more than it looks, because the flat
        term dominates small purchases and vanishes on large ones. Read as a
        pure percentage, the $3.50 basket implies 18.9% and the $25.88 basket
        6.1% -- and an early estimate from a single small basket landed on
        14%, which overstates the fee on anything expensive by roughly 10
        percentage points. That is more than enough to hide real deals, in
        the same way understating it invents fake ones.

        The flat part is charged per *transaction*, so this is only exact for
        buying one item at a time, which is what a flip is. Buying several
        things at once amortizes it and costs less per item than this
        assumes -- the estimate errs toward caution either way."""
        return listed_usd * (1 + self.fee_percent / 100) + self.fee_flat_usd

    def get_sell_price(self, item_name: str, may_wait: bool = False) -> Optional[SellQuote]:
        """may_wait=True lets this sit out a mannco rate-limit cooldown
        rather than answering None -- see SellPriceSource.get_sell_price.
        Only ever costs time when the price list is actually due for a
        refresh; a cached list answers immediately either way."""
        entry = self._get_prices(may_wait=may_wait).get(item_name)
        if not entry:
            return None
        price_cents, url = entry[0], entry[1]
        return SellQuote(
            source_name=self.name,
            item_name=item_name,
            # cents -> dollars (cents confirmed live, see module docstring),
            # then checkout fees on top -- what you'd actually pay.
            price_usd=self._checkout_price(float(price_cents) / 100),
            url=f"https://mannco.store/item/{url}" if url else "",
            fee_percent=self.fee_percent,
            fee_flat_usd=self.fee_flat_usd,
        )

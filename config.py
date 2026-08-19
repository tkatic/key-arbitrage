"""Loads configuration from environment / .env file."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    bptf_api_key: str
    bptf_token: str
    mannco_api_key: str
    discord_webhook_url: str

    # Separate thresholds since a hold deal isn't instant -- you're tying up
    # keys until you find your own buyer, not cashing out immediately -- so
    # it's reasonable to demand a bigger margin before it counts as a deal.
    min_profit_flip_keys: float
    min_profit_hold_keys: float
    budget_keys: float
    max_profit_percent: float
    poll_interval_seconds: int
    bptf_request_delay_seconds: float

    # Manual pricing input -- see .env.example for why these aren't fetched live.
    key_price_ref: float
    ref_price_usd: float

    # Dynamic watchlist discovery -- see discovery.py.
    watch_min_price_keys: float
    watch_max_price_keys: float
    watch_max_age_days: float
    watch_max_items: int
    unusual_only: bool
    hats_only: bool

    # How many hours before an already-scanned item becomes eligible again --
    # see scan_state.py. This is what makes repeated --once runs (and
    # successive passes of the continuous loop) rotate through the full
    # eligible pool instead of re-checking the same WATCH_MAX_ITEMS items.
    rescan_cooldown_hours: float

    # mannco.store price-list handling -- see sources/mannco.py. The list is
    # one request covering every item and is cached to disk across runs, so
    # refreshing it hourly rather than every 5 minutes is what keeps a long
    # scan from tripping mannco's rate limit at all.
    mannco_price_refresh_seconds: float
    mannco_max_wait_seconds: float

    # quicksell.store -- no API key, no account; see sources/quicksell.py.
    quicksell_enabled: bool
    quicksell_price_refresh_seconds: float

    # mannco.store checkout processing fees, applied to every mannco quote
    # (see sources/mannco.py _checkout_price) -- not just the key
    # comparison. A listed price is not what you pay.
    mannco_fee_percent: float
    mannco_fee_flat_usd: float

    # Fees applied to the "cheapest keys" comparison (see keyprices.py).
    # Split by how you'd pay, since that's what determines the fee: an
    # in-game trade has none, a card purchase may. Both default to 0 --
    # no buy-side fee is documented for any configured source.
    key_trade_fee_percent: float
    key_cash_fee_percent: float

    # research.py only -- see steam_market.py for why Steam is deliberately
    # not wired into the scanner. STN is not implemented yet; the key is read
    # so the value is in place the moment the integration lands.
    steam_market_enabled: bool
    stn_api_key: str

    @property
    def key_price_usd(self) -> float:
        return self.key_price_ref * self.ref_price_usd


def load_config() -> Config:
    return Config(
        bptf_api_key=os.getenv("BPTF_API_KEY", ""),
        bptf_token=os.getenv("BPTF_TOKEN", ""),
        mannco_api_key=os.getenv("MANNCO_API_KEY", ""),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", ""),
        min_profit_flip_keys=float(os.getenv("MIN_PROFIT_FLIP_KEYS", "2") or "2"),
        min_profit_hold_keys=float(os.getenv("MIN_PROFIT_HOLD_KEYS", "2") or "2"),
        budget_keys=float(os.getenv("BUDGET_KEYS", "0") or "0"),
        # A deal profitable by more than this is treated as implausible --
        # almost certainly a missed condition (see conditions.py) rather
        # than a real opportunity -- and discarded rather than reported.
        # 0/blank disables this check entirely.
        max_profit_percent=float(os.getenv("MAX_PROFIT_PERCENT", "150") or "0"),
        poll_interval_seconds=int(os.getenv("POLL_INTERVAL_SECONDS", "300")),
        # 10.5s is safely under backpack.tf's confirmed default limit of 6
        # requests/60s. Lower to ~1.05s if you're on backpack.tf Premium (60/60s).
        bptf_request_delay_seconds=float(os.getenv("BPTF_REQUEST_DELAY_SECONDS", "10.5")),
        key_price_ref=float(os.getenv("KEY_PRICE_REF", "0") or "0"),
        ref_price_usd=float(os.getenv("REF_PRICE_USD", "0") or "0"),
        watch_min_price_keys=float(os.getenv("WATCH_MIN_PRICE_KEYS", "5") or "5"),
        # Defaults to BUDGET_KEYS when set -- no point discovering candidates
        # you can't afford to act on anyway.
        watch_max_price_keys=float(
            os.getenv("WATCH_MAX_PRICE_KEYS") or os.getenv("BUDGET_KEYS") or "60"
        ),
        watch_max_age_days=float(os.getenv("WATCH_MAX_AGE_DAYS", "3") or "3"),
        watch_max_items=int(os.getenv("WATCH_MAX_ITEMS", "25") or "25"),
        unusual_only=_as_bool(os.getenv("UNUSUAL_ONLY", "false")),
        hats_only=_as_bool(os.getenv("HATS_ONLY", "false")),
        rescan_cooldown_hours=float(os.getenv("RESCAN_COOLDOWN_HOURS", "24") or "24"),
        mannco_price_refresh_seconds=float(
            os.getenv("MANNCO_PRICE_REFRESH_SECONDS", "3600") or "3600"
        ),
        # 0 disables waiting entirely -- a rate-limited quote then just
        # falls back to the cached price list, as it did before.
        mannco_max_wait_seconds=float(os.getenv("MANNCO_MAX_WAIT_SECONDS", "3600") or "3600"),
        quicksell_enabled=_as_bool(os.getenv("QUICKSELL_ENABLED", "true")),
        quicksell_price_refresh_seconds=float(
            os.getenv("QUICKSELL_PRICE_REFRESH_SECONDS", "3600") or "3600"
        ),
        mannco_fee_percent=float(os.getenv("MANNCO_FEE_PERCENT", "0") or "0"),
        mannco_fee_flat_usd=float(os.getenv("MANNCO_FEE_FLAT_USD", "0") or "0"),
        key_trade_fee_percent=float(os.getenv("KEY_TRADE_FEE_PERCENT", "0") or "0"),
        key_cash_fee_percent=float(os.getenv("KEY_CASH_FEE_PERCENT", "0") or "0"),
        steam_market_enabled=_as_bool(os.getenv("STEAM_MARKET_ENABLED", "true")),
        stn_api_key=os.getenv("STN_API_KEY", ""),
    )


def _as_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")

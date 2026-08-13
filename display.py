"""Small formatting helpers for readable console output."""

import os
import sys

WIDTH = 64

if sys.platform == "win32":
    # Legacy Windows consoles (cmd.exe, old conhost) need VT100/ANSI escape
    # processing explicitly enabled -- calling os.system("") is a harmless
    # side-effecting no-op that triggers conhost to turn it on, a long-
    # standing trick (used by e.g. pip's own colored output) that avoids
    # pulling in a dependency (colorama) just for this. Modern Windows
    # Terminal / PowerShell 7 already support ANSI natively either way.
    os.system("")

# Colors are skipped -- text prints unchanged -- whenever stdout isn't a
# real terminal (piped to a file, `| Tee-Object`, etc., per the NO_COLOR
# convention: https://no-color.org) so redirected output/log files stay
# clean plain text instead of filling with escape-code garbage.
USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

_RESET = "\033[0m"
_BOLD = "\033[1m"
_GREEN = "\033[32m"
_BRIGHT_GREEN = "\033[92m"
_BRIGHT_CYAN = "\033[96m"
_BRIGHT_YELLOW = "\033[93m"


def colorize(text: str, *codes: str) -> str:
    if not USE_COLOR or not codes:
        return text
    return "".join(codes) + text + _RESET


def flip_alert(text: str) -> str:
    """Loud, hard-to-miss styling for a found FLIP deal -- bold light
    (bright) green, since it's the instant, guaranteed-via-live-buy-order
    kind."""
    return colorize(text, _BOLD, _BRIGHT_GREEN)


def hold_alert(text: str) -> str:
    """Same treatment as flip_alert but a darker, non-bright green -- HOLD
    deals aren't instant (you source your own buyer), so they're kept
    visually distinct at a glance rather than blending into flip alerts."""
    return colorize(text, _BOLD, _GREEN)


def deal_alert(text: str, deal_type: str = "flip") -> str:
    """Dispatches to flip_alert/hold_alert by deal type -- see analyzer.FLIP
    / analyzer.HOLD. Defaults to the flip (bright green) styling."""
    return hold_alert(text) if deal_type == "hold" else flip_alert(text)


def time_highlight(text: str) -> str:
    """Bold bright cyan -- scan-duration estimates and the countdown/spinner
    between passes, so timing info doesn't blend into plain status text."""
    return colorize(text, _BOLD, _BRIGHT_CYAN)


def rotation_highlight(text: str) -> str:
    """Bold bright yellow -- [rotation] progress lines and per-pass
    complete/deal-count summaries, so they stand out from ordinary
    progress/status output the same way deals and timing do."""
    return colorize(text, _BOLD, _BRIGHT_YELLOW)


def header(title: str):
    print("=" * WIDTH)
    print(f" {title}")
    print("=" * WIDTH)


def section(title: str):
    print()
    print(title)
    print("-" * len(title))


def line(label: str, value: str, ok: bool = True, indent: int = 1):
    marker = "  " if ok else "! "
    pad = "  " * indent
    print(f"{pad}{marker}{label:<26}: {value}")

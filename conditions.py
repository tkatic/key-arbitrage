"""Detects backpack.tf buy orders that only pay their listed price for a
special variant of an item, not the plain/stock item you'd actually get
from a cheap sell listing.

Real example that surfaced this (a live "Strange Byte'd Beak" buy order):
priced at 24 keys 12 ref, but its details text read "BEST RATES FOR PARTS!
Buying Strange Part Combos/Spells... I PAY +1 KEY MORE than others for good
combos!" -- i.e. that price only applies to an item with Strange Parts
and/or a Halloween Spell attached. The cheapest active sell listings for
the same item (~15-16 keys) were for plain items with neither, so this
"deal" was never actually fillable: buying the plain item and trying to
sell it into that buy order would get rejected or renegotiated down.

backpack.tf's API has no structured field for this -- conditions like this
only exist as free text in a listing's `details` field, written by the
trader. There's no way to parse this with certainty; what follows is a
keyword denylist tuned for precision over recall: it's built from terms
that (in TF2 trading vocabulary) almost always signal a requirement beyond
"any tradable copy of this item at this quality," rather than broad terms
like "paint" or "unusual" that show up in lots of ordinary listing text
too and would cause false positives.

A second real example caught the keyword list matching nothing at all on a
genuinely conditional listing: a "Strange Australium Flame Thrower" buy
order at 340 keys (vs. a ~22-23.7 key suggested value for a plain copy) --
340 = 167 keys for a Halloween Fire spell + 35 keys for Exorcism, i.e. a
spell-combo price, not a plain-item price. Its details used stylized
Unicode letters for emphasis (Mathematical Sans-Serif Bold -- "𝗦𝗣𝗘𝗟𝗟𝗘𝗗"
instead of "SPELLED"), which are entirely different codepoints from plain
ASCII, not merely a case difference -- `re.IGNORECASE` never had a chance
to match them. This is common stylistic flair in TF2 trading listings
(bold/italic/fullwidth Unicode blocks, used for visual emphasis), not an
attempt to evade filters, but it defeated a plain-ASCII keyword match all
the same.

Normalization now runs in three passes before matching (see `_normalize()`):

  1. `unicodedata.normalize("NFKC", ...)` -- folds compatibility-decomposable
     Unicode (Mathematical Alphanumeric Symbols, fullwidth forms, circled/
     enclosed letters and digits, superscripts, etc.) back to plain ASCII.
     Confirmed live this correctly turns the "𝗦𝗣𝗘𝗟𝗟𝗘𝗗" example above into
     "SPELLED". Also confirmed live that circled letters (e.g. "Ⓢ") *are*
     covered by this -- they carry a `<circle>` compatibility decomposition
     -- contrary to an earlier assumption in this file.
  2. Strip zero-width/invisible formatting characters (zero-width space/
     joiners, word joiner, BOM, soft hyphen) that traders sometimes insert
     between letters for stylized spacing -- NFKC leaves these untouched
     since they're not compatibility variants of anything, just invisible.
  3. Fold a small table of small-caps Latin (e.g. "ꜱᴘᴇʟʟ") and the handful
     of Cyrillic/Greek letters that are near-perfect visual look-alikes for
     Latin ones (e.g. Cyrillic "е" vs. Latin "e") -- neither has a Unicode
     compatibility decomposition, so NFKC doesn't touch them either, but
     both show up as stylistic choices in trading listings.

Matching itself now also tolerates common leetspeak digit/symbol
substitutions per letter (`5pell`, `$pell`, `k1llstreak`, etc.) -- each
keyword is expanded into a small character-class regex via `_fuzzy()`
rather than matched as a literal string, so "make the keywords bigger"
means the compiled pattern, not the source list; the keyword list itself
stays a plain, readable set of words.

This means some genuinely conditional buy orders can still slip through if
their wording doesn't match any keyword or uses an obfuscation trick well
outside normal trading stylization (e.g. a deliberately obscure homoglyph
not in the lookalike table). It's exactly why this tool is alert-only, not
an auto-trader -- always read the actual listing before trading on it.

A third real example, on the *same* item as the second one above: another
live "Strange Australium Flame Thrower" buy order, also 340 keys, whose
details read "ANY KS will try to pay more than others" -- no keyword
matched at all, since "KS" (common trader shorthand for "killstreak") isn't
"killstreak" as a substring. Added as `_CONDITION_WORD_KEYWORDS` below --
matched whole-word only (`\bks\b`), not folded into the fuzzy substring
list above, since a bare 2-letter substring match would false-positive on
ordinary words far too easily.

Also added: `effect:` -- unusual-weapon buy orders are frequently priced
per specific particle effect (e.g. "Effect: Isotope", "Effect: Cool",
"Effect: Hot" -- all three real, already-mapped weapon-only effects, see
effects.py particle IDs 701-703), which is the same kind of condition as
Strange Parts/Spells: the price only applies to a weapon with that exact
effect, not any unusual weapon. Matching the colon-anchored phrase itself,
rather than the three effect names individually, covers *any* named effect
a picky buy order might specify (there are dozens), while staying narrow
enough not to match ordinary sentences using the word "effect" on its own
("no effect on price," "in effect," etc.).

Given how often these two real examples alone slipped through undetected,
`analyzer.py` also applies a blunter backstop: `MAX_PROFIT_PERCENT` (see
config.py) discards any deal whose profit is implausibly large as probably
representing a missed condition rather than a real opportunity, regardless
of whether this file's keyword matching caught it.
"""

import re
import unicodedata

_CONDITION_KEYWORDS = [
    "spell",  # Halloween Spells
    "spelled",
    "strange part",
    "strange parts",
    "killstreak",  # basic/specialized/professional killstreak kits & sheens
    "killstreaker",
    "sheen",
    "festiv",  # festive / festivized
    "genuine only",
    "collector's",
    "collectors",
    "australium",
    "war paint",
    "warpaint",
    "unusualifier",
    "only accepting",
    "only buying",
    "must have",
    "must be",
    "need to have",
    "effect:",  # unusual-weapon buy orders naming a specific required particle
                # effect (e.g. "Effect: Isotope") -- see module docstring.
]

# Individual Halloween Spell names, from the TF2 wiki's Halloween Spell page.
#
# "spell" alone is not enough, confirmed by a real bad flip: seven buy orders
# for a Strange Disciplinary Action sat at ~38 keys against a ~37 key plain
# value, and the highest ones said only "Exorcism" -- one of them literally
# just that single word, another abbreviated to "Exo - listed price". Not one
# form of the word "spell" between them, so every keyword above missed and a
# ~1 key "profit" got reported on an item that was actually spelled, and
# therefore worth far more than a plain copy.
#
# Traders name the spell rather than the category because within spelled
# items the specific spell is the price, so this is the normal way to write
# these listings, not an edge case. Each name is matched with the same
# leetspeak/homoglyph fuzzing as everything else in this list.
_SPELL_KEYWORDS = [
    # Weapon spells -- the expensive ones, and the ones that get named alone.
    "exorcism",
    "gourd grenades",
    "sentry quad-pumpkins",
    "quad-pumpkins",
    "spectral flame",
    "squash rockets",
    # Paint spells. "die job" is the family name; the four below are the
    # actual colours and are what a listing usually says.
    "die job",
    "chromatic corruption",
    "putrescent pigmentation",
    "sinister staining",
    "spectral spectrum",
    # Footprint spells. "footprints" covers all seven colours on its own, but
    # the distinctive colour names are listed too since they're often written
    # without the word "footprints" at all.
    "footprints",
    "headless horseshoes",
    "horseshoes",
    "bruised purple",
    "corpse gray",
    "corpse grey",
    "gangreen",
    "rotten orange",
    "team spirit",
    "violent violet",
    # Voice spells.
    "voices from below",
    "voices below",
    "spectral snarl",
    "booming bark",
    "muffled moan",
    "cadaverous croak",
    "bottomless bass",
    "gravelly growl",
    "blood-curdling bellow",
    "deep downunder drawl",
    "creepy croon",
]

_CONDITION_KEYWORDS += _SPELL_KEYWORDS

# Matched as whole words only (word-boundary anchored, no leetspeak fuzzing
# -- see module docstring) rather than added to _CONDITION_KEYWORDS above,
# since bare substring matching would be too broad/risky for a 2-letter
# token like this.
_CONDITION_WORD_KEYWORDS = [
    "ks",  # common trader shorthand for "killstreak" -- see module docstring
    # Spell shorthands. Word-anchored rather than substring: "exo" as a bare
    # substring would fire on "exotic" and similar, but as a standalone word
    # it means Exorcism -- seen live as "24/7. Exo - listed price." on a buy
    # order for a spelled item.
    "exo",
    "exos",
    "voices",  # "Voices from Below", routinely written as just "Voices"
]

# Zero-width/invisible formatting characters -- see module docstring point 2.
# Built from explicit codepoints via chr() rather than embedding the actual
# invisible characters in this file, where they'd be impossible to tell
# apart from a stray space in a diff or on re-read: zero-width space (200B),
# zero-width non-joiner (200C), zero-width joiner (200D), word joiner
# (2060), zero-width no-break space / BOM (FEFF), soft hyphen (00AD).
_INVISIBLE_CODEPOINTS = (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x00AD)
_INVISIBLE_CHARS = re.compile("[" + "".join(chr(c) for c in _INVISIBLE_CODEPOINTS) + "]")

# Small-caps Latin (Phonetic Extensions/Latin Extended blocks) and the
# common Cyrillic/Greek letters that are visually near-identical to Latin
# ones -- see module docstring point 3. Deliberately scoped to the letters
# that actually appear in _CONDITION_KEYWORDS above, not a full confusables
# table (Unicode's own is thousands of entries and overkill here).
_LOOKALIKE_MAP = str.maketrans(
    {
        # small caps -> lowercase latin
        "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g",
        "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n",
        "ᴏ": "o", "ᴘ": "p", "ʀ": "r", "ʁ": "r", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u",
        "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
        # Cyrillic look-alikes -> latin
        "а": "a", "А": "a", "е": "e", "Е": "e", "о": "o", "О": "o", "р": "p",
        "Р": "p", "с": "c", "С": "c", "х": "x", "Х": "x", "у": "y", "У": "y",
        "ѕ": "s", "Ѕ": "s", "і": "i", "І": "i", "к": "k", "К": "k", "м": "m",
        "М": "m", "н": "h", "Н": "h", "т": "t", "Т": "t", "в": "b", "В": "b",
        # Greek look-alikes -> latin
        "α": "a", "ε": "e", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "κ": "k",
    }
)

# Per-letter leetspeak digit/symbol substitutions -- see module docstring,
# "matching itself" paragraph. Only letters that actually appear in
# _CONDITION_KEYWORDS need entries.
_LEET_SUBS = {
    "a": "4@", "b": "8", "e": "3", "g": "9", "i": "1!", "l": "1",
    "o": "0", "s": "5$", "t": "7",
}


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _INVISIBLE_CHARS.sub("", text)
    text = text.translate(_LOOKALIKE_MAP)
    return text.lower()


def _fuzzy(keyword: str) -> str:
    """A keyword's characters, each expanded into a character class that
    also accepts its common leetspeak substitutes (e.g. "e" -> "[e3]")."""
    parts = []
    for ch in keyword:
        subs = _LEET_SUBS.get(ch)
        parts.append(f"[{re.escape(ch + subs)}]" if subs else re.escape(ch))
    return "".join(parts)


_PATTERN = re.compile(
    "|".join(_fuzzy(k) for k in _CONDITION_KEYWORDS)
    + "|"
    + "|".join(rf"\b{re.escape(k)}\b" for k in _CONDITION_WORD_KEYWORDS)
)


def is_conditional(details: str) -> bool:
    """True if this listing's free-text details suggest it only pays/applies
    to a special variant of the item, not a plain tradable copy."""
    if not details:
        return False
    return _PATTERN.search(_normalize(details)) is not None

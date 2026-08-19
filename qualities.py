"""TF2 item quality ID -> display-name prefix used when constructing a
backpack.tf classifieds sku, e.g. quality 11 ("Strange") + base item
"Team Captain" -> "Strange Team Captain".

IDs confirmed against Valve's own schema_overview (attribute
"qualities": {"Normal": 0, "rarity1": 1, "rarity2": 2, "vintage": 3,
"rarity3": 4, "rarity4": 5, "Unique": 6, "community": 7, "developer": 8,
"selfmade": 9, "customized": 10, "strange": 11, "completed": 12,
"haunted": 13, "collectors": 14, "paintkitweapon": 15} -- via
https://github.com/tsuza/tf2-item-schema, files/schema_overview_json.txt).
Those are Valve's internal codenames, not display strings, so the prefixes
below are the standard TF2 display names for each -- e.g. "rarity1" is
displayed and traded as "Genuine".

Quality 5 (Unusual) is deliberately absent: it's handled separately via the
particle effect name (see effects.py), not a quality-word prefix.
Quality 15 (paintkitweapon / Decorated War Paint) is also absent: those are
named by war paint pattern + wear tier, which this project has no data
source for, so they're skipped rather than mis-named.
Qualities 2, 4, 10, 12 are unused/reserved in TF2 and never appear in
priced data.
"""

QUALITY_ID_TO_PREFIX = {
    0: "",              # Normal -- no prefix
    1: "Genuine",
    3: "Vintage",
    6: "",              # Unique -- the default/base quality, no prefix
    7: "Community",
    8: "Valve",
    9: "Self-Made",
    11: "Strange",
    13: "Haunted",
    14: "Collector's",
}


# Full display names, including the ones that carry no sku prefix. The
# price-history API takes a quality by name rather than by id, and it needs
# "Unique" spelled out where a sku would use nothing at all.
QUALITY_ID_TO_NAME = {
    0: "Normal",
    1: "Genuine",
    3: "Vintage",
    5: "Unusual",
    6: "Unique",
    7: "Community",
    8: "Valve",
    9: "Self-Made",
    11: "Strange",
    13: "Haunted",
    14: "Collector's",
}

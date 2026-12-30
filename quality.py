"""Offline review flags for one Relay record.

``assess`` reports channels that are absent or unusable, and explicit digits that
disagree between text channels. It does not judge whether the content is complete
or correct: an empty report means "nothing flagged", not "good".
"""

import re
from decimal import Decimal
from itertools import combinations

CHANNELS = ("frames", "speech_en", "ocr", "public_transcript", "caption")
TEXT_CHANNELS = CHANNELS[1:]

# Only these names may appear as a unit in the output. Any other label is used
# for matching and then reported as "unlisted", so source words never leak.
_UNITS = {
    alias: unit
    for unit, aliases in {
        "percent": "percent",
        "dollars": "dollar dollars usd buck bucks",
        "euros": "euro euros eur",
        "pounds_sterling": "gbp quid",
        "seconds": "s sec secs second seconds",
        "minutes": "min mins minute minutes",
        "hours": "h hr hrs hour hours",
        "days": "day days",
        "weeks": "week weeks",
        "months": "month months",
        "years": "year years yr yrs",
        "grams": "g gram grams",
        "kilograms": "kg kgs kilogram kilograms",
        "ounces": "oz ounce ounces",
        "pounds": "lb lbs pound pounds",
        "milliliters": "ml milliliter milliliters",
        "liters": "l liter liters litre litres",
        "cups": "cup cups",
        "tablespoons": "tbsp tablespoon tablespoons",
        "teaspoons": "tsp teaspoon teaspoons",
        "steps": "step steps",
        "people": "person people",
        "followers": "follower followers",
        "views": "view views",
    }.items()
    for alias in aliases.split()
}
_CURRENCY = {"$": "dollars", "\u20ac": "euros", "\u00a3": "pounds_sterling"}
_SCALE = {
    "k": 1_000, "thousand": 1_000,
    "m": 1_000_000, "million": 1_000_000,
    "b": 1_000_000_000, "billion": 1_000_000_000,
}
# Words after a number that do not say what it counts.
_NOT_LABELS = frozenset(
    "a an and are as at but by for from if in is it of on or out per so than that "
    "the then this to was were with x st nd rd th am pm".split()
)
_MAX_DIGITS = 15  # Longer runs are identifiers, not quantities.

_FULLWIDTH = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_JOIN = r"\-\u2010-\u2015\u2212/\u2044:.,"
_NUMBER = re.compile(
    # Not inside a word, date, time, range, version or longer number.
    rf"(?<![0-9A-Za-z_])(?<![0-9][{_JOIN}])"
    r"(?P<sign>[-\u2212]?)(?:US)?(?P<currency>[$\u20ac\u00a3]?)"
    r"(?P<digits>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"
    rf"(?![{_JOIN}]?[0-9])(?![\u00bc-\u00be\u2150-\u215e])"
    # A bare m or b is ambiguous (minutes, metres), so it needs a currency sign.
    r"(?:[\s\-]*(?P<scale>k|thousand|million|billion|(?(currency)[mb]))(?![^\W\d_]))?"
    r"(?:\s*(?P<percent>%)|[\s\-]*(?P<label>[^\W\d_]+))?",
    re.IGNORECASE,
)


def _is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _read_channel(name, value):
    """Return (state, texts) where state is "ok", "missing" or "malformed"."""
    if _is_blank(value):
        return "missing", []
    if name in ("frames", "ocr"):
        if not isinstance(value, (list, tuple)):
            return "malformed", []
        if name == "frames":
            present = any(not _is_blank(item) for item in value)
            return ("ok" if present else "missing"), []
        texts = [
            item["text"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        if len(texts) != len(value):
            return "malformed", texts
        return ("ok" if any(map(str.strip, texts)) else "missing"), texts
    if not isinstance(value, str):
        return "malformed", []
    return "ok", [value]


def _label_key(match):
    """Return (reported unit, private matching key), or None if unlabelled."""
    if match["currency"]:
        unit = _CURRENCY[match["currency"]]
        return unit, unit
    if match["percent"]:
        return "percent", "percent"
    word = (match["label"] or "").casefold()
    if not word or word in _NOT_LABELS:
        return None
    if word in _UNITS:
        return _UNITS[word], _UNITS[word]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return "unlisted", word


def _numbers(texts):
    """Map each label key to the set of values explicitly given for it."""
    found = {}
    for text in texts:
        for match in _NUMBER.finditer(text.translate(_FULLWIDTH)):
            digits = match["digits"].replace(",", "")
            key = _label_key(match)
            if key is None or len(digits.replace(".", "")) > _MAX_DIGITS:
                continue
            value = Decimal(digits) * _SCALE.get((match["scale"] or "").lower(), 1)
            found.setdefault(key, set()).add(-value if match["sign"] else value)
    return found


def _display(values):
    return [format(value.normalize(), "f") for value in sorted(values)]


def assess(record):
    """Return review flags for ``record`` without any of its raw text.

    Two channels conflict on a label when each gives a value the other lacks. A
    number that merely appears in one channel is an omission and is not flagged.
    """
    if not isinstance(record, dict):
        raise TypeError("record must be a dict")

    states, numbers = {}, {}
    for name in CHANNELS:
        states[name], texts = _read_channel(name, record.get(name))
        numbers[name] = _numbers(texts)

    conflicts = []
    for left, right in combinations(TEXT_CHANNELS, 2):
        for key in sorted(numbers[left].keys() & numbers[right].keys()):
            only_left = numbers[left][key] - numbers[right][key]
            only_right = numbers[right][key] - numbers[left][key]
            if only_left and only_right:
                conflicts.append(
                    {
                        "unit": key[0],
                        "values": {
                            left: _display(only_left),
                            right: _display(only_right),
                        },
                    }
                )

    missing = [name for name in CHANNELS if states[name] == "missing"]
    malformed = [name for name in CHANNELS if states[name] == "malformed"]
    return {
        "needs_human_review": bool(missing or malformed or conflicts),
        "missing_channels": missing,
        "malformed_channels": malformed,
        "number_conflicts": conflicts,
        "semantic_completeness": "not_assessed",
    }

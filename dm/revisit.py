"""Suggest one older card worth revisiting in light of a fresh capture."""
from urllib.parse import urlsplit

# Curated specific tags only. Earlier entries supply the prompt when several are shared.
PROMPTS = {
    "false-consensus": "ask someone their view before guessing it.",
    "active-listening": "paraphrase someone's point before replying.",
    "negative-fill": "shoot one portrait with and without a black card.",
    "lighting": "move one light and compare the shadows.",
    "negotiation": "write your walk-away point before the next ask.",
    "benchmarking": "measure one baseline before changing anything.",
    "framing": "try two framings of one subject and compare.",
}


def _url_key(url):
    """Normalize a URL for duplicate checks; None if it is unusable."""
    try:
        parts = urlsplit(url.strip())
    except (AttributeError, ValueError):
        return None
    if not parts.netloc:
        return None
    return parts.netloc.lower(), parts.path.rstrip("/"), parts.query


def _eligible(item):
    return (type(item.get("id")) is int and item["id"] > 0
            and item.get("state") in ("prepared", "done")
            and not item.get("new_context")
            and _url_key(item.get("url")) is not None)


def suggest(items, fresh_ids, card_ids):
    """Return one fixed-template line, or "" when nothing meaningful matches.

    A card counts as older when its ID is in card_ids but not in fresh_ids.
    """
    fresh_ids = set(fresh_ids)
    old_ids = set(card_ids) - fresh_ids
    by_id, conflicting = {}, set()
    for item in items:
        if by_id.setdefault(item.get("id"), item) != item:
            conflicting.add(item.get("id"))
    usable = [i for key, i in by_id.items() if key not in conflicting and _eligible(i)]

    best = None
    for fresh in (i for i in usable if i["id"] in fresh_ids):
        for card in (i for i in usable if i["id"] in old_ids):
            if _url_key(fresh["url"]) == _url_key(card["url"]):
                continue
            fresh_tags, card_tags = ({t.strip().lower() for t in i.get("tags") or ()}
                                     for i in (fresh, card))
            shared = [t for t in PROMPTS if t in fresh_tags & card_tags]
            # Most shared tags wins; ties go to the newest IDs.
            rank = (len(shared), fresh["id"], card["id"])
            if shared and (best is None or rank > best[0]):
                best = rank, shared[0]
    if best is None:
        return ""
    (_, fresh_id, card_id), tag = best
    return (f"Worth revisiting: #{card_id} connects with fresh #{fresh_id} "
            f"on {tag.replace('-', ' ')}. Practice: {PROMPTS[tag]}")
"""Deterministic opportunity matching and a private weekly digest.

Item titles, outcomes, URLs and next steps are untrusted. They may influence
decisions but are never rendered: output is fixed wording, item numbers and
validated tag slugs only.
"""

import re
from itertools import combinations
from urllib.parse import parse_qsl, urlencode, urlsplit

DOMAINS = {
    "local-llm": "ai", "ai-dev": "ai", "career": "career", "portfolio": "career",
    "photography": "photo", "cinematography": "film",
}
# Tags too general to be evidence that two items belong together.
BROAD = set(DOMAINS) | {"ai", "llm", "tools", "learning", "video", "misc"}
VISUAL = {"photo", "film"}
SLUG = re.compile(r"[a-z0-9]{1,16}(?:-[a-z0-9]{1,16}){0,2}")
MAX_MATCHES = 2  # shown in the digest
MAX_IDS = 6  # shown per digest status line


def _tags(item):
    return {t for t in item.get("tags") or () if isinstance(t, str) and SLUG.fullmatch(t)}


def _domains(item):
    return {DOMAINS[t] for t in _tags(item) if t in DOMAINS}


def _url_key(item):
    """Normalize a URL so trivial variants compare equal; empty means unknown."""
    raw = str(item.get("url") or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if not k.lower().startswith("utm_"))
    host = parts.netloc.lower().removeprefix("www.")
    return host + parts.path.rstrip("/") + ("?" + urlencode(query) if query else "")


def _has_outcome(item):
    return item.get("state") == "done" and bool(str(item.get("outcome") or "").strip())


def _shared(a, b):
    """Concrete tags linking two items from different domains, else an empty list."""
    da, db = _domains(a), _domains(b)
    url = _url_key(a)
    if da == db or (url and url == _url_key(b)):
        return []
    shared = (_tags(a) & _tags(b)) - BROAD
    if "career" not in da | db:
        # Benchmarking is a method: it links work to a portfolio, not two crafts.
        shared.discard("benchmarking")
    return sorted(shared)


def _opportunity(a, b, shared):
    da, db = _domains(a), _domains(b)
    topic = " + ".join(shared[:2])
    career = "career" in da | db
    if career:
        # The more career-focused item is the destination; the other is the proof.
        target, source = sorted((a, b), key=lambda i: (
            "career" not in _domains(i), len(_domains(i)), i["id"]))
    else:
        source, target = sorted((a, b), key=lambda i: (not _has_outcome(i), i["id"]))
    src, dst = f"#{source['id']}", f"#{target['id']}"

    if _has_outcome(source):
        lead = f"Use the recorded outcome of {src} to"
    elif source["state"] == "done":
        lead = f"Record the outcome of {src}, then"
    else:
        lead = f"Finish {src} and record its outcome, then"

    if career:
        title = f"Portfolio evidence: {topic}"
        action = (f"draft one {topic} portfolio entry for {dst} covering problem, "
                  "method, result and limits.")
    elif da | db <= VISUAL:
        title = f"Shared practice: {topic}"
        action = f"shoot one short {topic} test for {dst}, changing a single variable."
    else:
        title = f"Shared project: {topic}"
        action = f"pick one {topic} decision to apply in {dst}, and note what changes."
    return {"title": title, "evidence": sorted((a["id"], b["id"])),
            "next_step": f"{lead} {action}"}


def match(items, fresh_ids):
    """Return the strongest non-overlapping pairs that include a fresh item."""
    usable = {i["id"]: i for i in items if i.get("state") in ("prepared", "done")}
    ranked = []
    for x, y in combinations(sorted(usable), 2):
        if x not in fresh_ids and y not in fresh_ids:
            continue
        a, b = usable[x], usable[y]
        if shared := _shared(a, b):
            ready = _has_outcome(a) + _has_outcome(b)
            both_fresh = x in fresh_ids and y in fresh_ids
            ranked.append(((-len(shared), -ready, not both_fresh, x, y), shared))

    found, used = [], set()
    for (*_, x, y), shared in sorted(ranked):
        if used.isdisjoint((x, y)):
            used.update((x, y))
            found.append(_opportunity(usable[x], usable[y], shared))
    return found


def digest(items, fresh_ids):
    """Return a plain-text summary of fresh items (<=160 words), or ''."""
    fresh = {i["id"]: i for i in items if i["id"] in fresh_ids}
    lines = []
    for state, label in (("done", "Marked done"), ("prepared", "Prepared")):
        ids = sorted(n for n, i in fresh.items() if i.get("state") == state)
        if ids:
            more = f" (+{len(ids) - MAX_IDS} more)" if len(ids) > MAX_IDS else ""
            def describe(n):
                tags = _tags(fresh[n])
                topic = next((t for t in ('false-consensus','active-listening','negative-fill','negotiation','framing','lighting','portfolio','local-llm','benchmarking','career','ai-dev','photography','cinematography') if t in tags), '')
                return f"#{n} {topic}".rstrip()
            lines.append(f"{label}: " + ", ".join(describe(n) for n in ids[:MAX_IDS]) + more)
    for found in match(items, fresh_ids)[:MAX_MATCHES]:
        evidence = ", ".join(f"#{n}" for n in found["evidence"])
        lines.append(f"{found['title']} [{evidence}]\nNext: {found['next_step']}")
    waiting = sorted(n for n, i in fresh.items() if i.get("state") == "waiting")
    if waiting:
        lines.append(f"Waiting: #{waiting[0]} needs your input.")
    return "\n".join(["Weekly digest", *lines]) if lines else ""

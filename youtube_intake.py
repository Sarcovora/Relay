"""Offline YouTube link parser. Never fetches; dm/youtube_intake.py is an identical copy."""
import re
from urllib.parse import parse_qs, urlsplit

SITES = ('youtube.com', 'www.youtube.com', 'm.youtube.com')
BRIEF = 'youtu.be'
ID = re.compile(r'[A-Za-z0-9_-]{11}')
CLOCK = re.compile(r'([0-9]{1,6})s?|(?=[0-9])(?:([0-9]{1,3})h)?(?:([0-9]{1,4})m)?(?:([0-9]{1,6})s)?')
# A timestamp is stored in front of the note it came with, so both keep one place in the order.
MARK = re.compile(r'\[t=([0-9]{1,8})s\](?: |$)')
# Reserved outside the 48-hour range. Decode just one prefix; backslashes are data.
LITERAL = '[t=172801s] literal:v1 '


def is_youtube(url):
    """Whether the host is exactly a supported YouTube host. The link may still be invalid."""
    try: return urlsplit(url).netloc.lower() in (*SITES, BRIEF)
    except (AttributeError, TypeError, ValueError): return False


def parse_url(url):
    """Describe one watch, Shorts or youtu.be link, or raise ValueError.

    Returns platform, id, kind ('watch', 'shorts' or 'youtu.be'), key (for deduplication),
    url (canonical, without a timestamp), timestamp (whole seconds or None) and timestamp_url
    (url plus the timestamp, if any). Other parameters are dropped. A timestamp that is
    malformed or contradictory is None; it does not invalidate the video.
    """
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 for c in url):
        raise ValueError('Expected a single YouTube link')
    parts = urlsplit(url); host = parts.netloc.lower(); query = parse_qs(parts.query, keep_blank_values=True)
    kind = video = None
    # Comparing the whole netloc also refuses user info, ports and lookalike hosts.
    if parts.scheme == 'https' and host == BRIEF:
        kind, video = BRIEF, parts.path.removeprefix('/').removesuffix('/')
    elif parts.scheme == 'https' and host in SITES:
        if parts.path in ('/watch', '/watch/') and len(query.get('v', ())) == 1:
            kind, video = 'watch', query['v'][0]
        elif parts.path.startswith('/shorts/'):
            kind, video = 'shorts', parts.path.removeprefix('/shorts/').removesuffix('/')
    if not video or not ID.fullmatch(video):
        raise ValueError('Use a direct HTTPS YouTube watch, Shorts or youtu.be link')
    canonical = 'https://www.youtube.com/watch?v=' + video
    fragment = parse_qs(parts.fragment, keep_blank_values=True)
    given = query.get('t', []) + query.get('start', []) + fragment.get('t', [])
    moments = {seconds(value) for value in given}
    timestamp = moments.pop() if len(moments) == 1 else None
    return {'platform': 'youtube', 'id': video, 'kind': kind, 'key': 'youtube:' + video, 'url': canonical,
            'timestamp': timestamp,
            'timestamp_url': canonical if timestamp is None else f'{canonical}&t={timestamp}s'}


def seconds(value):
    """Whole seconds from 90, 90s or 1h2m3s; None if it is anything else."""
    found = CLOCK.fullmatch(value)
    if not found: return None
    bare, hours, minutes, rest = (int(n or 0) for n in found.groups())
    total = bare + hours * 3600 + minutes * 60 + rest
    return total if total <= 48 * 3600 else None


def mark(note, timestamp):
    """The note as stored, with its timestamp if there is one."""
    if timestamp is not None:
        return f'[t={timestamp}s] {note}' if note else f'[t={timestamp}s]'
    return LITERAL + note if MARK.match(note) else note


def recall(bodies):
    """The latest note and the latest timestamp in stored notes, given oldest first."""
    note, timestamp = '', None
    for body in bodies:
        found = MARK.match(body)
        if found and int(found[1]) <= 48 * 3600:
            timestamp = int(found[1])
            body = body[found.end():]
        elif body.startswith(LITERAL) and MARK.match(body[len(LITERAL):]):
            body = body[len(LITERAL):]
        note = body or note
    return {'note': note, 'timestamp': timestamp}

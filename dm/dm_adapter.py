"""Offline Discord-DM intake: verify the sender, extract one link, enqueue it.

The caller must set channel_type from verified channel metadata, never from message text.
Nothing here fetches URLs, replies, logs or executes content.
"""
import re
import unicodedata
from urllib.parse import urlsplit

from inbox import FORBIDDEN, LINK, TRAIL, allowed, is_id, parse_dm
from youtube_intake import is_youtube

SHARE_PATH = re.compile(r'/share/([A-Za-z0-9_-]{1,80})/?')
# '/share/reel/' is a truncated link, not a share code.
RESERVED = ('reel', 'reels', 'p')
# Discord slash-command mentions and guild navigation, which inbox.py does not cover.
MENTION = re.compile(r'</|<id:', re.I)


def parse(event, owner_id):
    """Return (url, note), or raise ValueError. Share links stay unresolved."""
    content, code = event.get('content'), None
    if not isinstance(content, str) or len(content) > 2000:
        raise ValueError('Invalid or oversized content')
    link = LINK.search(content)
    if link:
        url = link[1].rstrip(TRAIL)
        share = SHARE_PATH.fullmatch(urlsplit(url).path)
        if share:
            code = share[1]
            if code in RESERVED: raise ValueError('Incomplete share link')
            # Borrow the reel form so parse_dm applies its host, note and extra-link checks.
            start = link.start(1)
            event = {**event, 'content': content[:start] + url.replace('/share/', '/reel/', 1)
                     + content[start + len(url):]}
    parsed = parse_dm(event, owner_id)
    if parsed is None: raise ValueError('Not an owner DM')
    url, note = parsed['url'], parsed['note']
    # Recheck the note as a reader would see it, so full-width characters cannot hide a link.
    plain = unicodedata.normalize('NFKC', note)
    if FORBIDDEN.search(plain) or MENTION.search(plain):
        raise ValueError('Only a plain note is allowed')
    if code: return f'https://www.instagram.com/share/{code}', note
    if not is_youtube(url) and '/reel/' not in url: raise ValueError('Expected a reel, share or YouTube link')
    return url, note


def receive(event, owner_id, channel_id, queue, now):
    """Return the job id once queued, or None if unauthorized or malformed. Queue errors propagate."""
    if not allowed(event, owner_id): return None
    # inbox.allowed also admits replies and a missing type; this contract does not.
    if event.get('type') != 0 or not is_id(channel_id) or event.get('channel_id') != channel_id:
        return None
    try: url, note = parse(event, owner_id)
    except ValueError: return None
    # Queue shortcodes are limited to 64 characters; reject invalid input before storage.
    if len(url.rstrip('/').rsplit('/', 1)[-1]) > 64: return None
    job = queue.enqueue(event['id'], url, note, now)  # Outside the try: never hide a storage failure.
    if type(job) is not int: raise RuntimeError('Queue did not return a job id')
    return job

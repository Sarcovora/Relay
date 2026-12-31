"""Offline Discord-DM parser. The adapter must set channel_type from verified channel metadata."""
import re
from relay import clean, with_timestamp

ID = re.compile(r'[0-9]{1,20}')
LINK = re.compile(r'<?(https://[^\s<>]+)>?', re.I)
TRAIL = '.,!?;:)]}\'"'
# Dotted names such as llama.cpp are fine; other links and mentions are not.
FORBIDDEN = re.compile(r'://|@|<#|\bwww\.|\.(?:com|net|org|io|gg|co|me|ai|dev|app)\b'
                       r'|\w\.(?!(?:cpp|js|py)\b)[a-z]{2,}/', re.I)


def is_id(value):
    return (isinstance(value, str) and ID.fullmatch(value) is not None
            and int(value) < 2**64)


def allowed(event, owner_id):
    if not isinstance(event, dict) or not is_id(owner_id): return False
    author, kind, channel = event.get('author'), event.get('type', 0), event.get('channel_type')
    return (isinstance(author, dict) and is_id(author.get('id')) and author['id'] == owner_id
            and author.get('bot', False) is False and author.get('system', False) is False
            and type(channel) is int and channel == 1
            and type(kind) is int and kind in (0, 19)  # default message or reply
            and event.get('guild_id') is None and event.get('webhook_id') is None)


def parse_dm(event, owner_id):
    """Return {url, note}, None if not an owner DM, or raise ValueError if malformed."""
    if not allowed(event, owner_id): return None
    content = event.get('content')
    if not is_id(event.get('id')) or not is_id(event.get('channel_id')):
        raise ValueError('Invalid message or channel ID')
    if not isinstance(content, str) or len(content) > 2000:
        raise ValueError('Invalid or oversized content')
    link = LINK.search(content)
    if not link: raise ValueError('Expected one Instagram permalink or YouTube link')
    url = link[1].rstrip(TRAIL)
    before, after = content[:link.start()].rstrip(' ([{"\''), content[link.end():].lstrip(TRAIL)
    note = clean(before + ' ' + after, 500)
    if '://' in url[8:] or FORBIDDEN.search(note):
        raise ValueError('Only one supported link and a plain note are allowed')
    return {'url': with_timestamp(url), 'note': note}

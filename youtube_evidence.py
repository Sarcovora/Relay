"""Bounded excerpts from public English YouTube captions. Untrusted evidence, never instructions.

``gather`` returns caption quotes under ``evidence`` and this module's own guesses
under ``inference``. It writes nothing, and never downloads media, translates, or
works around a refusal: a blocked video keeps the caller's context and stops there.
"""
from itertools import islice
import math
import re

SHORT_SECONDS = 180          # Up to this caption length, one chapter is enough.
CHAPTER_SECONDS = 300
MAX_CHAPTERS = 12
CHAPTER_CHARS = 400
SHORT_CHARS = 1200
MOMENT_BEFORE, MOMENT_AFTER, MOMENT_CHARS = 10, 50, 900
MAX_CUES = 20_000
MAX_SECONDS = 48 * 3600
MAX_TRACKS = 200             # Tracks listed, not fetched.
MAX_FETCHES = 3

# Matched by class name so the optional library is not needed to read its errors.
FAILURES = {
    'TranscriptsDisabled': ('disabled', 'captions_disabled'),
    'NoTranscriptFound': ('unavailable', 'no_captions'),
    'VideoUnavailable': ('unavailable', 'video_unavailable'),
    'VideoUnplayable': ('unavailable', 'video_unplayable'),
    'AgeRestricted': ('blocked', 'sign_in_required'),
    'RequestBlocked': ('blocked', 'request_blocked'),
    'IpBlocked': ('blocked', 'request_blocked'),
    'PoTokenRequired': ('blocked', 'token_required'),
    'FailedToCreateConsentCookie': ('blocked', 'consent_required'),
    'ImportError': ('unavailable', 'provider_not_installed'),
}


def public_captions(video_id):
    """List caption tracks with the optional youtube_transcript_api (1.x). Uses the network."""
    from youtube_transcript_api import YouTubeTranscriptApi
    from http.cookiejar import DefaultCookiePolicy
    import requests

    class Session(requests.Session):
        def request(self, method, url, **options):
            options.setdefault('timeout', (8, 20))
            return super().request(method, url, **options)

    session = Session()
    session.trust_env = False  # No .netrc credentials or ambient proxies.
    # The library may set a consent cookie itself; this policy keeps any from being sent.
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return YouTubeTranscriptApi(http_client=session).list(video_id)


def _failure(error):
    for kind in type(error).__mro__:
        if kind.__name__ in FAILURES:
            return FAILURES[kind.__name__]
    return 'unavailable', 'provider_error'


def _number(value, limit=MAX_SECONDS):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= limit


def _link(video_id, seconds=None):
    url = f'https://www.youtube.com/watch?v={video_id}'
    return url if seconds is None else f'{url}&t={int(seconds)}s'


def _rank(track):
    """Human before automatic, then plain English, US, GB, other variants."""
    code = track.language_code.lower()
    return bool(track.is_generated), {'en': 0, 'en-us': 1, 'en-gb': 2}.get(code, 3), code


def _read(cues):
    """Return ([(start, end, text)], warnings), in time order."""
    found, warnings, malformed = [], [], False
    for index, cue in enumerate(islice(cues, MAX_CUES + 1)):
        if index == MAX_CUES:
            warnings.append('caption_limit_reached')
            break
        start, length, text = (getattr(cue, name, None) for name in ('start', 'duration', 'text'))
        if not (_number(start) and _number(length) and isinstance(text, str)):
            malformed = True
            continue
        text = ' '.join(''.join(c if c.isprintable() else ' ' for c in text).split())
        if text:
            found.append((start, start + length, text))
    if malformed:
        warnings.append('malformed_captions_skipped')
    return sorted(found, key=lambda item: item[0]), warnings


def _excerpt(video_id, cues, limit):
    text = ' '.join(item[2] for item in cues)
    cut = len(text) > limit
    return dict(start=round(cues[0][0], 1), end=round(max(item[1] for item in cues), 1),
                url=_link(video_id, cues[0][0]),
                text=text[:limit].rsplit(' ', 1)[0] if cut else text, truncated=cut)


def _chapters(video_id, cues):
    """Quote the opening of each even time window. These are not the creator's chapters."""
    end = max(item[1] for item in cues)
    if end <= SHORT_SECONDS:
        return [_excerpt(video_id, cues, SHORT_CHARS)]
    count = min(MAX_CHAPTERS, math.ceil(end / CHAPTER_SECONDS))
    windows = [[] for _ in range(count)]
    for item in cues:
        windows[min(count - 1, int(item[0] * count / end))].append(item)
    return [_excerpt(video_id, window, CHAPTER_CHARS) for window in windows if window]


def gather(video_id, timestamp=None, *, context='', provider=public_captions):
    """Return bounded caption evidence for one validated video ID.

    ``timestamp`` is seconds. ``context`` is the owner's note, returned unchanged
    whatever happens. ``provider(video_id)`` returns tracks that have
    ``language_code``, ``is_generated`` and ``fetch()``; cues have ``start``,
    ``duration`` and ``text``. Invalid input raises ValueError before any call.
    """
    if not isinstance(video_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
        raise ValueError('Expected an 11-character YouTube video ID')
    if timestamp is not None and not _number(timestamp):
        raise ValueError('Expected a timestamp in seconds')

    result = dict(video_id=video_id, url=_link(video_id, timestamp), timestamp=timestamp, context=context,
                  status='unavailable', reason='no_captions', evidence=None, inference=None,
                  available_languages=[], not_assessed=['visuals', 'caption_accuracy', 'creator_chapters'],
                  warnings=[], next_step='Share a screenshot, a short quote or one sentence about the idea.')
    try:
        tracks = [t for t in islice(provider(video_id), MAX_TRACKS) if isinstance(t.language_code, str)]
        english = sorted((t for t in tracks if re.match(r'(?i)en(-|\Z)', t.language_code)), key=_rank)
    except Exception as error:  # Messages can hold URLs, so only a fixed reason is kept.
        result['status'], result['reason'] = _failure(error)
        return result
    if not english:
        if tracks:
            codes = {t.language_code for t in tracks if re.fullmatch(r'[A-Za-z0-9_-]{1,35}', t.language_code)}
            result.update(reason='no_english_captions', available_languages=sorted(codes)[:20])
        return result

    for track in english[:MAX_FETCHES]:
        try:
            cues, warnings = _read(track.fetch())
        except Exception as error:
            result['status'], result['reason'] = _failure(error)
            if result['status'] == 'blocked':
                return result
            continue
        if cues:
            break
        result.update(status='unavailable', reason='empty_captions')
    else:
        return result

    chapters, moment = _chapters(video_id, cues), None
    if timestamp is not None:
        near = [c for c in cues if c[0] < timestamp + MOMENT_AFTER and c[1] > timestamp - MOMENT_BEFORE]
        if near:
            moment = _excerpt(video_id, near, MOMENT_CHARS)
        else:
            warnings.append('no_captions_near_timestamp')
    complete = not any(c['truncated'] for c in chapters) and not {
        'caption_limit_reached', 'malformed_captions_skipped'} & set(warnings)
    if track.is_generated:
        warnings.append('automatic_captions_may_misquote')
    short = max(c[1] for c in cues) <= SHORT_SECONDS
    result.update(
        status='captions_available', reason=None, warnings=warnings, next_step='',
        evidence=dict(source='youtube_captions', language=track.language_code[:35],
                      kind='automatic' if track.is_generated else 'human',
                      moment=moment, chapters=chapters, full_text_included=complete),
        inference=dict(length='short' if short else 'long',
                       chapter_boundaries='whole_video' if short else 'even_time_windows'))
    return result

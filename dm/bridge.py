"""Move queued shares into Relay. Offline: only injected callables may reach outside.

Notes, links and analyzer output are data. Nothing here opens, fetches or executes them.
"""
import json
from pathlib import Path
import sys
import time

import relay
import pilot_store

PRODUCER = 'bridge'
DRAFT_FIELDS = {'title', 'tags', 'outcome', 'next_step'}


def caption_module():
    """Load the sibling evidence module without shadowing dm/relay.py."""
    parent = str(Path(__file__).resolve().parents[1])
    if parent not in sys.path:
        sys.path.append(parent)
    import youtube_evidence
    return youtube_evidence


def process_one(queue, db, *, resolver=None, analyzer=None, caption_provider=None, clock=time.time, lease=300):
    """Process the oldest available job; return None if there is none.

    resolver(share_url) returns an Instagram permalink. analyzer({'url', 'sources'}) returns
    a dict of DRAFT_FIELDS, or None to decline. Either may raise; the job is then retried.
    With a caption provider, YouTube requests include transient caption_evidence and
    allowed_topics. The analyzer returns one listed topic string or None, never a draft.
    Notes in sources are in the order their jobs were enqueued: the last one is current.
    A YouTube note starts with '[t=90s]' if its link had a timestamp; url never carries one.
    The lease must outlast both calls. clock must be the one used to enqueue.

    The result's status is what the queue stored: 'prepared' only when an authored draft
    covers every source in Relay, else 'retry' or 'waiting' (which the queue never reclaims
    unless it is explicitly requeued). The queue keeps the reason a job is waiting.
    'stale' means the lease ran out and nothing was acknowledged. Storage errors propagate,
    leaving the job leased until it expires.
    """
    pilot = pilot_store.worker_pair(queue, db)
    started = clock()
    job = queue.claim(started, lease)
    if job is None: return None
    key = None

    def finish(status, reason):
        acknowledged = queue.finish(job['id'], job['token'], status, clock(),
                                    None if status == 'prepared' else reason)
        # The queue turns the last permitted retry into 'waiting', so report what it stored.
        return {'job_id': job['id'], 'capture': key, 'reason': reason,
                'status': queue.get(job['id'])['status'] if acknowledged else 'stale'}

    url = permalink(job['url'], resolver)
    if url is None: return finish('retry', 'link-unavailable')
    # The resolver may have been slow, and another worker may own the job by now.
    if clock() >= started + lease: return finish('retry', 'lease-expired')
    if pilot_store.worker_pair(queue, db, job) != pilot:
        raise ValueError('pilot changed')
    try: key = relay.capture(db, url, note=job['note'], message_id=job['message_id'], arrival=job['id'],
                             queued=(pilot, job['url']) if pilot else None)['id']
    except ValueError: return finish('waiting', 'capture-rejected')

    # relay.analyze always appends, so a replay must notice a draft that was already recorded.
    sources = relay.ordered_sources(db, key)
    if covered(db, key, sources): return finish('prepared', 'analyzed')
    if analyzer is None: return finish('waiting', 'no-analysis')
    try:
        request = {'url': relay.canonical(url), 'sources': [
            {'kind': s['kind'], 'body': s['body']} for s in sources]}
        if caption_provider is not None and relay.youtube_intake.is_youtube(url):
            gather = caption_module().gather
            video = relay.youtube_intake.parse_url(url)
            context = relay.youtube_intake.recall([s['body'] for s in sources if s['kind']=='note'])
            result = gather(video['id'], context['timestamp'], context=context['note'],
                            provider=caption_provider)
            if not result['evidence']:
                return finish('waiting', 'missing-captions')
            request['caption_evidence'] = result
            plans = {topic: (title, outcome, step) for topic, title, outcome, step in relay.PLANS}
            request['allowed_topics'] = list(plans)
            choice = analyzer(request)
            if choice is None:
                return finish('waiting', 'no-analysis')
            if type(choice) is not str or choice not in plans:
                return finish('retry', 'analysis-failed')
            title, outcome, step = plans[choice]
            draft = dict(title=title, tags=[choice], outcome=outcome, next_step=step)
        else:
            draft = analyzer(request)
    except Exception: return finish('retry', 'analysis-failed')
    if draft is None: return finish('waiting', 'no-analysis')
    if not isinstance(draft, dict) or set(draft) != DRAFT_FIELDS: return finish('retry', 'analysis-failed')

    # The analyzer may have been slow. Relay credits a draft with every source present when it
    # is written, so a draft made from an older set must not be recorded.
    if clock() >= started + lease: return finish('retry', 'lease-expired')
    current = relay.ordered_sources(db, key)
    if covered(db, key, current): return finish('prepared', 'analyzed')
    if current != sources: return finish('retry', 'sources-changed')
    try: relay.analyze(db, key, producer=PRODUCER, expected_sources=[s['id'] for s in sources], **draft)
    except relay.SourcesChanged: return finish('retry', 'sources-changed')
    except ValueError: return finish('retry', 'analysis-failed')
    return finish('prepared', 'analyzed')


def permalink(url, resolver):
    """Return a verified permalink, with any YouTube timestamp, or None if there is not one yet."""
    try: return relay.with_timestamp(url)
    except ValueError: pass
    if resolver is None: return None
    # Only Instagram shares need resolving, so the answer must stay on Instagram.
    try: return relay.instagram(resolver(url))
    except Exception: return None


def covered(db, key, sources):
    """Whether one authored draft already accounts for all these sources."""
    wanted = {s['id'] for s in sources}
    return any(wanted <= set(json.loads(ids)) for (ids,) in db.execute(
        "SELECT sources FROM analyses WHERE capture=? AND state='prepared' AND producer!='template'", (key,)))

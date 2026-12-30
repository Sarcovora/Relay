"""Offline mock pilot: turn dm_adapter.receive results into bounded, structured receipts.

Nothing here sends anything. A receipt holds only a verified message id, a job id and constants,
never text from the message.
"""
import dm_adapter
from inbox import allowed, is_id

MAX_RECEIPT = 512  # Upper bound on json.dumps(receipt), checked by the tests.
MAX_JOB = 2**63 - 1  # Largest SQLite row id.
# inbox.py's 500 includes its joining space and the space beside the link, so 498 always fits.
HELP = ('Not queued. Send one Instagram reel or share link, or one YouTube video link, with an optional '
        'plain note of up to 498 characters, including spaces: no other links or mentions.')


def intake(event, owner_id, channel_id, queue, now):
    """Return a queued or rejected receipt, or None when the event must stay silent.

    queue.enqueue must return only after a durable commit. Its errors propagate, so a storage
    failure never yields a receipt. Do not forward exception text: it may contain input.
    """
    # receive() returns None for both unauthorized and malformed events, so repeat its gates here
    # to tell them apart. The message id is checked too: a receipt cannot be tied to a bad one.
    if (not allowed(event, owner_id) or event.get('type') != 0 or not is_id(event.get('id'))
            or not is_id(channel_id) or event.get('channel_id') != channel_id):
        return None
    message = event['id']
    job = dm_adapter.receive(event, owner_id, channel_id, queue, now)
    # Preserve the original receipt for all replays, even malformed edits.
    if job is None and hasattr(queue,'original_id'):
        job=queue.original_id(message)
    if job is None:
        return {'status': 'rejected', 'message_id': message, 'job_id': None,
                'code': 'invalid_input', 'help': HELP}
    if not 0 < job <= MAX_JOB: raise RuntimeError('Queue returned an invalid job id')
    return {'status': 'queued', 'message_id': message, 'job_id': job}


def send_receipt(receipt, send):
    """Only pass a trusted intake result, never a raw event."""
    from outbound import send_text
    if receipt is None:
        return 0
    message=receipt.get('message_id')
    if message is not None:
        if not is_id(message): raise ValueError('Invalid reference')
        transport=send
        def send(payload):
            transport({**payload,'message_reference':{'message_id':message}})
    if receipt['status'] == 'rejected':
        return send_text(receipt['help'], send)
    if receipt['status'] == 'queued' and type(receipt['job_id']) is int:
        suffix=' (original message only; send edits separately)' if message else ''
        return send_text(f"Queued #{receipt['job_id']}"+suffix, send)
    raise ValueError('Invalid receipt')

"""Relay Discord plain-text boundary. Inject a synchronous transport; no network defaults."""
LIMIT = 2000


def units(text):
    # Conservative for non-BMP characters; encoding also rejects lone surrogates.
    return len(text.encode('utf-16-le')) // 2


def _parts(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Empty or invalid message')
    if units(text) <= LIMIT:
        return [text]
    # The part count cannot exceed the number of characters.
    budget = LIMIT - len(f'[{len(text)}/{len(text)}]\n')
    chunks = []
    start = 0
    while start < len(text):
        end, size = start, 0
        while end < len(text):
            size += 2 if ord(text[end]) > 0xffff else 1
            if size > budget:
                break
            end += 1
        if end < len(text):
            for sep in ('\n\n', '\n', ' '):
                cut = text.rfind(sep, start + (end-start)//2, end)
                if cut >= 0:
                    end = cut + len(sep)
                    break
        chunks.append(text[start:end])
        start = end
    return [f'[{i}/{len(chunks)}]\n{chunk}' for i, chunk in enumerate(chunks, 1)]


def send_text(text, send):
    """Submit in order. The transport must raise on failure and never append text."""
    parts = _parts(text)
    if not parts or any(not part.strip() or units(part) > LIMIT for part in parts):
        raise ValueError('Unsafe outbound text')
    for part in parts:
        send({'content': part, 'allowed_mentions': {'parse': [], 'replied_user': False}})
    return len(parts)

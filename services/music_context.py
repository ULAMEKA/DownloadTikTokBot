import asyncio
from time import monotonic

MUSIC_CONTEXT_TTL = 60 * 60
_contexts = {}


def _expire(token, expiry):
    item = _contexts.get(token)
    if item is not None and item[0] == expiry:
        _contexts.pop(token, None)


def put(snapshot):
    prune()
    expiry = monotonic() + MUSIC_CONTEXT_TTL
    _contexts[snapshot.token] = (expiry, snapshot)
    try:
        asyncio.get_running_loop().call_later(MUSIC_CONTEXT_TTL, _expire, snapshot.token, expiry)
    except RuntimeError:
        pass


def get(token):
    item = _contexts.get(token)
    if item is None:
        return None
    if item[0] <= monotonic():
        _contexts.pop(token, None)
        return None
    return item[1]


def remove(token):
    _contexts.pop(token, None)


def prune():
    now = monotonic()
    for token, (expires, _) in list(_contexts.items()):
        if expires <= now:
            _contexts.pop(token, None)


def prepare_button(request):
    """Only the live button can claim this token. Store no routing data until queued."""
    from services.queue import _music_request_snapshot
    put(_music_request_snapshot(request))
    request.user_id = request.chat_id = ""
    request.status_message_id = request.inline_message_id = None
    request.format_id = "music-retry:" + (request.format_id or "")
    return request

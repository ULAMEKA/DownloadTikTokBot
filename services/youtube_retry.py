"""One YouTube operation at a time, including inline lookups."""
from threading import Lock
from time import sleep

from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import DownloadError

from services import telemetry

slot = Lock()
ATTEMPTS_PER_PHASE = 4
DELAYS = (1, 2, 4, 8, 1, 2, 4)


class Busy(Exception):
    pass


def reason(error):
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "network"
    message = str(error).lower()
    for code, markers in (
        ("unavailable", ("private video", "video is private", "age-restricted", "confirm your age",
                         "members-only", "has been removed", "not available in your country")),
        ("format", ("requested format",)),
        ("rate_limit", ("http error 429", "429 too many", "too many requests", "rate limit")),
        ("auth", ("sign in", "not a bot", "login required", "401 unauthorized")),
        ("forbidden", ("403 forbidden", "http error 403")),
        ("timeout", ("timed out", "timeout")),
        ("network", ("connection reset", "connection aborted", "temporary failure", "remote end closed",
                     "http error 500", "http error 502", "http error 503", "http error 504")),
        ("unavailable", ("video unavailable", "not available", "404 not found")),
    ):
        if any(marker in message for marker in markers):
            return code
    return "network" if isinstance(error, TransportError) else "download"


TRANSIENT = {"rate_limit", "auth", "forbidden", "timeout", "network"}


def run(operation, *, authenticated=None, preview=False):
    if not slot.acquire(blocking=not preview):
        raise Busy
    try:
        limit = ATTEMPTS_PER_PHASE * (2 if authenticated else 1)
        for attempt in range(limit):
            try:
                result = operation() if attempt < ATTEMPTS_PER_PHASE else authenticated()
            except (DownloadError, TransportError, TimeoutError, ConnectionError) as error:
                code = reason(error)
                if preview:
                    raise
                if code not in TRANSIENT or attempt + 1 == limit:
                    telemetry.fail(code)
                    raise
                telemetry.retry(code)
                sleep(DELAYS[attempt])
            else:
                if attempt and result:
                    telemetry.recovered()
                return result
    finally:
        slot.release()

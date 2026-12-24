"""Rate limits and temporary suspension for YouTube downloads."""
from threading import Lock
from time import monotonic, sleep

from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import DownloadError

from services import telemetry

slot = Lock()
ATTEMPTS_PER_PHASE = 4
MIN_INTERVAL = 5
REFUSAL_WINDOW = 300
PAUSE_SECONDS = 300


class Busy(Exception):
    pass


class Gate:
    def __init__(self):
        self.next_download = 0.0
        self.paused_until = 0.0
        self.refusals = []

    def refused(self):
        now = monotonic()
        self.refusals = [t for t in self.refusals if now - t < REFUSAL_WINDOW]
        self.refusals.append(now)
        if len(self.refusals) >= 3:
            self.paused_until = now + PAUSE_SECONDS
            self.refusals.clear()


gate = Gate()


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
        now = monotonic()
        if now < gate.paused_until:
            if not preview:
                telemetry.fail("rate_limit")
            raise Busy
        if not preview and now < gate.next_download:
            sleep(gate.next_download - now)
        limit = ATTEMPTS_PER_PHASE * (2 if authenticated else 1)
        for attempt in range(limit):
            try:
                result = operation() if attempt < ATTEMPTS_PER_PHASE else authenticated()
            except (DownloadError, TransportError, TimeoutError, ConnectionError) as error:
                code = reason(error)
                transient = code in TRANSIENT
                if preview or not transient or attempt + 1 == limit:
                    if code in {"auth", "forbidden", "rate_limit"}:
                        gate.refused()
                    if not preview:
                        telemetry.fail(code)
                    raise
                telemetry.retry(code)
                sleep(8 if attempt + 1 == ATTEMPTS_PER_PHASE else MIN_INTERVAL)
            else:
                if attempt and result:
                    telemetry.recovered()
                return result
            finally:
                if not preview:
                    gate.next_download = monotonic() + MIN_INTERVAL
    finally:
        slot.release()

"""Only closed dimensions and counts leave the request context."""
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

enabled = False


async def emit(event, **fields):
    if enabled:
        from services import analytics
        try:
            await analytics.record(event, **fields)
        except Exception:
            logging.warning("Не удалось обновить статистику")


@dataclass
class Delivery:
    reason: str = ""
    size: int = 0
    cached: bool = False
    counts: Counter = field(default_factory=Counter)
    retries: Counter = field(default_factory=Counter)
    music_errors: Counter = field(default_factory=Counter)
    recoveries: int = 0
    stages: Counter = field(default_factory=Counter)


_current = ContextVar("delivery", default=None)


def retry(reason):
    if current := _current.get():
        current.retries[reason] += 1


def music_error(reason, count=1):
    if current := _current.get():
        current.music_errors[reason] += count


def recovered():
    if current := _current.get():
        current.recoveries += 1


def fail(reason):
    if current := _current.get():
        current.reason = current.reason or reason


def stage(name, milliseconds):
    if (current := _current.get()) and name in {"download", "prepare", "delivery", "queue"}:
        current.stages[name] += milliseconds


def file_size(path):
    if not enabled:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def delivered(kind, size=0, *, cached=False, count=1):
    if current := _current.get():
        current.counts[kind] += count
        current.size += size
        current.cached |= cached


@asynccontextmanager
async def track(url, entry, mode, *, platform=None):
    if not enabled:
        yield
        return
    from services.analytics import platform_for
    platform = platform or (platform_for(url) if url else "telegram")
    fields = dict(platform=platform, entry=entry, mode=mode)
    started = time.monotonic()
    current = Delivery()
    token = _current.set(current)
    try:
        yield
    except Exception:
        fail("internal")
        raise
    finally:
        _current.reset(token)
        elapsed = round((time.monotonic() - started) * 1000)
        if current.counts or current.reason or current.music_errors:
            from services import analytics
            events = []
            if mode != "recognition":
                events.append(("request", fields))
                events.append(("failure" if current.reason else "success",
                               dict(fields, reason=current.reason, size=current.size, elapsed_ms=elapsed)))
            events.extend(("retry", dict(fields, reason=reason, value=n))
                          for reason, n in current.retries.items())
            events.extend(("music_error", dict(fields, reason=reason, value=n))
                          for reason, n in current.music_errors.items())
            if current.recoveries:
                events.append(("recovered", dict(fields, value=current.recoveries)))
            if current.cached:
                events.append(("cache", dict(fields, size=current.size)))
            events.extend((name, dict(fields, value=n)) for name, n in current.counts.items())
            events.extend((name + "_ms", dict(fields, elapsed_ms=ms)) for name, ms in current.stages.items())
            try:
                await analytics.record_batch(events)
            except Exception:
                logging.warning("Не удалось записать статистику обработки")


def job_tracking(job):
    raw = job.inline_message_id or ""
    entry = "group" if str(job.chat_id).startswith("-") else "private"
    if raw and not job.direct_mode and not job.is_music:
        entry = "inline"
    if job.is_music:
        mode = "recognition"
    elif job.inline_conversion:
        mode = job.inline_conversion[0]
    elif job.direct_mode:
        mode = job.direct_mode
    else:
        mode = "_".join(key for key in ("no_description", "spoiler") if key + ":" in raw) or "video"
    return track(job.tiktok_link, entry, mode)

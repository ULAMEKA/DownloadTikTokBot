"""Privacy-preserving, local aggregate analytics. All time buckets are UTC."""
import asyncio
from contextlib import contextmanager
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

DB_PATH = Path(os.getenv('ADMIN_DB_PATH', 'admin.db'))
PLATFORMS = {'tiktok', 'instagram', 'youtube', 'facebook', 'twitter', 'threads', 'pinterest', 'reddit', 'vk', 'vimeo', 'soundcloud', 'bluesky', 'telegram', 'other'}
ENTRIES = {'link', 'inline', 'attachment', 'command', 'private', 'group', 'other'}
MODES = {'voice', 'video', 'photo', 'audio', 'album', 'recognition', 'video_note', 'spoiler', 'no_description', 'no_description_spoiler', 'other'}
REASONS = {'auth', 'forbidden', 'network', 'format', 'download', 'unavailable', 'unsupported', 'size', 'timeout', 'delivery', 'recognition', 'internal', 'conversion', 'rate_limit', 'partial', 'other', ''}
_init_lock = threading.Lock()
_initialized = set()

EVENTS = {'retry', 'recovered', 'voice', 'request', 'success', 'failure', 'cache', 'photo', 'video', 'album', 'audio', 'inline_query', 'preview', 'unavailable', 'chosen', 'start', 'queue_ms', 'download_ms', 'prepare_ms', 'delivery_ms', 'recognition', 'match', 'document', 'animation', 'text'}


EVENTS.update({"music_error", "music_miss", "music_cache"})


@contextmanager
def _connect():
    con = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        con.execute('PRAGMA busy_timeout=30000')
        with con:
            yield con
    finally:
        con.close()


def _init():
    with _connect() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS audience (kind TEXT NOT NULL, identifier INTEGER NOT NULL, first_day TEXT NOT NULL, PRIMARY KEY(kind,identifier));
        CREATE TABLE IF NOT EXISTS active_days (kind TEXT NOT NULL, identifier INTEGER NOT NULL, day TEXT NOT NULL, PRIMARY KEY(kind,identifier,day));
        CREATE TABLE IF NOT EXISTS aggregates (hour TEXT NOT NULL, event TEXT NOT NULL, platform TEXT NOT NULL, entry TEXT NOT NULL, mode TEXT NOT NULL, reason TEXT NOT NULL, count INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL, size INTEGER NOT NULL, PRIMARY KEY(hour,event,platform,entry,mode,reason));
        ''')



def _ensure_init():
    path = str(Path(DB_PATH).resolve())
    with _init_lock:
        if path not in _initialized or not Path(DB_PATH).exists():
            _init()
            _initialized.add(path)


async def init():
    await asyncio.to_thread(_ensure_init)


def _touch(user_id, group_id):
    _ensure_init()
    day = datetime.now(timezone.utc).date().isoformat()
    with _connect() as con:
        for kind, identifier in (('user', user_id), ('group', group_id)):
            if identifier is None:
                continue
            con.execute('INSERT OR IGNORE INTO audience VALUES (?,?,?)', (kind, identifier, day))
            con.execute('INSERT OR IGNORE INTO active_days VALUES (?,?,?)', (kind, identifier, day))


async def touch(user_id: int, group_id: int | None = None):
    await asyncio.to_thread(_touch, user_id, group_id)


def _row(hour, event, *, platform="other", entry="other", mode="other", reason="", value=1, elapsed_ms=0, size=0):
    if event not in EVENTS:
        raise ValueError("Unknown analytics event")
    return (hour, event, platform if platform in PLATFORMS else "other",
            entry if entry in ENTRIES else "other", mode if mode in MODES else "other",
            reason if reason in REASONS else "other", max(0, int(value)),
            max(0, int(elapsed_ms)), max(0, int(size)))


def _record_batch(events):
    _ensure_init()
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
    rows = [_row(hour, event, **fields) for event, fields in events]
    with _connect() as con:
        con.executemany("""INSERT INTO aggregates VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(hour,event,platform,entry,mode,reason) DO UPDATE SET
            count=count+excluded.count, elapsed_ms=elapsed_ms+excluded.elapsed_ms, size=size+excluded.size""", rows)


async def record_batch(events):
    await asyncio.to_thread(_record_batch, events)


async def record(event: str, **fields):
    await record_batch([(event, fields)])


def platform_for(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or '').lower().rstrip('.')
    except (ValueError, TypeError):
        return 'other'
    domains = {'tiktok': ('tiktok.com',), 'instagram': ('instagram.com',), 'youtube': ('youtube.com', 'youtu.be'), 'facebook': ('facebook.com', 'fb.watch'), 'twitter': ('twitter.com', 'x.com'), 'threads': ('threads.net', 'threads.com'), 'pinterest': ('pinterest.com', 'pin.it'), 'reddit': ('reddit.com', 'redd.it'), 'vk': ('vk.com', 'vkvideo.ru'), 'vimeo': ('vimeo.com',), 'soundcloud': ('soundcloud.com',), 'bluesky': ('bsky.app',), 'telegram': ('t.me', 'telegram.me')}
    return next((name for name, hosts in domains.items() if any(host == d or host.endswith('.' + d) for d in hosts)), 'other')

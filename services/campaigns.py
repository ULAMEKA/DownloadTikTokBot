"""Local campaign storage. Counters contain no user or chat identifiers."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone

DB_PATH = Path(__file__).resolve().parent.parent / 'ads.db'


@contextmanager
def _connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS campaigns (
        id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, media_type TEXT, media_id TEXT,
        cta_text TEXT, cta_url TEXT, starts TEXT, ends TEXT, impression_limit INTEGER,
        enabled INTEGER NOT NULL DEFAULT 0, impressions INTEGER NOT NULL DEFAULT 0,
        clicks INTEGER NOT NULL DEFAULT 0, last_selected INTEGER NOT NULL DEFAULT 0)''')
    try:
        with db:
            yield db
    finally:
        db.close()


def create_campaign(text, *, media_type=None, media_id=None, cta_text=None, cta_url=None, starts=None, ends=None, limit=None):
    with _connect() as db:
        cur = db.execute('INSERT INTO campaigns (text,media_type,media_id,cta_text,cta_url,starts,ends,impression_limit) VALUES (?,?,?,?,?,?,?,?)', (text, media_type, media_id, cta_text, cta_url, starts, ends, limit))
        return cur.lastrowid


def list_campaigns():
    with _connect() as db:
        return [dict(row) for row in db.execute('SELECT * FROM campaigns ORDER BY id DESC')]


def get_campaign(campaign_id):
    with _connect() as db:
        row = db.execute('SELECT * FROM campaigns WHERE id=?', (campaign_id,)).fetchone()
        return dict(row) if row else None


def set_enabled(campaign_id, enabled):
    with _connect() as db:
        db.execute('UPDATE campaigns SET enabled=? WHERE id=?', (int(enabled), campaign_id))


def next_campaign(reservations=None):
    today = datetime.now(timezone.utc).date().isoformat()
    with _connect() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute('''SELECT * FROM campaigns WHERE enabled=1
          AND (starts IS NULL OR starts<=?) AND (ends IS NULL OR ends>=?)
          AND (impression_limit IS NULL OR impressions<impression_limit)
          ORDER BY last_selected,id''', (today, today)).fetchall()
        reservations = reservations or {}
        row = next ( (r for r in rows if r['impression_limit'] is None or r['impressions'] + reservations.get(r['id'], 0) < r['impression_limit']), None)
        if row:
            db.execute('UPDATE campaigns SET last_selected=(SELECT COALESCE(MAX(last_selected),0)+1 FROM campaigns) WHERE id=?', (row['id'],))
            return dict(row)
    return None


def record_impression(campaign_id):
    with _connect() as db:
        db.execute('UPDATE campaigns SET impressions=impressions+1 WHERE id=?', (campaign_id,))


def record_click(campaign_id):
    with _connect() as db:
        db.execute('UPDATE campaigns SET clicks=clicks+1 WHERE id=?', (campaign_id,))


def delete_campaign(campaign_id):
    with _connect() as db:
        db.execute('DELETE FROM campaigns WHERE id=?', (campaign_id,))


def update_campaign(campaign_id, text, *, media_type=None, media_id=None, cta_text=None, cta_url=None, starts=None, ends=None, limit=None):
    with _connect() as db:
        db.execute("""UPDATE campaigns SET text=?,media_type=?,media_id=?,cta_text=?,cta_url=?,starts=?,ends=?,impression_limit=? WHERE id=?""", (text, media_type, media_id, cta_text, cta_url, starts, ends, limit, campaign_id))


def ctr(campaign):
    """CTA button interactions per recorded impression, as a percentage."""
    return campaign['clicks'] * 100 / campaign['impressions'] if campaign['impressions'] else None

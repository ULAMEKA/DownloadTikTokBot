"""Private admin access and report subscriptions."""
from pathlib import Path
import aiosqlite

OWNER_ID = 8105928566
DB_PATH = Path('admin_access.db')
PERIODS = frozenset({'daily', 'weekly', 'alerts'})


async def _open():
    db = await aiosqlite.connect(DB_PATH, timeout=10)
    try:
        await db.execute('CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)')
        await db.execute('CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER NOT NULL, period TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY(user_id, period))')
        for period in PERIODS:
            await db.execute('INSERT OR IGNORE INTO subscriptions VALUES (?, ?, 1)', (OWNER_ID, period))
        await db.commit()
        return db
    except BaseException:
        await db.close()
        raise


async def is_admin(user_id: int) -> bool:
    if user_id == OWNER_ID:
        return True
    db = await _open()
    try:
        async with db.execute('SELECT 1 FROM admins WHERE user_id = ?', (user_id,)) as cursor:
            return await cursor.fetchone() is not None
    finally:
        await db.close()


async def grant(actor_id: int, user_id: int) -> bool:
    if actor_id != OWNER_ID or not isinstance(user_id, int) or not 0 < user_id < 2**63:
        return False
    db = await _open()
    try:
        await db.execute('INSERT OR IGNORE INTO admins VALUES (?)', (user_id,))
        await db.commit()
        return True
    finally:
        await db.close()


async def revoke(actor_id: int, user_id: int) -> bool:
    if actor_id != OWNER_ID or user_id == OWNER_ID:
        return False
    db = await _open()
    try:
        await db.execute('DELETE FROM admins WHERE user_id = ?', (user_id,))
        await db.execute('DELETE FROM subscriptions WHERE user_id = ?', (user_id,))
        await db.commit()
        return True
    finally:
        await db.close()


async def list_admins() -> list[int]:
    db = await _open()
    try:
        async with db.execute('SELECT user_id FROM admins') as cursor:
            return sorted({OWNER_ID, *(row[0] for row in await cursor.fetchall())})
    finally:
        await db.close()


async def set_subscription(user_id: int, period: str, enabled: bool) -> None:
    if period not in PERIODS:
        raise ValueError('Unknown subscription period')
    db = await _open()
    try:
        cursor = await db.execute('INSERT INTO subscriptions SELECT ?, ?, ? WHERE ? = ? OR EXISTS (SELECT 1 FROM admins WHERE user_id = ?) ON CONFLICT(user_id, period) DO UPDATE SET enabled=excluded.enabled', (user_id, period, int(enabled), user_id, OWNER_ID, user_id))
        if cursor.rowcount == 0:
            raise PermissionError('Not an administrator')
        await db.commit()
    finally:
        await db.close()


async def subscribers(period: str) -> list[int]:
    if period not in PERIODS:
        raise ValueError('Unknown subscription period')
    db = await _open()
    try:
        async with db.execute('SELECT s.user_id FROM subscriptions s WHERE s.period = ? AND s.enabled = 1 AND (s.user_id = ? OR EXISTS (SELECT 1 FROM admins a WHERE a.user_id = s.user_id)) ORDER BY s.user_id', (period, OWNER_ID)) as cursor:
            return [row[0] for row in await cursor.fetchall()]
    finally:
        await db.close()

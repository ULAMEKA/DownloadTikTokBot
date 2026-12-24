"""Local operational monitoring and opt-in administrator notifications."""
import asyncio
import logging
import html
import re
import subprocess
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import aiohttp
import psutil
from sqlalchemy import func, select

from services import admin_access, reports

log = logging.getLogger(__name__)
PROCESS_START = time.monotonic()
PLATFORM_HOSTS = {'tiktok': 'https://www.tiktok.com/', 'instagram': 'https://www.instagram.com/', 'youtube': 'https://www.youtube.com/', 'twitter': 'https://x.com/', 'threads': 'https://www.threads.net/',
                  'vk': 'https://vk.com/',
                  'pinterest': 'https://www.pinterest.com/', 'bluesky': 'https://bsky.app/',
                  'soundcloud': 'https://soundcloud.com/'}


class AlertState:
    """Require two consecutive bad observations; report recovery once."""
    def __init__(self):
        self.pending = set()
        self.active = {}

    def update(self, problems):
        changes = []
        for key in list(self.active):
            if key not in problems:
                changes.append(f'✅ Восстановлено: {self.active.pop(key)}')
        for key, message in problems.items():
            if key in self.pending and key not in self.active:
                self.active[key] = message
                changes.append(f'⚠️ Проблема: {message}')
        self.pending = set(problems)
        return changes


def _metrics():
    disk = psutil.disk_usage(str(Path.cwd()))
    memory = psutil.virtual_memory()
    swap = psutil.swap_memory()
    return {'cpu': psutil.cpu_percent(interval=None), 'ram': memory.percent, 'swap': swap.percent, 'disk': disk.percent, 'disk_free': disk.free, 'boot': psutil.boot_time()}


def _size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


async def _queue_count():
    from db.session import SessionLocal
    from db.models import DownloadQueue
    try:
        async with SessionLocal() as session:
            return await session.scalar(select(func.count()).select_from(DownloadQueue))
    except Exception:
        return None


def _version():
    try:
        return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True, timeout=3, check=True).stdout.strip() or 'неизвестна'
    except (OSError, subprocess.SubprocessError):
        return 'неизвестна'


async def _counts():
    from db.session import SessionLocal
    from db.models import DownloadQueue, VideoCache
    try:
        async with SessionLocal() as session:
            queue_count = await session.scalar(select(func.count()).select_from(DownloadQueue))
            cache_count = await session.scalar(select(func.count()).select_from(VideoCache))
            return f'Очередь: {queue_count}; кеш: {cache_count}'
    except Exception:
        log.warning('Не удалось получить счётчики очереди и кеша')
        return 'Очередь и кеш: нет данных'


def _human_size(value):
    return f'{value / (1024 * 1024):.1f} МиБ'


async def summary() -> str:
    m = await asyncio.to_thread(_metrics)
    return f'CPU {m["cpu"]:.0f}% · RAM {m["ram"]:.0f}% · диск {m["disk"]:.0f}% · {await _counts()}'


async def details() -> str:
    from services import queue
    m = await asyncio.to_thread(_metrics)
    uptime = max(0, int((time.time() - m['boot']) // 3600))
    try:
        ytdlp = version('yt-dlp')
    except PackageNotFoundError:
        ytdlp = 'не установлен'
    try:
        temp_size = sum(p.stat().st_size for p in Path(queue.VIDEO_DIR).iterdir() if p.is_file() and not p.is_symlink())
    except OSError:
        temp_size = 0
    logs = sum(_size(path) for path in ('bot.log', 'logs/bot.log'))
    db_size = sum(_size(path) for path in ('DownloadTT.db', 'admin.db', 'admin_access.db', 'ads.db'))
    bot_version = await asyncio.to_thread(_version)
    process_uptime = int((time.monotonic() - PROCESS_START) // 60)
    return (f'Сервер\nCPU: {m["cpu"]:.0f}%\nRAM: {m["ram"]:.0f}%\nSwap: {m["swap"]:.0f}%\n'
            f'Диск: {m["disk"]:.0f}%, свободно {_human_size(m["disk_free"])}\n'
            f'Логи: {_human_size(logs)}\nБазы: {_human_size(db_size)}\n'
            f'Временные файлы: {_human_size(temp_size)}\nВремя работы сервера: {uptime} ч\n'
            f'Время работы процесса: {process_uptime} мин\nВерсия бота: {bot_version}\nyt-dlp: {ytdlp}\n{await _counts()}')


def _clean_files(root):
    count = 0
    cutoff = time.time() - 86400
    try:
        paths = list(Path(root).iterdir())
    except OSError:
        return 0
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {'.part', '.tmp', '.ytdl'}:
                continue
            if path.stat().st_mtime < cutoff:
                path.unlink()
                count += 1
        except OSError:
            log.warning('Не удалось очистить временный файл')
    return count


async def cleanup() -> str:
    from services import queue
    if queue.media_work_lock.locked():
        return 'Очистка отложена: обработка медиа занята.'
    async with queue.media_work_lock:
        count = await asyncio.to_thread(_clean_files, queue.VIDEO_DIR)
    return f'Удалено устаревших временных файлов: {count}'


async def _head(session, platform, url):
    try:
        async with session.head(url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=5)) as response:
            return platform, response.status < 500
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return platform, False


async def availability() -> str:
    health = await reports.health()
    async with aiohttp.ClientSession() as session:
        probes = await asyncio.gather(*(_head(session, name, url) for name, url in PLATFORM_HOSTS.items()))
    lines = ['Доступность платформ', 'HTTP HEAD показывает доступность сайта, но не гарантирует скачивание.']
    for name, reachable in probes:
        ok, failed = health.get(name, (0, 0))
        lines.append(f'{name}: {"доступен" if reachable else "нет ответа"}; успех {ok}, ошибки {failed} за последние часовые интервалы')
    for name, (ok, failed) in sorted(health.items()):
        if name not in PLATFORM_HOSTS:
            lines.append(f'{name}: успех {ok}, ошибки {failed} за последние часовые интервалы')
    return '\n'.join(lines)


def _marker_exists(user_id, period, marker):
    db = sqlite3.connect(admin_access.DB_PATH, timeout=5)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS notification_markers (user_id INTEGER NOT NULL, period TEXT NOT NULL, marker TEXT NOT NULL, PRIMARY KEY(user_id,period,marker))')
        db.commit()
        return db.execute('SELECT 1 FROM notification_markers WHERE user_id=? AND period=? AND marker=?', (user_id, period, marker)).fetchone() is not None
    finally:
        db.close()


def _mark_sent(user_id, period, marker):
    db = sqlite3.connect(admin_access.DB_PATH, timeout=5)
    try:
        db.execute('INSERT OR IGNORE INTO notification_markers VALUES (?,?,?)', (user_id, period, marker))
        db.commit()
    finally:
        db.close()


async def _notify(bot, period, text, marker=None):
    for user_id in await admin_access.subscribers(period):
        try:
            if marker and await asyncio.to_thread(_marker_exists, user_id, period, marker):
                continue
            if user_id not in await admin_access.subscribers(period):
                continue
            await bot.send_message(user_id, text)
            if marker:
                await asyncio.to_thread(_mark_sent, user_id, period, marker)
        except Exception:
            log.exception('Не удалось отправить уведомление администратору')


async def _problems(bot=None):
    metrics = await asyncio.to_thread(_metrics)
    problems = {}
    for key, label in [('disk', 'диск заполнен'), ('ram', 'высокая загрузка памяти'), ('cpu', 'высокая загрузка CPU')]:
        if metrics[key] >= 90:
            problems[key] = f'{label}: {metrics[key]:.0f}%'
    for platform, (ok, failed) in (await reports.health()).items():
        if failed >= 5 and failed / (ok + failed) >= 0.8:
            problems['platform:' + platform] = f'{platform}: много ошибок ({failed} из {ok + failed})'
    queue_count = await _queue_count()
    if queue_count is None:
        problems['queue'] = 'очередь недоступна'
    elif queue_count >= 20:
        problems['queue'] = f'очередь: {queue_count} заданий'
    if bot is not None:
        try:
            await asyncio.wait_for(bot.get_me(), timeout=5)
        except Exception:
            problems['telegram'] = 'Telegram API недоступен'
    return problems


async def _tick(bot, state):
    for message in state.update(await _problems(bot)):
        await _notify(bot, 'alerts', message)
    now = datetime.now(timezone.utc)
    yesterday = now.date() - timedelta(days=1)
    await _send_report(bot, 'daily', yesterday.isoformat(), yesterday, yesterday)
    if now.weekday() == 0:
        start = now.date() - timedelta(days=7)
        await _send_report(bot, 'weekly', start.isoformat(), start, yesterday)


async def _send_report(bot, period, marker, start, end):
    subscribers = await admin_access.subscribers(period)
    pending = []
    for user_id in subscribers:
        if not await asyncio.to_thread(_marker_exists, user_id, period, marker):
            pending.append(user_id)
    if not pending:
        return
    report = await reports.render('home', start, end)
    report = html.unescape(re.sub(r'<[^>]+>', '', report))
    title = 'Ежедневная сводка UTC' if period == 'daily' else 'Еженедельная сводка UTC'
    for user_id in pending:
        try:
            if user_id not in await admin_access.subscribers(period):
                continue
            await bot.send_message(user_id, f'{title}\n{report}')
            await asyncio.to_thread(_mark_sent, user_id, period, marker)
        except Exception:
            log.exception('Не удалось отправить уведомление администратору')



async def run(bot):
    state = AlertState()
    while True:
        try:
            await _tick(bot, state)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Ошибка цикла мониторинга')
        await asyncio.sleep(60)

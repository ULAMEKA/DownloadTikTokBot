"""Owner-only inline handoff for voice messages and round-mask videos."""
import asyncio
import secrets
from dataclasses import dataclass

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultCachedVoice, InlineQueryResultCachedVideo

from services import settings

PREFIX = "voice_"
CIRCLE_PREFIX = "circle_"
PREFIXES = (PREFIX, CIRCLE_PREFIX)
TTL = 600
MAX_READY = 256


@dataclass(frozen=True)
class ReadyMedia:
    owner: str
    file_id: str
    platform: str
    size: int
    expires: float
    circle: bool
    caption: str | None


_ready: dict[str, ReadyMedia] = {}


def prepare(owner: str, file_id: str, platform: str, size: int, *,
            circle: bool = False, caption: str | None = None) -> str:
    loop = asyncio.get_running_loop()
    key = (CIRCLE_PREFIX if circle else PREFIX) + secrets.token_urlsafe(18)
    if len(_ready) >= MAX_READY:
        _ready.pop(next(iter(_ready)))
    _ready[key] = ReadyMedia(owner, file_id, platform, size, loop.time() + TTL, circle, caption)
    loop.call_later(TTL, _ready.pop, key, None)
    return key


def lookup(key: str, user_id: int) -> ReadyMedia | None:
    media = _ready.get(key)
    if not media or media.owner != str(user_id) or media.expires <= asyncio.get_running_loop().time():
        return None
    if settings.blocked(media.platform, inline=True):
        return None
    return media


def markup(key: str):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="⭕ Отправить кружок" if key.startswith(CIRCLE_PREFIX) else "🎙 Отправить голосовое",
        switch_inline_query_current_chat=key,
    )]])


async def answer(query, key: str):
    media = lookup(key, query.from_user.id)
    results = []
    if media and media.circle:
        results.append(InlineQueryResultCachedVideo(
            id=key, video_file_id=media.file_id, title="⭕ Отправить кружок в этот чат",
            caption=media.caption, parse_mode="HTML",
        ))
    elif media:
        results.append(InlineQueryResultCachedVoice(
            id=key, voice_file_id=media.file_id, title="🎙 Отправить голосовое в этот чат",
        ))
    await query.answer(results=results, is_personal=True, cache_time=0)

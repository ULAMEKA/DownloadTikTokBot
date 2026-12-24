"""Short-lived, owner-only inline handoff for a Telegram voice file_id."""
import asyncio
import secrets
from dataclasses import dataclass

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultCachedVoice

from services import settings

PREFIX = "voice_"
TTL = 600
MAX_READY = 256


@dataclass(frozen=True)
class ReadyVoice:
    owner: str
    file_id: str
    platform: str
    size: int
    expires: float


_ready: dict[str, ReadyVoice] = {}


def prepare(owner: str, file_id: str, platform: str, size: int) -> str:
    loop = asyncio.get_running_loop()
    key = PREFIX + secrets.token_urlsafe(18)
    if len(_ready) >= MAX_READY:
        _ready.pop(next(iter(_ready)))
    _ready[key] = ReadyVoice(owner, file_id, platform, size, loop.time() + TTL)
    loop.call_later(TTL, _ready.pop, key, None)
    return key


def lookup(key: str, user_id: int) -> ReadyVoice | None:
    voice = _ready.get(key)
    if not voice or voice.owner != str(user_id) or voice.expires <= asyncio.get_running_loop().time():
        return None
    if settings.blocked(voice.platform, inline=True):
        return None
    return voice


def markup(key: str):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🎙 Отправить голосовое", switch_inline_query_current_chat=key,
    )]])


async def answer(query, key: str):
    voice = lookup(key, query.from_user.id)
    results = []
    if voice:
        results.append(InlineQueryResultCachedVoice(
            id=key, voice_file_id=voice.file_id, title="🎙 Отправить голосовое в этот чат",
        ))
    await query.answer(results=results, is_personal=True, cache_time=0)

"""Time range validation and short-lived reply targets. No attachment data on disk."""

import asyncio
import re
from dataclasses import dataclass
from time import monotonic

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

MAX_SECONDS = 7 * 60
EXAMPLES = "Пример:\n<pre>12:30–18:45</pre>\n<pre>1:02:00–1:09:00</pre>"
RESULT_HINT = "Если нужная музыка не распозналась, попробуйте указать отрезок времени.\n\n" + EXAMPLES
PICK = "music_fragment"
PROMPT = (
    "Ответьте на это сообщение, указав начало и конец отрывка до 7 минут. "
    "Выбрать отрывок можно в течение 10 минут.\n\n" + EXAMPLES
)
TOO_LONG = "🎵 Запись длиннее 7 минут.\n" + PROMPT
OUTSIDE = "Отрывок выходит за пределы записи.\n" + PROMPT
NOTICES = (TOO_LONG, OUTSIDE)
_TTL = 600
_TIME = r"(?:[0-9]{1,4}:)?[0-9]{1,3}:[0-5][0-9]"
_RANGE = re.compile(rf"({_TIME})\s*[-–—]\s*({_TIME})")


@dataclass(frozen=True)
class Clip:
    start: int
    end: int

    def __post_init__(self):
        if self.start < 0 or self.end <= self.start:
            raise ValueError("Конец отрывка должен быть позже начала.")
        if self.end - self.start > MAX_SECONDS:
            raise ValueError("Отрывок должен быть не длиннее 7 минут.")


def _seconds(value: str) -> int:
    parts = list(map(int, value.split(":")))
    if len(parts) == 3 and parts[1] >= 60:
        raise ValueError("В формате с часами минуты должны быть от 00 до 59.")
    return parts[-1] + parts[-2] * 60 + (parts[0] * 3600 if len(parts) == 3 else 0)


def parse(text: str) -> Clip:
    match = _RANGE.fullmatch(text.strip())
    if not match:
        raise ValueError("Укажите начало и конец отрывка через дефис.")
    return Clip(_seconds(match[1]), _seconds(match[2]))


@dataclass(frozen=True)
class Source:
    file_id: str | None = None
    duration: float | None = None
    url: str | None = None
    format_id: str | None = None


pending: dict[tuple[int, int, int], tuple[float, Source]] = {}


def markup(*, url: str | None = None, navigation: InlineKeyboardMarkup | None = None):
    rows = list(navigation.inline_keyboard) if navigation else []
    rows.append([InlineKeyboardButton(
        text="🎵 Распознать по фрагменту", url=url, callback_data=None if url else PICK,
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _expire(key, deadline):
    if key in pending and pending[key][0] == deadline:
        pending.pop(key)


def register(user_id: int, chat_id: int, message_id: int, source: Source):
    key = user_id, chat_id, message_id
    if len(pending) >= 256:
        pending.pop(next(iter(pending)))
    deadline = monotonic() + _TTL
    pending[key] = deadline, source
    asyncio.get_running_loop().call_later(_TTL, _expire, key, deadline)


def bind(user_id, message, source):
    register(user_id, message.chat.id, message.message_id, source)


def resolve(user_id: int, chat_id: int, message_id: int) -> Source | None:
    key = user_id, chat_id, message_id
    item = pending.get(key)
    if item and item[0] > monotonic():
        return item[1]
    pending.pop(key, None)
    return None

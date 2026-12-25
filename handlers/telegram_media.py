"""Private attachments and explicit group requests for Telegram media."""

import asyncio
import secrets
from dataclasses import dataclass
from pathlib import Path

from utils.messages import DOWNLOAD_ERROR
from services import settings
from services import music_recognition as music
from aiogram import Bot, F, Router
from aiogram.enums import ChatType, MessageEntityType
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters

from services.post_media import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS
from services.telegram_media import process_media, too_large

router = Router(name="telegram_media")
MENU_TTL_SECONDS = 600
MAX_MENUS = 256
ACTIONS = {
    "note": ("⭕ Сделать кружок", "Готовлю кружок…"),
    "music": ("🎵 Распознать музыку", "Распознаю музыку…"),
    "audio": ("🎧 Извлечь MP3", "Извлекаю аудиодорожку…"),
    "voice": ("🎙 Отправить как голосовое", "Готовлю голосовое…"),
}


@dataclass(frozen=True)
class PendingMenu:
    user_id: int
    chat_id: int
    message_id: int
    file_id: str
    expiry: asyncio.TimerHandle
    actions: tuple[str, ...]


_menus: dict[str, PendingMenu] = {}


def _attachment(message: Message):
    if message.video:
        return message.video, True
    if message.audio:
        return message.audio, False
    document = message.document
    if document:
        mime = (document.mime_type or "").lower()
        suffix = Path(document.file_name or "").suffix.lower()
        if mime.startswith("video/") or suffix in VIDEO_EXTENSIONS:
            return document, True
        if mime.startswith("audio/") or suffix in AUDIO_EXTENSIONS:
            return document, False
    return None


async def _requested_media(message: Message, bot: Bot):
    if not message.from_user or message.from_user.is_bot:
        return False
    source = message
    attachment = _attachment(source)
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not attachment and message.reply_to_message:
            source = message.reply_to_message
            attachment = _attachment(source)
        if not attachment:
            return False
        text = message.text or message.caption or ""
        mentions = {
            entity.extract_from(text).casefold()
            for entity in message.entities or message.caption_entities or ()
            if entity.type == MessageEntityType.MENTION
        }
        if not mentions:
            return False
        username = (await bot.me()).username
        if not username or f"@{username.casefold()}" not in mentions:
            return False
    elif message.chat.type != ChatType.PRIVATE or not attachment:
        return False
    file, is_video = attachment
    return {"attachment": file, "is_video": is_video, "source_id": source.message_id}


@router.message(_requested_media)
async def handle_attachment(message: Message, bot: Bot, attachment, is_video: bool, source_id: int):
    reply = ReplyParameters(message_id=source_id, allow_sending_without_reply=True)
    if too_large(attachment.file_size):
        await message.answer(DOWNLOAD_ERROR, reply_parameters=reply)
        return
    private = message.chat.type == ChatType.PRIVATE
    too_long = (getattr(attachment, "duration", None) or 0) > music.MAX_SECONDS
    if not is_video and not private:
        if too_long:
            await message.answer(music.TOO_LONG, reply_parameters=reply)
            return
        status = await message.answer(ACTIONS["music"][1], reply_parameters=reply)
        await process_media(bot, status, attachment.file_id, "music", user_id=message.from_user.id)
        return

    token = secrets.token_hex(12)
    actions = tuple(action for action in ACTIONS
                    if (is_video or action in ("music", "voice"))
                    and (private or action != "voice")
                    and (action != "music" or (settings.get("music") and not too_long)))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=ACTIONS[action][0], callback_data=f"attachment:{action}:{token}")]
        for action in actions
    ])
    prompt = f"Что сделать с видео?\nКружок — первые {settings.get('note')} секунд." if is_video else "Что сделать с аудио?"
    if too_long and settings.get("music"):
        prompt += f"\n{music.TOO_LONG}"
    menu = await message.answer(
        prompt,
        reply_markup=keyboard, reply_parameters=reply,
    )
    if len(_menus) >= MAX_MENUS:
        _menus.pop(next(iter(_menus))).expiry.cancel()
    expiry = asyncio.get_running_loop().call_later(MENU_TTL_SECONDS, _menus.pop, token, None)
    _menus[token] = PendingMenu(
        message.from_user.id, message.chat.id, menu.message_id, attachment.file_id, expiry, actions,
    )


@router.callback_query(F.data.startswith("attachment:"))
async def handle_attachment_action(callback: CallbackQuery, bot: Bot):
    action, _, token = callback.data.removeprefix("attachment:").partition(":")
    menu = _menus.get(token)
    status = callback.message
    if (
        menu is None or action not in menu.actions or not isinstance(status, Message)
        or menu.chat_id != status.chat.id or menu.message_id != status.message_id
    ):
        await callback.answer("Меню устарело. Отправьте файл ещё раз.", show_alert=True)
        return
    if menu.user_id != callback.from_user.id:
        await callback.answer("Это меню другого пользователя.", show_alert=True)
        return

    # Consume before the first await so two simultaneous taps cannot start two jobs.
    _menus.pop(token).expiry.cancel()
    await callback.answer()
    await status.edit_text(ACTIONS[action][1])
    await process_media(bot, status, menu.file_id, action, user_id=menu.user_id)

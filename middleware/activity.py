"""Applied after routing so unrelated messages in groups do not count."""
import logging

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, ChosenInlineResult, InlineQuery, Message

from services import analytics, settings, telemetry
from services.queue import MUSIC_JOB_PREFIX, MUSIC_START_PREFIX
from utils.links import find_video_url


class ActivityMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        chat = getattr(message, "chat", None)
        inline = isinstance(event, (InlineQuery, ChosenInlineResult))
        text = event.query if inline else event.text if isinstance(event, Message) else ""
        group = chat and chat.type in ("group", "supergroup")
        url = find_video_url(text or "", allow_youtube=not group and not inline)
        if not url and (group or inline) and analytics.platform_for(find_video_url(text or "") or "") == "youtube":
            if isinstance(event, InlineQuery):
                from routers.inline_router import _answer_inline_hint
                await _answer_inline_hint(event, settings.blocked("youtube", inline=True))
            return
        if telemetry.enabled and user and not user.is_bot:
            try:
                await analytics.touch(user.id, chat.id if chat and chat.type in ("group", "supergroup") else None)
            except Exception:
                logging.warning("Не удалось обновить счётчик аудитории")

        platform = analytics.platform_for(url or "")
        music = ((data.get("is_video") is False and chat and chat.type != "private")
                 or isinstance(event, CallbackQuery) and (event.data or "").startswith((MUSIC_JOB_PREFIX, "attachment:music:"))
                 or isinstance(event, ChosenInlineResult) and event.result_id == "recognize_music"
                 or isinstance(event, Message) and (text or "").partition(" ")[2].strip().startswith(MUSIC_START_PREFIX))
        reason = settings.blocked(platform, inline=inline, music=music)
        if reason:
            if isinstance(event, CallbackQuery):
                await event.answer(reason, show_alert=True)
            elif isinstance(event, InlineQuery):
                from routers.inline_router import _answer_inline_hint
                await _answer_inline_hint(event, reason[:64])
            elif isinstance(event, ChosenInlineResult):
                if event.inline_message_id:
                    await data["bot"].edit_message_text(inline_message_id=event.inline_message_id, text=reason)
            else:
                await event.answer(reason, parse_mode=None)
            return
        if isinstance(event, Message) and (text or "").split("@")[0].split(" ")[0] == "/start":
            await telemetry.emit("start", entry="command")
        if isinstance(event, ChosenInlineResult):
            await telemetry.emit("chosen", entry="inline", platform=platform)
        return await handler(event, data)

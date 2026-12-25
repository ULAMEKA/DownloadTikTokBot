import asyncio
import logging
import uuid

import time
from utils.messages import DOWNLOAD_ERROR
from services import settings, telemetry, analytics, inline_voice
from aiogram import Bot, Router, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (
    CallbackQuery,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputMediaAnimation, InputMediaPhoto, InputMediaVideo,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ChosenInlineResult,
)
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import DownloadQueue, MusicRequest
from services import music_context
from caption import source_link
from promo import AD_PLACEHOLDER_ANIMATION_FILE_ID, loading_placeholder_caption, campaign_caption, campaign_markup, select_campaign, count_campaign_impression, release_campaign
from services.inline_preview import PreviewStatus, check_inline_preview, thumbnail_url
from services.media_cache import find_cached_video
from services.post_media import PostPreview
from services.queue import (
    AUDIO_ONLY_MODE,
    INLINE_CONVERSION_PREFIX,
    QUEUE_LIMIT_MESSAGE,
    STORAGE_CHAT_ID,
    VIDEO_NOTE_MODE,
    VOICE_MODE,
    enqueue_download,
    hold_inline_placeholder,
    music_button_markup,
    release_inline_placeholder,
    try_deliver_cached_video,
    video_queue_position,
)
from utils.links import (
    canonicalize_video_url,
    find_video_url, public_description,
    is_downloadable_video_url,
    is_partial_video_url,
    uses_post_downloader,
)

inline_router = Router()

INLINE_EMPTY_QUERY_HINT = "Вставьте ссылку на публикацию или ролик"
INLINE_UNSUPPORTED_HINT = DOWNLOAD_ERROR
INLINE_UNAVAILABLE_HINT = DOWNLOAD_ERROR
INLINE_RETRY_HINT = DOWNLOAD_ERROR
_CONVERSION_RESULTS = {"download_circle": VIDEO_NOTE_MODE, "download_audio": AUDIO_ONLY_MODE, "download_voice": VOICE_MODE}


async def _canonical_url(text: str) -> str | None:
    url = find_video_url(text, allow_youtube=False)
    if url is None:
        return None
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None,
            canonicalize_video_url,
            url,
        )
    except Exception:
        return url


def _inline_result(
    result_id: str,
    title: str,
    description: str,
    caption: str,
    markup: InlineKeyboardMarkup,
    *,
    thumbnail: str | None = None,
):
    return InlineQueryResultArticle(
        id=result_id,
        title=title,
        description=description,
        thumbnail_url=thumbnail,
        input_message_content=InputTextMessageContent(
            message_text=caption,
            parse_mode="HTML",
        ),
        reply_markup=markup,
    )


def _placeholder_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⏳ Загружается…", callback_data="inline_loading")
    ]])


async def _render_inline_download_error(
    bot: Bot,
    result: ChosenInlineResult,
    error_text: str = DOWNLOAD_ERROR,
) -> None:
    if not result.inline_message_id:
        return
    try:
        await bot.edit_message_caption(
            inline_message_id=result.inline_message_id,
            caption=error_text,
            parse_mode="HTML",
            reply_markup=None,
        )
        return
    except Exception:
        pass
    try:
        await bot.edit_message_text(
            inline_message_id=result.inline_message_id,
            text=error_text,
            parse_mode="HTML",
            reply_markup=None,
        )
        return
    except Exception:
        pass
    try:
        await bot.send_message(
            chat_id=result.from_user.id,
            text=error_text,
            parse_mode="HTML",
        )
    except Exception:
        pass


async def _answer_inline_hint(query: InlineQuery, hint: str, *, cache_time: int = 0) -> None:
    await query.answer(
        [],
        cache_time=cache_time,
        is_personal=True,
        button=InlineQueryResultsButton(text=hint, start_parameter="inline_help"),
    )


@inline_router.inline_query()
async def handle_inline_query(query: InlineQuery, session: AsyncSession):
    text = query.query.strip()
    if text.startswith(inline_voice.PREFIXES):
        await inline_voice.answer(query, text)
        return

    url = find_video_url(text, allow_youtube=False)
    if not url and analytics.platform_for(find_video_url(text) or "") == "youtube":
        await _answer_inline_hint(query, settings.blocked("youtube", inline=True))
        return
    if url is None or not is_downloadable_video_url(url):
        # Пустой запрос или ссылка ещё набирается — подсказываем, а не пугаем ошибкой.
        if url is None and (not text or is_partial_video_url(text)):
            hint = INLINE_EMPTY_QUERY_HINT
        else:
            hint = INLINE_UNSUPPORTED_HINT
        await _answer_inline_hint(query, hint, cache_time=5)
        return

    fields = dict(platform=analytics.platform_for(url), entry="inline")
    await telemetry.emit("inline_query", **fields)
    started = time.monotonic()
    preview = await check_inline_preview(url) if settings.get("preview") else PostPreview(has_video=True, has_audio=True)
    if isinstance(preview, PreviewStatus) and not uses_post_downloader(url):
        cached = await find_cached_video(session, url)
        if cached is not None:
            preview = PostPreview(description=cached.description)
    if isinstance(preview, PreviewStatus):
        await telemetry.emit("unavailable", **fields, elapsed_ms=round((time.monotonic() - started) * 1000))
        hint = INLINE_RETRY_HINT if preview is PreviewStatus.RETRY else INLINE_UNAVAILABLE_HINT
        await _answer_inline_hint(query, hint)
        return

    if settings.get("preview"):
        await telemetry.emit("preview", **fields, elapsed_ms=round((time.monotonic() - started) * 1000))
    description = " ".join(public_description(preview.description).split())
    if len(description) > 160:
        description = description[:159].rstrip() + "…"
    caption = loading_placeholder_caption()
    markup = _placeholder_markup()
    results = [
        _inline_result(
            "download", "📤 Отправить", description or "Отправить материал с описанием",
            caption, markup, thumbnail=thumbnail_url(preview.thumbnail_url),
        ),
        _inline_result("download_spoiler", "🙈 Отправить под спойлером", "Скрыть фото или видео до нажатия", caption, markup),
        _inline_result("download_no_description", "🧹 Без описания", "Отправить материал без описания", caption, markup),
        _inline_result("download_no_description_spoiler", "🙈 Без описания, под спойлером", "Скрыть фото или видео до нажатия", caption, markup),
        _inline_result("recognize_music", "🎵 Распознать музыку", "Показать список треков текстом", "🎵 Подготавливаю распознавание…", markup),
    ]
    if not settings.get("music"):
        results.pop()
    if STORAGE_CHAT_ID:
        if preview.has_video:
            results.append(_inline_result(
                "download_circle", "Отправить как кружок",
                f"Отдельным сообщением · до {settings.get('note')} с", "⏳ Готовлю кружок…", markup,
            ))
        if preview.has_audio:
            results.append(_inline_result(
                "download_audio", "Только звук · MP3",
                "Отправить аудиодорожку в этот чат", "⏳ Готовлю аудиодорожку…", markup,
            ))
            results.append(_inline_result(
                "download_voice", "🎙 Отправить как голосовое",
                "Подготовить запись и выбрать её в этом чате", "🎙 Готовлю голосовое…", markup,
            ))
    await query.answer(results=results, cache_time=10, is_personal=True)


@inline_router.chosen_inline_result(F.result_id.startswith(inline_voice.PREFIXES))
async def chosen_ready_media(result: ChosenInlineResult):
    media = inline_voice.lookup(result.result_id, result.from_user.id)
    if media and result.query.strip() == result.result_id:
        mode = VIDEO_NOTE_MODE if media.circle else VOICE_MODE
        async with telemetry.track("", "inline", mode, platform=media.platform):
            telemetry.delivered("video" if media.circle else "voice", media.size)


@inline_router.chosen_inline_result(
    (F.result_id == "download")
    | (F.result_id == "download_spoiler")
    | (F.result_id == "download_no_description")
    | (F.result_id == "download_no_description_spoiler")
)
async def chosen_download(result: ChosenInlineResult, session: AsyncSession, bot: Bot):
    """
    Срабатывает, когда пользователь выбрал «Загрузить».
    Сохраняем inline_message_id — очередь отредактирует это сообщение
    и вставит видео прямо в чат.
    chat_id = user_id нужен как fallback (например, для получения file_id
    без Storage-канала).
    """
    url = await _canonical_url(result.query)
    if url is None:
        return
    raw_inline_message_id = result.inline_message_id
    without_description = result.result_id in (
        "download_no_description",
        "download_no_description_spoiler",
    )
    has_spoiler = result.result_id in (
        "download_spoiler",
        "download_no_description_spoiler",
    )
    if not uses_post_downloader(url) and await try_deliver_cached_video(
        bot,
        session,
        url,
        chat_id=str(result.from_user.id),
        inline_message_id=raw_inline_message_id,
        has_spoiler=has_spoiler,
        without_description=without_description,
    ):
        return

    inline_message_id = raw_inline_message_id
    if inline_message_id:
        prefix = {
            "download_spoiler": "spoiler:",
            "download_no_description": "no_description:",
            "download_no_description_spoiler": "spoiler:no_description:",
        }.get(result.result_id, "")
        inline_message_id = f"{prefix}{inline_message_id}"

    queue_item = DownloadQueue(
        chat_id=str(result.from_user.id),      # PM пользователя (fallback)
        filename=str(uuid.uuid4()),
        tiktok_link=url,
        inline_message_id=inline_message_id,
    )

    # X posts may contain only text. A media placeholder cannot reliably be
    # turned back into a plain inline message when the download finishes.
    keep_text = analytics.platform_for(url) == "twitter"
    campaign = select_campaign()
    if keep_text and campaign and campaign.get("media_id"):
        release_campaign(campaign)
        campaign = None
    try:
        media_id = (campaign or {}).get("media_id") or AD_PLACEHOLDER_ANIMATION_FILE_ID
        media_type = (campaign or {}).get("media_type") or "animation"
        if raw_inline_message_id and media_id and not keep_text:
            media_class = {"animation": InputMediaAnimation, "photo": InputMediaPhoto, "video": InputMediaVideo}[media_type]
            try:
                await bot.edit_message_media(
                    inline_message_id=raw_inline_message_id,
                    media=media_class(
                        media=media_id,
                        caption=campaign_caption(campaign),
                        parse_mode="HTML",
                        show_caption_above_media=True,
                    ),
                    reply_markup=campaign_markup(campaign, inline=True),
                )
            except (TelegramBadRequest, TelegramForbiddenError):
                if not campaign:
                    raise
                logging.exception("Рекламный файл недоступен, использую стандартную заглушку")
                release_campaign(campaign)
                campaign = None
                if AD_PLACEHOLDER_ANIMATION_FILE_ID:
                    await bot.edit_message_media(
                        inline_message_id=raw_inline_message_id,
                        media=InputMediaAnimation(media=AD_PLACEHOLDER_ANIMATION_FILE_ID,
                            caption=loading_placeholder_caption(), parse_mode="HTML",
                            show_caption_above_media=True),
                        reply_markup=_placeholder_markup(),
                    )
            count_campaign_impression(campaign)
        elif raw_inline_message_id and campaign:
            try:
                await bot.edit_message_text(inline_message_id=raw_inline_message_id,
                    text=campaign_caption(campaign), parse_mode="HTML",
                    reply_markup=campaign_markup(campaign, inline=True))
                count_campaign_impression(campaign)
            except (TelegramBadRequest, TelegramForbiddenError):
                release_campaign(campaign)
                campaign = None
        else:
            release_campaign(campaign)
        if raw_inline_message_id:
            hold_inline_placeholder(raw_inline_message_id)
        enqueued = await enqueue_download(session, queue_item, str(result.from_user.id))
    except Exception as error:
        release_campaign(campaign)
        logging.exception("Не удалось поставить inline-загрузку в очередь: %s", error)
        if raw_inline_message_id:
            release_inline_placeholder(raw_inline_message_id)
        await _render_inline_download_error(bot, result)
        return
    if not enqueued:
        if raw_inline_message_id:
            release_inline_placeholder(raw_inline_message_id)
        await _render_inline_download_error(bot, result, QUEUE_LIMIT_MESSAGE)
        return
    position = await video_queue_position(session, queue_item.id)
    if raw_inline_message_id:
        caption = campaign_caption(campaign, position)
        if keep_text:
            try:
                await bot.edit_message_text(
                    inline_message_id=raw_inline_message_id, text=caption,
                    parse_mode="HTML", reply_markup=campaign_markup(campaign, inline=True),
                )
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
            return
        try:
            await bot.edit_message_caption(
                inline_message_id=raw_inline_message_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=campaign_markup(campaign, inline=True),
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            try:
                await bot.edit_message_text(
                    inline_message_id=raw_inline_message_id,
                    text=caption,
                    parse_mode="HTML",
                    reply_markup=campaign_markup(campaign, inline=True),
                )
            except (TelegramBadRequest, TelegramForbiddenError):
                pass


@inline_router.chosen_inline_result(F.result_id.in_(_CONVERSION_RESULTS))
async def chosen_conversion(result: ChosenInlineResult, session: AsyncSession, bot: Bot):
    if not result.inline_message_id:
        return
    url = await _canonical_url(result.query)
    if url is None:
        return
    if not STORAGE_CHAT_ID:
        await _render_inline_download_error(bot, result)
        return

    mode = _CONVERSION_RESULTS[result.result_id]
    user_id = str(result.from_user.id)
    item = DownloadQueue(
        chat_id=user_id,
        filename=str(uuid.uuid4()),
        tiktok_link=url,
        inline_message_id=f"{INLINE_CONVERSION_PREFIX}{mode}:{result.inline_message_id}",
    )
    try:
        queued = await enqueue_download(session, item, user_id)
    except Exception:
        logging.exception("Не удалось поставить inline-конвертацию в очередь")
        await _render_inline_download_error(bot, result)
        return
    if not queued:
        await _render_inline_download_error(bot, result, QUEUE_LIMIT_MESSAGE)


@inline_router.chosen_inline_result(F.result_id == "recognize_music")
async def chosen_music(result: ChosenInlineResult, session: AsyncSession, bot: Bot):
    """Create a text-only inline card that the user explicitly starts with a button."""
    url = await _canonical_url(result.query)
    if url is None or not result.inline_message_id:
        return

    token = uuid.uuid4().hex
    source = source_link(url)
    try:
        session.add(music_context.prepare_button(MusicRequest(
            token=token,
            user_id=str(result.from_user.id),
            chat_id=str(result.from_user.id),
            inline_message_id=result.inline_message_id,
            tiktok_link=url,
            state="ready",
        )))
        await session.commit()
        await bot.edit_message_text(
            inline_message_id=result.inline_message_id,
            text=f"🎵 Нажмите кнопку ниже, чтобы распознать музыку.\n\n{source}",
            parse_mode="HTML",
            reply_markup=music_button_markup(token),
        )
    except Exception:
        music_context.remove(token)
        await session.rollback()
        try:
            await bot.edit_message_text(
                inline_message_id=result.inline_message_id,
                text=f"❌ Не удалось подготовить распознавание. Попробуйте ещё раз.\n\n{source}",
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception:
            pass
        try:
            request = await session.get(MusicRequest, token)
            if request is not None:
                await session.delete(request)
                await session.commit()
        except Exception:
            await session.rollback()


@inline_router.callback_query(F.data == "inline_loading")
async def _ack_inline_loading(callback: CallbackQuery):
    """
    Кнопка «⏳ Загружается…» в inline-плейсхолдере — фиктивная,
    просто чтобы Telegram вернул inline_message_id в ChosenInlineResult.
    Если пользователь нажмёт — погасим спиннер сразу, иначе он крутится 15с.
    """
    await callback.answer("Подожди немного")

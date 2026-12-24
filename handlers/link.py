import asyncio
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path

from utils.messages import DOWNLOAD_ERROR
from services import settings, analytics
from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from caption import source_link
from db.models import DownloadQueue, MusicRequest
from services import music_context
from promo import AD_PLACEHOLDER_ANIMATION, AD_PLACEHOLDER_ANIMATION_FILE_ID, loading_placeholder_caption, campaign_caption, campaign_markup, select_campaign, count_campaign_impression, release_campaign
from services.queue import (
    AUDIO_ONLY_MODE,
    CONVERTED_DOWNLOAD_MODES,
    QUEUE_LIMIT_MESSAGE,
    MUSIC_JOB_PREFIX,
    MUSIC_PAGE_PREFIX,
    VIDEO_NOTE_MODE,
    VOICE_MODE,
    enqueue_download,
    hold_placeholder,
    inspect_media,
    youtube_qualities,
    move_info_snapshot,
    release_placeholder,
    show_music_request_page,
    show_music_request_result,
    try_deliver_cached_video,
    update_music_request_message,
    video_queue_position,
    write_info_snapshot,
)
from utils.links import (
    SUPPORTED_URL_RE,
    canonicalize_video_url,
    find_video_url,
    is_downloadable_video_url,
    uses_post_downloader,
)

link = Router()


@dataclass
class PendingDownload:
    user_id: int
    url: str
    mode: str | None = None
    snapshot_path: Path | None = None
    qualities: tuple[int, ...] = ()
    quality: int | None = None


_pending: dict[str, PendingDownload] = {}
_pending_expiry_tasks: dict[str, asyncio.Task[None]] = {}
PENDING_TTL_SECONDS = 600
MAX_PENDING_PER_USER = 2
MAX_PENDING_GLOBAL = 256


async def _video_url_from_text(text: str) -> str | None:
    url = find_video_url(text)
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


def _cleanup_pending_snapshot(pending: PendingDownload) -> None:
    snapshot_path = pending.snapshot_path
    pending.snapshot_path = None
    if snapshot_path is None:
        return
    try:
        snapshot_path.unlink(missing_ok=True)
    except OSError as error:
        logging.warning("Не удалось удалить pending info snapshot %s: %s", snapshot_path, error)


def _cancel_pending_expiry(token: str) -> None:
    task = _pending_expiry_tasks.pop(token, None)
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()


def _drop_pending(token: str, *, cleanup_snapshot: bool) -> PendingDownload | None:
    pending = _pending.pop(token, None)
    _cancel_pending_expiry(token)
    if pending is not None and cleanup_snapshot:
        _cleanup_pending_snapshot(pending)
    return pending


def _take_pending(token: str) -> PendingDownload | None:
    return _drop_pending(token, cleanup_snapshot=False)


async def _expire_pending(
    token: str,
    expected: PendingDownload | None = None,
) -> None:
    if expected is None:
        expected = _pending.get(token)
    await asyncio.sleep(PENDING_TTL_SECONDS)
    if expected is not None and _pending.get(token) is expected:
        _drop_pending(token, cleanup_snapshot=True)


def _store_pending(token: str, pending: PendingDownload) -> None:
    previous = _pending.get(token)
    if previous is not None:
        _drop_pending(token, cleanup_snapshot=previous is not pending)

    same_user_tokens = [
        current_token
        for current_token, current in _pending.items()
        if current.user_id == pending.user_id
    ]
    while len(same_user_tokens) >= MAX_PENDING_PER_USER:
        _drop_pending(same_user_tokens.pop(0), cleanup_snapshot=True)

    while len(_pending) >= MAX_PENDING_GLOBAL:
        oldest_token = next(iter(_pending))
        _drop_pending(oldest_token, cleanup_snapshot=True)

    _pending[token] = pending
    _pending_expiry_tasks[token] = asyncio.create_task(_expire_pending(token, pending))


async def _render_private_enqueue_error(
    callback: CallbackQuery,
    text: str,
    *,
    callback_answered: bool,
) -> None:
    if callback_answered and callback.message:
        await callback.message.answer(text)
    else:
        await callback.answer(text, show_alert=True)


async def _start_pending_download(
    callback: CallbackQuery,
    session: AsyncSession,
    token: str,
    pending: PendingDownload,
    *,
    callback_answered: bool,
) -> None:
    placeholder = None
    campaign = select_campaign()
    queue_item = DownloadQueue(
        chat_id=str(callback.from_user.id),
        filename=str(uuid.uuid4()),
        tiktok_link=pending.url,
        format_id=f"yt:{pending.quality}" if pending.quality else None,
        inline_message_id=f"direct:{pending.mode}" if pending.mode != "normal" else None,
    )
    try:
        if pending.snapshot_path is not None:
            pending.snapshot_path = move_info_snapshot(
                pending.snapshot_path,
                queue_item.filename,
            )
        if callback.message:
            media_type = (campaign or {}).get("media_type") or "animation"
            media = (campaign or {}).get("media_id") or AD_PLACEHOLDER_ANIMATION_FILE_ID or FSInputFile(AD_PLACEHOLDER_ANIMATION)
            try:
                placeholder = await getattr(callback.message, "answer_" + media_type)(
                    **{media_type: media}, caption=campaign_caption(campaign), parse_mode=ParseMode.HTML,
                    reply_markup=campaign_markup(campaign),
                )
            except Exception:
                if not campaign:
                    raise
                logging.exception("Рекламный файл недоступен, использую стандартную заглушку")
                release_campaign(campaign)
                campaign = None
                placeholder = await callback.message.answer_animation(
                    animation=AD_PLACEHOLDER_ANIMATION_FILE_ID or FSInputFile(AD_PLACEHOLDER_ANIMATION),
                    caption=loading_placeholder_caption(), parse_mode=ParseMode.HTML,
                )
            count_campaign_impression(campaign)
            queue_item.reply_to_message_id = -placeholder.message_id
            hold_placeholder(str(callback.from_user.id), placeholder.message_id)
        if not callback.message:
            release_campaign(campaign)
        enqueued = await enqueue_download(session, queue_item, str(callback.from_user.id))
    except Exception as error:
        release_campaign(campaign)
        logging.exception("Не удалось поставить private-загрузку в очередь: %s", error)
        if placeholder:
            release_placeholder(str(callback.from_user.id), placeholder.message_id)
            try:
                await placeholder.delete()
            except Exception:
                logging.exception("Не удалось удалить private placeholder после ошибки enqueue")
        _store_pending(token, pending)
        await _render_private_enqueue_error(
            callback,
            DOWNLOAD_ERROR,
            callback_answered=callback_answered,
        )
        return
    if not enqueued:
        if placeholder:
            release_placeholder(str(callback.from_user.id), placeholder.message_id)
            try:
                await placeholder.delete()
            except Exception:
                logging.exception("Не удалось удалить private placeholder после отказа enqueue")
        _store_pending(token, pending)
        await _render_private_enqueue_error(
            callback,
            QUEUE_LIMIT_MESSAGE,
            callback_answered=callback_answered,
        )
        return

    pending.snapshot_path = None
    if callback.message:
        await callback.message.delete()

    position = await video_queue_position(session, queue_item.id)
    if placeholder:
        await placeholder.edit_caption(
            caption=campaign_caption(campaign, position),
            parse_mode=ParseMode.HTML,
            reply_markup=campaign_markup(campaign),
        )
    if not callback_answered:
        await callback.answer()


@link.message(F.text.regexp(SUPPORTED_URL_RE, mode="search"), F.chat.type == ChatType.PRIVATE)
async def handle_video_link_private(message: Message):
    url = await _video_url_from_text(message.text or "")
    if url is None or not is_downloadable_video_url(url):
        await message.answer(DOWNLOAD_ERROR)
        return

    token = uuid.uuid4().hex
    _store_pending(token, PendingDownload(message.chat.id, url))
    await message.answer(
        f"Как загрузить {'публикацию' if uses_post_downloader(url) else 'видео'}?\n\n{source_link(url)}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="⬇️ Загрузить",
                callback_data=f"download:normal:{token}",
            )],
            [
                InlineKeyboardButton(
                    text="📝 Без описания",
                    callback_data=f"download:no_description:{token}",
                ),
                InlineKeyboardButton(
                    text="🙈 Под спойлером",
                    callback_data=f"download:spoiler:{token}",
                ),
            ],
            [InlineKeyboardButton(
                text="🙈 Без описания, под спойлером",
                callback_data=f"download:no_description_spoiler:{token}",
            )],
            [
                InlineKeyboardButton(
                    text=f"🔘 Кружок (до {settings.get('note')} с)",
                    callback_data=f"download:{VIDEO_NOTE_MODE}:{token}",
                ),
                InlineKeyboardButton(
                    text="🎧 Только звук",
                    callback_data=f"download:{AUDIO_ONLY_MODE}:{token}",
                ),
            ],
            [InlineKeyboardButton(
                text="🎙 Отправить как голосовое",
                callback_data=f"download:{VOICE_MODE}:{token}",
            )],
            *([[InlineKeyboardButton(
                text="🎵 Распознать музыку",
                callback_data=f"{MUSIC_JOB_PREFIX}{token}",
            )]] if settings.get("music") else []),
        ]),
    )


async def _show_youtube_qualities(message, pending):
    await message.edit_text("Проверяю доступное качество…")
    try:
        inspection = await asyncio.to_thread(inspect_media, pending.url)
        pending.qualities = tuple(youtube_qualities(inspection.info.get("formats") or []))
    except Exception:
        logging.warning("Не удалось получить качество YouTube")
        await message.edit_text(DOWNLOAD_ERROR)
        return
    if not pending.qualities or inspection.info.get("is_live"):
        await message.edit_text(DOWNLOAD_ERROR)
        return
    token = uuid.uuid4().hex
    buttons = [InlineKeyboardButton(text=f"{size}p", callback_data=f"ytq:{size}:{token}")
               for size in pending.qualities]
    _store_pending(token, pending)
    try:
        await message.edit_text("Выбери качество видео", reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[buttons[i:i + 3] for i in range(0, len(buttons), 3)],
        ))
    except Exception:
        _drop_pending(token, cleanup_snapshot=True)
        raise


@link.callback_query(F.data.startswith("ytq:"))
async def handle_youtube_quality(callback: CallbackQuery, session: AsyncSession):
    _, _, choice = (callback.data or "").partition(":")
    size, _, token = choice.partition(":")
    pending = _pending.get(token)
    if not pending or pending.user_id != callback.from_user.id or size not in map(str, pending.qualities):
        await callback.answer(DOWNLOAD_ERROR, show_alert=True)
        return
    if reason := settings.blocked("youtube"):
        await callback.answer(reason, show_alert=True)
        return
    _take_pending(token)
    pending.quality = int(size)
    await callback.answer()
    await _start_pending_download(callback, session, token, pending, callback_answered=True)


@link.callback_query(F.data.startswith("download:"))
async def handle_download_option(callback: CallbackQuery, session: AsyncSession, bot: Bot):
    if callback.data is None:
        await callback.answer()
        return

    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    _, mode, token = parts
    pending = _pending.get(token)
    if pending is None or mode not in (
        "normal", "no_description", "spoiler", "no_description_spoiler",
        *CONVERTED_DOWNLOAD_MODES,
    ):
        await callback.answer("Ссылка устарела. Отправьте её ещё раз.", show_alert=True)
        return
    if callback.from_user.id != pending.user_id:
        await callback.answer("Эта кнопка предназначена другому пользователю.", show_alert=True)
        return
    if reason := settings.blocked(analytics.platform_for(pending.url)):
        await callback.answer(reason, show_alert=True)
        return
    pending = _take_pending(token)
    if pending is None:
        await callback.answer("Ссылка уже обрабатывается.")
        return

    await callback.answer()
    pending.mode = mode
    if mode not in CONVERTED_DOWNLOAD_MODES and analytics.platform_for(pending.url) == "youtube":
        await _show_youtube_qualities(callback.message, pending)
        return
    if mode in CONVERTED_DOWNLOAD_MODES or uses_post_downloader(pending.url):
        await _start_pending_download(
            callback, session, token, pending, callback_answered=True,
        )
        return

    without_description = mode in ("no_description", "no_description_spoiler")
    has_spoiler = mode in ("spoiler", "no_description_spoiler")
    if await try_deliver_cached_video(
        bot,
        session,
        pending.url,
        chat_id=str(callback.from_user.id),
        has_spoiler=has_spoiler,
        without_description=without_description,
    ):
        _cleanup_pending_snapshot(pending)
        if callback.message:
            await callback.message.delete()
        return
    try:
        loop = asyncio.get_running_loop()
        inspection = await loop.run_in_executor(None, inspect_media, pending.url)
    except Exception:
        inspection = None
    else:
        try:
            pending.snapshot_path = write_info_snapshot(
                f"pending_{token}",
                inspection.info,
            )
        except Exception as error:
            logging.warning("Не удалось сохранить pending info snapshot: %s", error)
            _store_pending(token, pending)
            await _render_private_enqueue_error(
                callback,
                DOWNLOAD_ERROR,
                callback_answered=True,
            )
            return
    await _start_pending_download(
        callback,
        session,
        token,
        pending,
        callback_answered=True,
    )


@link.callback_query(F.data.startswith(MUSIC_JOB_PREFIX))
async def handle_music_recognition(
    callback: CallbackQuery,
    session: AsyncSession,
    bot: Bot,
):
    token = (callback.data or "").removeprefix(MUSIC_JOB_PREFIX)
    if len(token) != 32:
        await callback.answer("Кнопка устарела.", show_alert=True)
        return

    request = await session.get(MusicRequest, token)
    if request is None:
        pending = _pending.get(token)
        if (
            pending is None
            or pending.user_id != callback.from_user.id
            or callback.message is None
        ):
            await callback.answer("Кнопка устарела.", show_alert=True)
            return
        if reason := settings.blocked(analytics.platform_for(pending.url), inline=bool(callback.inline_message_id), music=True):
            await callback.answer(reason, show_alert=True)
            return
        pending = _take_pending(token)
        if pending is None:
            await callback.answer("Ссылка уже обрабатывается.")
            return
        request = MusicRequest(
            token=token,
            user_id=str(callback.from_user.id),
            chat_id=str(callback.message.chat.id),
            status_message_id=callback.message.message_id,
            tiktok_link=pending.url,
            state="ready",
        )
        session.add(music_context.prepare_button(request))
        try:
            await session.commit()
        except Exception:
            music_context.remove(token)
            await session.rollback()
            _store_pending(token, pending)
            await callback.answer("Не удалось запустить распознавание.", show_alert=True)
            return
    cached_context = None
    if not request.user_id and request.state in ("done", "ready"):
        cached_context = music_context.get(token)
        if cached_context is None:
            await callback.answer("Кнопка устарела.", show_alert=True)
            return
        request = cached_context

    if str(callback.from_user.id) != request.user_id:
        await callback.answer("Эта кнопка предназначена другому пользователю.", show_alert=True)
        return
    if request.inline_message_id:
        if callback.inline_message_id != request.inline_message_id:
            await callback.answer("Кнопка устарела.", show_alert=True)
            return
    elif (
        callback.message is None
        or request.status_message_id != callback.message.message_id
        or str(callback.message.chat.id) != request.chat_id
    ):
        await callback.answer("Кнопка устарела.", show_alert=True)
        return

    if request.state == "done":
        await callback.answer("Результат уже готов.")
        await show_music_request_result(bot, request, request.music_tracks)
        return
    if request.state == "queued":
        await callback.answer("🎵 Распознавание уже в очереди.")
        return

    if reason := settings.blocked(analytics.platform_for(request.tiktok_link), inline=bool(callback.inline_message_id), music=True):
        await callback.answer(reason, show_alert=True)
        return

    updated = await session.execute(
        update(MusicRequest)
        .where(MusicRequest.token == token, MusicRequest.state == "ready")
        .values(state="queued", user_id=request.user_id, chat_id=request.chat_id,
                format_id=request.format_id, status_message_id=request.status_message_id,
                inline_message_id=request.inline_message_id)
    )
    if updated.rowcount != 1:
        await callback.answer("Распознавание уже запускается.")
        return

    queue_item = DownloadQueue(
        chat_id=request.chat_id,
        filename=f"music_{uuid.uuid4().hex}",
        tiktok_link=request.tiktok_link,
        format_id=request.format_id,
        inline_message_id=f"{MUSIC_JOB_PREFIX}{token}",
    )
    if not await enqueue_download(session, queue_item, request.user_id):
        await session.rollback()
        await callback.answer(QUEUE_LIMIT_MESSAGE, show_alert=True)
        return

    await update_music_request_message(bot, request, "🎵 Идёт распознавание…")
    await callback.answer("🎵 Распознавание добавлено в очередь.")


@link.callback_query(F.data.startswith(MUSIC_PAGE_PREFIX))
async def handle_music_page(
    callback: CallbackQuery,
    session: AsyncSession,
    bot: Bot,
):
    payload = (callback.data or "").removeprefix(MUSIC_PAGE_PREFIX)
    token, separator, page_text = payload.rpartition(":")
    if not separator or len(token) != 32:
        await callback.answer("Кнопка устарела.", show_alert=True)
        return
    try:
        page = int(page_text)
    except ValueError:
        await callback.answer("Кнопка устарела.", show_alert=True)
        return
    if page < 0:
        await callback.answer("Кнопка устарела.", show_alert=True)
        return

    request = await session.get(MusicRequest, token)
    if request is not None and not request.user_id:
        request = music_context.get(token)
    if (
        request is None
        or request.state != "done"
        or not request.music_tracks
        or request.inline_message_id != callback.inline_message_id
        or request.user_id != str(callback.from_user.id)
    ):
        await callback.answer("Кнопка устарела.", show_alert=True)
        return

    await show_music_request_page(bot, request, page)
    await callback.answer()


@link.callback_query(F.data == "video_stats")
async def handle_video_stats(callback: CallbackQuery):
    await callback.answer("Статистика показана на момент загрузки")


@link.message(F.text.regexp(SUPPORTED_URL_RE, mode="search"))
async def handle_video_link_group(message: Message, session: AsyncSession, bot: Bot):
    url = await _video_url_from_text(message.text or "")
    # В группе молча пропускаем профили и прочие ссылки не на конкретное видео.
    if url is None or not is_downloadable_video_url(url):
        return

    if not uses_post_downloader(url) and await try_deliver_cached_video(
        bot,
        session,
        url,
        chat_id=str(message.chat.id),
        reply_to_message_id=message.message_id,
    ):
        return

    placeholder = None
    campaign = select_campaign()
    user_id = str(message.from_user.id if message.from_user else message.chat.id)
    try:
        media_type = (campaign or {}).get("media_type") or "animation"
        media = (campaign or {}).get("media_id") or AD_PLACEHOLDER_ANIMATION_FILE_ID or FSInputFile(AD_PLACEHOLDER_ANIMATION)
        try:
            placeholder = await getattr(message, "reply_" + media_type)(
                **{media_type: media}, caption=campaign_caption(campaign), parse_mode=ParseMode.HTML,
                reply_markup=campaign_markup(campaign),
            )
        except Exception:
            if not campaign:
                raise
            logging.exception("Рекламный файл недоступен, использую стандартную заглушку")
            release_campaign(campaign)
            campaign = None
            placeholder = await message.reply_animation(
                animation=AD_PLACEHOLDER_ANIMATION_FILE_ID or FSInputFile(AD_PLACEHOLDER_ANIMATION),
                caption=loading_placeholder_caption(), parse_mode=ParseMode.HTML,
            )
        count_campaign_impression(campaign)
        queue_item = DownloadQueue(
            chat_id=str(message.chat.id),
            filename=str(uuid.uuid4()),
            tiktok_link=url,
            reply_to_message_id=-placeholder.message_id,
        )
        hold_placeholder(str(message.chat.id), placeholder.message_id)
        enqueued = await enqueue_download(session, queue_item, user_id)
    except Exception as error:
        release_campaign(campaign)
        logging.exception("Не удалось поставить group-загрузку в очередь: %s", error)
        if placeholder is not None:
            release_placeholder(str(message.chat.id), placeholder.message_id)
            try:
                await placeholder.delete()
            except Exception:
                logging.exception("Не удалось удалить group placeholder после ошибки enqueue")
        await message.reply(DOWNLOAD_ERROR)
        return
    if not enqueued:
        release_placeholder(str(message.chat.id), placeholder.message_id)
        try:
            await placeholder.delete()
        except Exception:
            logging.exception("Не удалось удалить group placeholder после отказа enqueue")
        await message.reply(QUEUE_LIMIT_MESSAGE)
        return
    position = await video_queue_position(session, queue_item.id)
    await placeholder.edit_caption(
        caption=campaign_caption(campaign, position),
        parse_mode=ParseMode.HTML,
        reply_markup=campaign_markup(campaign),
    )


@link.message(F.chat.type == ChatType.PRIVATE)
async def handle_unsupported_link(message: Message, state: FSMContext):
    await message.answer(
        "Пришли видео, аудиофайл или ссылку на публикацию, например из TikTok, Instagram, X, Threads или YouTube."
    )

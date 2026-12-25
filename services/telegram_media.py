"""One-off Telegram attachments. No URL lookup, media cache or storage chat."""

import asyncio
import logging
import math
import tempfile
from collections import Counter
from html import unescape
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile, Message, ReplyParameters

from utils.messages import DOWNLOAD_ERROR
from services import queue, settings, telemetry
from services import music_recognition as music, music_clips as clips

# Only self-contained media containers. In particular, never open playlists.
INPUT_OPTIONS = (
    "-protocol_whitelist", "file",
    "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf,mp3,aac,ogg,wav,flac,amr",
)
MAX_PENDING_JOBS = 32
_pending_jobs: Counter[int] = Counter()


def too_large(size: int | None) -> bool:
    limit = settings.source_limit() if queue.LOCAL_BOT_API_URL else 20 * 1024 * 1024
    return size is not None and size > limit


async def _recognize(status: Message, source: Path, duration: float | None, *,
                     user_id: int, file_id: str, clip: clips.Clip | None) -> None:
    if not duration or not math.isfinite(duration) or duration <= 0:
        await status.edit_text(DOWNLOAD_ERROR)
        return
    tracks = await queue._recognize_music_tracks(source, duration, input_options=INPUT_OPTIONS, clip=clip)
    if tracks in clips.NOTICES:
        clips.bind(user_id, status, clips.Source(file_id=file_id, duration=duration))
        await status.edit_text(tracks, parse_mode=ParseMode.HTML)
        return
    telemetry.delivered("recognition")
    if tracks:
        telemetry.delivered("match")
    if tracks is None:
        await status.edit_text(music.FAILED)
    else:
        first, *rest = queue._music_result_parts(tracks)
        target = clips.Source(file_id=file_id, duration=duration)
        clips.bind(user_id, status, target)
        markup = clips.markup()
        await status.edit_text(first, parse_mode=ParseMode.HTML, reply_markup=markup)
        try:
            for part in rest:
                try:
                    sent = await status.answer(part, parse_mode=ParseMode.HTML, reply_markup=markup)
                except TelegramRetryAfter as error:
                    await asyncio.sleep(error.retry_after)
                    sent = await status.answer(part, parse_mode=ParseMode.HTML, reply_markup=markup)
                clips.bind(user_id, sent, target)
        except Exception:
            # A failed continuation must never erase the already published result.
            try:
                await status.answer_document(
                    document=BufferedInputFile(unescape(tracks).encode(), filename="tracks.txt"),
                    caption="Полный список треков",
                )
            except Exception:
                logging.warning("Не удалось отправить полный список треков")


async def _process_file(bot: Bot, status: Message, source: Path, action: str, *,
                        user_id: int, file_id: str, clip: clips.Clip | None) -> None:
    probe = await queue.run_media_work(queue._probe_media, source, INPUT_OPTIONS)
    if not (probe.has_video or probe.has_audio) or (action == "note" and not probe.has_video):
        telemetry.fail("unsupported")
        await status.edit_text(DOWNLOAD_ERROR)
        return
    if action != "note" and not probe.has_audio:
        telemetry.fail("unsupported")
        await status.edit_text(DOWNLOAD_ERROR)
        return
    if action == "music":
        await _recognize(status, source, probe.duration, user_id=user_id, file_id=file_id, clip=clip)
        return

    audio = action == "audio"
    voice = action == "voice"
    output = source.with_name("voice.ogg" if voice else "audio.mp3" if audio else "note.mp4")
    await queue.run_media_work(
        queue._convert_download, source, output, audio_only=audio or voice, voice=voice,
        input_options=INPUT_OPTIONS, probe=probe,
    )
    if output.stat().st_size > queue.MAX_TELEGRAM_PART_BYTES:
        telemetry.fail("size")
        await status.edit_text(DOWNLOAD_ERROR)
        return

    reply = None
    if status.reply_to_message:
        reply = ReplyParameters(message_id=status.reply_to_message.message_id, allow_sending_without_reply=True)
    options = dict(
        chat_id=status.chat.id,
        message_thread_id=status.message_thread_id if status.is_topic_message else None,
        reply_parameters=reply,
        **queue._upload_options(),
    )
    if voice:
        await bot.send_voice(voice=FSInputFile(output), **options)
    elif audio:
        await bot.send_audio(audio=FSInputFile(output), **options)
    else:
        await bot.send_video_note(video_note=FSInputFile(output), length=queue.VIDEO_NOTE_SIZE, **options)
    telemetry.delivered("voice" if voice else "audio" if audio else "video", telemetry.file_size(output))
    try:
        await status.delete()
    except Exception:
        logging.warning("Не удалось удалить статус обработки вложения", exc_info=True)


async def process_media(bot: Bot, status: Message, file_id: str, action: str, *, user_id: int,
                        clip: clips.Clip | None = None) -> None:
    """Process a Telegram attachment once, keeping only active work in memory."""
    if _pending_jobs[user_id] >= settings.get("jobs"):
        await status.edit_text(queue.QUEUE_LIMIT_MESSAGE)
        return
    if sum(_pending_jobs.values()) >= MAX_PENDING_JOBS:
        await status.edit_text("Очередь заполнена. Попробуйте позже.")
        return

    _pending_jobs[user_id] += 1
    try:
        mode = {"music": "recognition", "audio": "audio", "note": "video_note", "voice": "voice"}[action]
        async with queue.media_work_lock, telemetry.track("", "attachment", mode):
            with tempfile.TemporaryDirectory(dir=queue.VIDEO_DIR, prefix="attachment_") as folder:
                source = Path(folder) / "source"
                try:
                    remote = await bot.get_file(file_id, **queue._upload_options())
                    if not remote.file_path or too_large(remote.file_size):
                        telemetry.fail("size")
                        await status.edit_text(DOWNLOAD_ERROR)
                        return
                    await bot.download_file(remote.file_path, destination=source, timeout=300)
                except TelegramBadRequest as error:
                    if "file is too big" not in error.message.lower():
                        raise
                    telemetry.fail("size")
                    await status.edit_text(DOWNLOAD_ERROR)
                    return
                if too_large(source.stat().st_size):
                    telemetry.fail("size")
                    await status.edit_text(DOWNLOAD_ERROR)
                    return
                await _process_file(bot, status, source, action, user_id=user_id, file_id=file_id, clip=clip)
    except Exception as error:
        logging.warning("Ошибка обработки вложения %s (%s)", action, type(error).__name__)
        await status.edit_text(DOWNLOAD_ERROR)
    finally:
        _pending_jobs[user_id] -= 1
        if not _pending_jobs[user_id]:
            del _pending_jobs[user_id]

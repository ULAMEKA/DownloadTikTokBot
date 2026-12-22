"""One-off Telegram attachments. No URL lookup, media cache or storage chat."""

import asyncio
import logging
import math
import tempfile
from collections import Counter
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, Message, ReplyParameters

from services import queue

# Only self-contained media containers. In particular, never open playlists.
INPUT_OPTIONS = (
    "-protocol_whitelist", "file",
    "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf,mp3,aac,ogg,wav,flac,amr",
)
MAX_PENDING_JOBS = 32
RECOGNITION_TIMEOUT = 300
_pending_jobs: Counter[int] = Counter()


def size_error() -> str:
    if queue.LOCAL_BOT_API_URL:
        return queue._source_size_limit_message()
    return "❌ Файл слишком большой. В облачном режиме бот может скачать до 20 МБ."


def too_large(size: int | None) -> bool:
    limit = queue.MAX_SOURCE_VIDEO_BYTES if queue.LOCAL_BOT_API_URL else 20 * 1024 * 1024
    return size is not None and size > limit


async def _recognize(status: Message, source: Path, duration: float | None) -> None:
    if not duration or not math.isfinite(duration) or duration <= 0:
        await status.edit_text("❌ Не удалось определить длительность аудио.")
        return
    tracks = await asyncio.wait_for(
        queue._recognize_music_tracks(source, duration, input_options=INPUT_OPTIONS),
        timeout=RECOGNITION_TIMEOUT,
    )
    if tracks is None:
        await status.edit_text("❌ Не удалось распознать музыку. Попробуйте ещё раз.")
    elif not tracks:
        await status.edit_text("Музыка не найдена.")
    else:
        first, *rest = queue._music_message_parts(tracks)
        await status.edit_text(first, parse_mode=ParseMode.HTML)
        for part in rest:
            await status.answer(part, parse_mode=ParseMode.HTML)


async def _process_file(status: Message, source: Path, action: str) -> None:
    probe = await queue.run_media_work(queue._probe_media, source, INPUT_OPTIONS)
    if not (probe.has_video or probe.has_audio) or (action == "note" and not probe.has_video):
        await status.edit_text("❌ Не удалось прочитать файл. Проверьте его формат.")
        return
    if action != "note" and not probe.has_audio:
        await status.edit_text("❌ В видео нет аудиодорожки.")
        return
    if action == "music":
        await _recognize(status, source, probe.duration)
        return

    audio = action == "audio"
    output = source.with_name("audio.mp3" if audio else "note.mp4")
    await queue.run_media_work(
        queue._convert_download, source, output, audio_only=audio,
        input_options=INPUT_OPTIONS, probe=probe,
    )
    if output.stat().st_size > queue.MAX_TELEGRAM_PART_BYTES:
        await status.edit_text("❌ Файл слишком большой для отправки в Telegram.")
        return

    reply = None
    if status.reply_to_message:
        reply = ReplyParameters(message_id=status.reply_to_message.message_id, allow_sending_without_reply=True)
    if audio:
        await status.answer_audio(
            audio=FSInputFile(output), reply_parameters=reply, **queue._upload_options(),
        )
    else:
        await status.answer_video_note(
            video_note=FSInputFile(output), length=queue.VIDEO_NOTE_SIZE, reply_parameters=reply,
        )
    try:
        await status.delete()
    except Exception:
        logging.warning("Не удалось удалить статус обработки вложения", exc_info=True)


async def process_media(bot: Bot, status: Message, file_id: str, action: str, *, user_id: int) -> None:
    """Process a Telegram attachment once, keeping only active work in memory."""
    if _pending_jobs[user_id] >= queue.MAX_ACTIVE_DOWNLOADS_PER_USER:
        await status.edit_text(queue.QUEUE_LIMIT_MESSAGE)
        return
    if sum(_pending_jobs.values()) >= MAX_PENDING_JOBS:
        await status.edit_text("Очередь заполнена. Попробуйте позже.")
        return

    _pending_jobs[user_id] += 1
    try:
        async with queue.media_work_lock:
            with tempfile.TemporaryDirectory(dir=queue.VIDEO_DIR, prefix="attachment_") as folder:
                source = Path(folder) / "source"
                try:
                    await bot.download(file_id, destination=source, timeout=300)
                except TelegramBadRequest as error:
                    if "file is too big" not in error.message.lower():
                        raise
                    await status.edit_text(size_error())
                    return
                if too_large(source.stat().st_size):
                    await status.edit_text(size_error())
                    return
                await _process_file(status, source, action)
    except Exception as error:
        logging.warning("Ошибка обработки вложения %s (%s)", action, type(error).__name__)
        await status.edit_text("❌ Не удалось обработать файл. Попробуйте ещё раз.")
    finally:
        _pending_jobs[user_id] -= 1
        if not _pending_jobs[user_id]:
            del _pending_jobs[user_id]

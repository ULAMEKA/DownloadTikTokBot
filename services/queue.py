import asyncio
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import Awaitable, Callable, Iterator, Sequence, TypeVar
from urllib.parse import urlsplit

import imageio_ffmpeg
import yt_dlp
from aiogram import Bot, html
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAnimation,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from gallery_dl.extractor.message import Message as GalleryMessage
from gallery_dl.extractor.tiktok import TiktokPostExtractor, TiktokVmpostExtractor

from db.session import SessionLocal
from db.models import AlbumCache, DownloadQueue, MusicRequest
from services import music_context, music_recognition as music, music_clips as clips
from caption import CAPTION_LIMIT, build_caption, source_link
from services import settings, telemetry, inline_voice, analytics, youtube_retry
from services.media_cache import (
    CachedVideo,
    MediaIdentity,
    MediaProvider,
    VideoCacheUpdate,
    cache_media_identity,
    find_cached_video,
    find_cached_video_by_identity,
    invalidate_cached_video,
    is_invalid_cached_file_id_error,
    media_identity_from_cache_key,
    media_cache_key,
    media_identity_from_source,
    upsert_cached_video,
)
from services.post_media import (
    AUDIO_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    MAX_POST_ATTACHMENTS,
    MAX_POST_FILE_BYTES,
    PHOTO_EXTENSIONS,
    POST_EXTENSIONS,
    VIDEO_EXTENSIONS,
    DownloadedPost,
    PostUnavailableError,
    VideoTooLargeError,
    download_gallery_post,
    download_threads_post,
)
from utils.links import is_threads_url, uses_post_downloader, public_description
from utils.messages import DOWNLOAD_ERROR
from utils.media_cookies import cookie_files_for_url
from utils.telegram_api import (
    LOCAL_BOT_API_URL,
    LOCAL_UPLOAD_TIMEOUT_SECONDS,
    MAX_SOURCE_VIDEO_BYTES,
    MAX_TELEGRAM_UPLOAD_BYTES as MAX_TELEGRAM_PART_BYTES,
)

BASE_DIR = Path(__file__).parent
PARENT_DIR = BASE_DIR.parent
VIDEO_DIR = PARENT_DIR / "videos"
VIDEO_DIR.mkdir(exist_ok=True)
PHOTO_DURATION = 2.5
SLIDESHOW_WIDTH = 480
SLIDESHOW_HEIGHT = 854
SLIDESHOW_VIDEO_PRESET = "ultrafast"
SLIDESHOW_VIDEO_CRF = 26
SLIDESHOW_AUDIO_BITRATE = "128k"
FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()
FFPROBE_EXE = shutil.which("ffprobe")

# ID канала-хранилища (отрицательное число для каналов, например -1001234567890)
STORAGE_CHAT_ID: str | None = os.getenv("STORAGE_CHAT_ID")

_IMAGE_EXTENSIONS = {".avif", ".jpeg", ".jpg", ".png", ".webp"}
_AUDIO_EXTENSIONS = {".aac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
_VIDEO_EXTENSIONS = {".m4v", ".mkv", ".mov", ".mp4", ".webm"}
DEFAULT_FORMAT = "bestvideo*+bestaudio/best"
VIDEO_NOTE_MODE = "video_note"
AUDIO_ONLY_MODE = "audio"
VOICE_MODE = "voice"
CONVERTED_DOWNLOAD_MODES = (VIDEO_NOTE_MODE, AUDIO_ONLY_MODE, VOICE_MODE)
INLINE_CONVERSION_PREFIX = "inline_convert:"
VIDEO_NOTE_MAX_SECONDS = 60
VIDEO_NOTE_SIZE = 384
MAX_MEDIA_GROUP_PARTS = 10
MEDIA_GROUP_TIMEOUT_PER_PART_SECONDS = 120
MAX_QUALITY_OPTIONS = 6
MAX_ACTIVE_DOWNLOADS_PER_USER = 2
MUSIC_MESSAGE_LIMIT = 4096
MUSIC_JOB_PREFIX = "music:"
MUSIC_PAGE_PREFIX = "music_page:"
MUSIC_START_PREFIX = "music_"
VIDEO_START_PREFIX = "video_"
TELEGRAM_START_PAYLOAD_LIMIT = 64
QUEUE_WAKEUP_TIMEOUT_SECONDS = 60.0
QUEUE_ERROR_BACKOFF_SECONDS = 1.0
FINALIZATION_RETRY_INITIAL_SECONDS = 0.25
FINALIZATION_RETRY_MAX_SECONDS = 5.0
QUEUE_LIMIT_MESSAGE = (
    "Достигнут лимит одновременных загрузок. "
    "Дождись завершения текущих загрузок."
)
_placeholder_ready_at: dict[tuple[str, int], float] = {}
_inline_placeholder_ready_at: dict[str, float] = {}
_enqueue_lock = asyncio.Lock()
media_work_lock = asyncio.Lock()
_queue_wakeup = asyncio.Event()
_ydl_lock = threading.Lock()
_music_bot_username_cache: str | None = None
_music_bot_username_lock = asyncio.Lock()


@dataclass(frozen=True)
class VideoQuality:
    format_id: str | None
    label: str
    filesize: int | None


@dataclass(frozen=True)
class MediaInspection:
    identity: MediaIdentity | None
    source_url: str
    likes: int | None
    description: str | None
    width: int | None
    height: int | None
    duration: float | None
    qualities: tuple[VideoQuality, ...]
    info: dict[str, object]
    fast_format_id: str | None = None


@dataclass(frozen=True)
class MediaProbe:
    has_video: bool
    has_audio: bool
    video_codec: str | None = None
    audio_codec: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    duration: float | None = None
    pixel_format: str | None = None
    sample_aspect_ratio: str | None = None
    rotation: int = 0


@dataclass(frozen=True)
class PreparedVideo:
    path: Path
    probe: MediaProbe
    bypassed_ffmpeg: bool
    preparation_mode: str = "direct"


@dataclass(frozen=True)
class GalleryDownloadResult:
    media_id: str | None
    path: Path
    probe: MediaProbe
    width: int | None
    height: int | None
    description: str | None
    duration: float | None
    generated_slideshow: bool = False

    @property
    def has_audio(self) -> bool:
        return self.probe.has_audio

    def metadata(self) -> tuple[
        str | None,
        int | None,
        int | None,
        str | None,
        float | None,
    ]:
        return self.media_id, self.width, self.height, self.description, self.duration


@dataclass(frozen=True)
class VideoSplitOutcome:
    parts: list[Path]
    part_dir: Path | None
    attempts: int


@dataclass(frozen=True)
class QueueJob:
    id: int
    chat_id: str
    user_id: str | None
    filename: str
    tiktok_link: str
    format_id: str | None
    reply_to_message_id: int | None
    inline_message_id: str | None
    enqueued_at: datetime | None

    @property
    def direct_mode(self) -> str | None:
        if self.inline_message_id and self.inline_message_id.startswith("direct:"):
            return self.inline_message_id.removeprefix("direct:")
        return None

    @property
    def inline_conversion(self) -> tuple[str, str] | None:
        value = self.inline_message_id or ""
        if value.startswith(INLINE_CONVERSION_PREFIX):
            mode, _, inline_id = value.removeprefix(INLINE_CONVERSION_PREFIX).partition(":")
            if mode in CONVERTED_DOWNLOAD_MODES and inline_id:
                return mode, inline_id
        return None

    @property
    def is_music(self) -> bool:
        return bool(
            self.inline_message_id
            and self.inline_message_id.startswith(MUSIC_JOB_PREFIX)
        )

    @property
    def music_token(self) -> str:
        return (self.inline_message_id or "").removeprefix(MUSIC_JOB_PREFIX).partition(":")[0]

    @property
    def music_clip(self) -> clips.Clip | None:
        # Persist the requested interval in the existing music:<token> queue payload.
        _, _, times = (self.inline_message_id or "").removeprefix(MUSIC_JOB_PREFIX).partition(":")
        if not times:
            return None
        start, end = times.split(":")
        return clips.Clip(int(start), int(end))


@dataclass(frozen=True)
class MusicRequestSnapshot:
    token: str
    user_id: str
    chat_id: str
    status_message_id: int | None
    inline_message_id: str | None
    tiktok_link: str
    format_id: str | None
    state: str
    music_tracks: str | None


_METRIC_STAGE_NAMES = (
    "cache",
    "inspect",
    "download",
    "prepare",
    "split",
    "storage",
    "delivery",
)


@dataclass
class JobStageMetrics:
    job_id: int
    started_at: float = field(default_factory=lambda: time.monotonic())
    durations_ms: dict[str, int] = field(default_factory=dict)
    download_backend: str = "none"
    download_fallback: str = "none"
    split_attempts: int = 0
    preparation_mode: str = "direct"
    music_errors: int = 0

    @contextmanager
    def stage(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            duration_ms = round((time.monotonic() - started) * 1000)
            telemetry.stage(name, duration_ms)
            self.durations_ms[name] = self.durations_ms.get(name, 0) + duration_ms

    def log_summary(
        self,
        *,
        cache_status: str,
        ffmpeg_bypassed: bool | None,
        queue_wait_ms: int | None,
    ) -> None:
        safe_cache_status = (
            cache_status
            if cache_status in {"hit", "miss", "not_applicable"}
            else "unknown"
        )
        if ffmpeg_bypassed is True:
            safe_ffmpeg_bypassed = "true"
        elif ffmpeg_bypassed is False:
            safe_ffmpeg_bypassed = "false"
        else:
            safe_ffmpeg_bypassed = "null"
        safe_download_backend = (
            self.download_backend
            if self.download_backend in {"none", "info_snapshot", "url", "gallery"}
            else "unknown"
        )
        safe_download_fallback = (
            self.download_fallback
            if self.download_fallback in {"none", "gallery"}
            else "unknown"
        )
        safe_split_attempts = (
            min(12, self.split_attempts)
            if isinstance(self.split_attempts, int)
            and not isinstance(self.split_attempts, bool)
            and self.split_attempts > 0
            else 0
        )
        safe_preparation_mode = (
            self.preparation_mode
            if self.preparation_mode in {
                "direct",
                "remux_copy",
                "audio_to_aac",
                "rejected_no_fast_h264",
                "slideshow_encode",
                *CONVERTED_DOWNLOAD_MODES,
            }
            else "unknown"
        )
        fields = [
            "job_stage_summary",
            f"job_id={self.job_id}",
            f"cache_status={safe_cache_status}",
            f"ffmpeg_bypassed={safe_ffmpeg_bypassed}",
            f"download_backend={safe_download_backend}",
            f"download_fallback={safe_download_fallback}",
            f"split_attempts={safe_split_attempts}",
            f"preparation_mode={safe_preparation_mode}",
        ]
        if queue_wait_ms is not None:
            fields.append(f"queue_wait_ms={queue_wait_ms}")
        fields.extend(
            f"{name}_ms={self.durations_ms.get(name, 0)}"
            for name in _METRIC_STAGE_NAMES
        )
        fields.append(f"total_ms={round((time.monotonic() - self.started_at) * 1000)}")
        logging.info("%s", " ".join(fields))


@contextmanager
def _job_stage(metrics: JobStageMetrics | None, name: str):
    if metrics is None:
        yield
        return
    with metrics.stage(name):
        yield


def _queue_wait_ms(
    enqueued_at: datetime | None,
    *,
    now: datetime | None = None,
) -> int | None:
    if enqueued_at is None:
        return None
    observed_at = now or datetime.now(timezone.utc)
    if enqueued_at.tzinfo is None:
        enqueued_at = enqueued_at.replace(tzinfo=timezone.utc)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    try:
        return max(0, round((observed_at - enqueued_at).total_seconds() * 1000))
    except (OverflowError, TypeError, ValueError):
        return None


MusicTrack = tuple[int, str, str]
_FinalizationResult = TypeVar("_FinalizationResult")


class VideoSplitError(Exception):
    def __init__(self, message: str = "Не удалось разделить видео", *, attempts: int = 0):
        super().__init__(message)
        self.attempts = attempts


class MissingAudioError(Exception):
    pass


class ConvertedMediaTooLargeError(Exception):
    pass


def _source_video_too_large(size: int | None) -> bool:
    return size is not None and size > settings.source_limit()


class PartialVideoDeliveryError(Exception):
    """Первые части уже отправлены в чат, остальные доставить не удалось."""

    def __init__(self, delivered: int, total: int) -> None:
        super().__init__(f"Доставлено частей: {delivered}/{total}")
        self.delivered = delivered
        self.total = total


class MediaPreparationError(Exception):
    pass


class NoFastH264FormatError(MediaPreparationError):
    pass


class StaleInfoSnapshotError(MediaPreparationError):
    pass


class InfoSnapshotDownloadError(MediaPreparationError):
    pass


async def enqueue_download(
    session: AsyncSession,
    item: DownloadQueue,
    user_id: str,
) -> bool:
    async with _enqueue_lock:
        result = await session.execute(
            select(func.count())
            .select_from(DownloadQueue)
            .where(DownloadQueue.user_id == user_id)
        )
        if result.scalar_one() >= settings.get("jobs"):
            return False

        item.user_id = user_id
        session.add(item)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        notify_queue_enqueued()
        return True


async def video_queue_position(session: AsyncSession, job_id: int) -> int:
    """Return the visible position in the worker's video-priority class."""
    result = await session.execute(
        select(func.count())
        .select_from(DownloadQueue)
        .where(
            DownloadQueue.id <= job_id,
            or_(
                DownloadQueue.inline_message_id.is_(None),
                ~DownloadQueue.inline_message_id.startswith(MUSIC_JOB_PREFIX),
            ),
        )
    )
    return result.scalar_one()


def notify_queue_enqueued() -> None:
    _queue_wakeup.set()


def hold_placeholder(chat_id: str, message_id: int) -> None:
    _placeholder_ready_at[(chat_id, message_id)] = (
        asyncio.get_running_loop().time() + settings.get("delay")
    )


def release_placeholder(chat_id: str, message_id: int) -> None:
    _placeholder_ready_at.pop((chat_id, message_id), None)


def hold_inline_placeholder(inline_message_id: str) -> None:
    _inline_placeholder_ready_at[inline_message_id] = (
        asyncio.get_running_loop().time() + settings.get("delay")
    )


def _to_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _to_float(value: object) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _format_megabytes(value: int | None) -> str:
    return f"{value / 1_000_000:.0f} МБ" if value is not None else "размер неизвестен"


def _is_h264(vcodec: object) -> bool:
    return isinstance(vcodec, str) and vcodec.lower().startswith(("h264", "avc"))


def _is_fast_h264_direct(path: Path, probe: MediaProbe) -> bool:
    return (
        path.suffix.lower() == ".mp4"
        and probe.has_video
        and probe.has_audio
        and _is_h264(probe.video_codec)
        and probe.pixel_format in (None, "yuv420p")
        and probe.audio_codec == "aac"
        and probe.sample_aspect_ratio in (None, "1:1")
        and not probe.rotation
    )


def release_inline_placeholder(inline_message_id: str) -> None:
    _inline_placeholder_ready_at.pop(inline_message_id, None)


def _has_video(item: dict[str, object]) -> bool:
    codec = item.get("vcodec")
    return codec is not None and not (
        isinstance(codec, str) and codec.lower() == "none"
    )


def _has_unknown_video(item: dict[str, object]) -> bool:
    codec = item.get("vcodec")
    return codec is None or (
        isinstance(codec, str)
        and codec.strip().lower() in {"", "unknown", "n/a"}
    )


def _has_audio(item: dict[str, object]) -> bool:
    codec = item.get("acodec")
    return codec is not None and not (
        isinstance(codec, str) and codec.lower() == "none"
    )


def _combined_source_may_have_audio(item: dict[str, object]) -> bool:
    codec = item.get("acodec")
    return not (isinstance(codec, str) and codec.lower() == "none")


def _audio_quality_key(item: dict[str, object]) -> tuple[int, int, int]:
    return (
        _to_int(item.get("abr")) or 0,
        _to_int(item.get("tbr")) or 0,
        _to_int(item.get("filesize") or item.get("filesize_approx")) or 0,
    )


def _fast_h264_rank(item: dict[str, object]) -> tuple[float, int, int, int]:
    return (
        _to_float(item.get("fps")) or 0.0,
        (_to_int(item.get("width")) or 0) * (_to_int(item.get("height")) or 0),
        _to_int(item.get("tbr")) or 0,
        _to_int(item.get("filesize") or item.get("filesize_approx")) or 0,
    )


def select_fast_h264_format(
    formats: object,
    *,
    allow_unknown_mp4: bool = False,
) -> str | None:
    if not isinstance(formats, list):
        return None
    typed = [item for item in formats if isinstance(item, dict)]
    audio = [
        item
        for item in typed
        if not _has_video(item) and _has_audio(item) and isinstance(item.get("format_id"), str)
    ]
    best_aac = max(
        (
            item
            for item in audio
            if str(item.get("acodec", "")).lower().startswith("aac")
        ),
        key=_audio_quality_key,
        default=None,
    )
    best_audio = max(audio, key=_audio_quality_key, default=None)
    classes = (
        lambda item: _is_h264(item.get("vcodec")) and _has_audio(item)
        and str(item.get("acodec", "")).lower().startswith("aac"),
        lambda item: _is_h264(item.get("vcodec"))
        and _combined_source_may_have_audio(item),
        lambda item: _is_h264(item.get("vcodec"))
        and not _combined_source_may_have_audio(item)
        and best_aac,
        lambda item: _is_h264(item.get("vcodec"))
        and not _combined_source_may_have_audio(item)
        and best_audio,
    )
    for allowed in classes:
        candidates = [item for item in typed if _has_video(item) and allowed(item)]
        if not candidates:
            continue
        selected = max(candidates, key=_fast_h264_rank)
        video_id = selected.get("format_id")
        if not isinstance(video_id, str):
            continue
        if _combined_source_may_have_audio(selected):
            return video_id
        audio_item = best_aac or best_audio
        audio_id = audio_item.get("format_id") if audio_item else None
        if isinstance(audio_id, str):
            return f"{video_id}+{audio_id}"

    if allow_unknown_mp4:
        unknown_candidates = [
            item
            for item in typed
            if _has_unknown_video(item)
            and str(item.get("ext") or "").lower() == "mp4"
            and isinstance(item.get("format_id"), str)
        ]
        selected = max(unknown_candidates, key=_fast_h264_rank, default=None)
        if selected is not None:
            video_id = selected.get("format_id")
            if isinstance(video_id, str):
                if _combined_source_may_have_audio(selected):
                    return video_id
                audio_item = best_aac or best_audio
                audio_id = audio_item.get("format_id") if audio_item else None
                if isinstance(audio_id, str):
                    return f"{video_id}+{audio_id}"
    return None


def _codec_label(codec: object) -> str | None:
    if not isinstance(codec, str):
        return None
    value = codec.lower()
    if value.startswith(("h264", "avc")):
        return "H.264"
    if value.startswith(("h265", "hev", "hvc")):
        return "H.265"
    return codec.split(".", 1)[0].upper()


def _quality_options(formats: object) -> list[VideoQuality]:
    if not isinstance(formats, list):
        return []

    typed_formats = [item for item in formats if isinstance(item, dict)]
    audio_formats = [
        item
        for item in typed_formats
        if not _has_video(item) and _has_audio(item) and isinstance(item.get("format_id"), str)
    ]
    best_audio = max(audio_formats, key=_audio_quality_key, default=None)

    ranked_options: list[tuple[tuple[float, int, int, int], VideoQuality]] = []
    seen: set[tuple[object, object, object, object, int | None]] = set()
    for item in formats:
        if not isinstance(item, dict) or not _has_video(item):
            continue
        format_id = item.get("format_id")
        if not isinstance(format_id, str):
            continue

        audio_size = 0
        if not _has_audio(item):
            if best_audio is None:
                continue
            audio_format_id = best_audio.get("format_id")
            if not isinstance(audio_format_id, str):
                continue
            format_id = f"{format_id}+{audio_format_id}"
            audio_size = _to_int(
                best_audio.get("filesize") or best_audio.get("filesize_approx")
            ) or 0

        filesize = _to_int(item.get("filesize") or item.get("filesize_approx"))
        if filesize is not None:
            filesize += audio_size
        if _source_video_too_large(filesize):
            continue
        width = _to_int(item.get("width"))
        height = _to_int(item.get("height"))
        bitrate = _to_int(item.get("tbr"))
        fps = _to_float(item.get("fps"))
        key = (width, height, fps, bitrate, filesize)
        if key in seen:
            continue
        seen.add(key)
        resolution = f"{width}×{height}" if width and height else "Видео"
        fps_label = f"{fps:g} FPS" if fps else None
        codec_label = _codec_label(item.get("vcodec"))
        bitrate_label = f"{bitrate} кбит/с" if bitrate else None
        label = " · ".join(part for part in (
            resolution,
            fps_label,
            codec_label,
            bitrate_label,
            _format_megabytes(filesize),
        ) if part)
        rank = (
            fps or 0.0,
            (width or 0) * (height or 0),
            bitrate or 0,
            filesize or 0,
        )
        ranked_options.append((rank, VideoQuality(format_id, label[:64], filesize)))

    ranked_options.sort(key=lambda option: option[0], reverse=True)
    return [option for _, option in ranked_options[:MAX_QUALITY_OPTIONS]]


def _inspection_from_snapshot(url: str, info: dict[str, object]) -> MediaInspection:
    source_url = (
        str(info.get("webpage_url") or url)
        if "tiktok.com/" in url.lower()
        else url
    )
    identity = (
        media_identity_from_source(source_url, info.get("id"))
        or media_identity_from_source(url, info.get("id"))
    )
    raw_description = info.get("description")
    width, height = _extract_dimensions(info)
    return MediaInspection(
        identity=identity,
        source_url=source_url,
        likes=_to_int(info.get("like_count")),
        description=str(raw_description) if raw_description else None,
        width=width,
        height=height,
        duration=_to_float(info.get("duration")),
        qualities=tuple(_quality_options(info.get("formats"))),
        info=info,
        fast_format_id=select_fast_h264_format(
            info.get("formats"),
            allow_unknown_mp4=(
                identity is not None
                and identity.provider is MediaProvider.INSTAGRAM
            ),
        ),
    )


def require_fast_h264_format(inspection: MediaInspection) -> str:
    if inspection.fast_format_id:
        return inspection.fast_format_id
    raise NoFastH264FormatError("Источник не содержит совместимый H.264/AAC поток")


def _youtube_resolution(item):
    if not isinstance(item, dict) or not _has_video(item) or item.get("has_drm"):
        return 0
    return min(_to_int(item.get("width")) or 0, _to_int(item.get("height")) or 0)


def youtube_formats(formats):
    """Treat a few pixels of encoder padding as 720p on either orientation."""
    sizes = {_youtube_resolution(item) for item in formats}
    quality = 720 if 720 in sizes else max((n for n in sizes if 0 < n <= 728), default=0)
    if not quality:
        return []
    return [item for item in formats if _youtube_resolution(item) == quality
            or (not _has_video(item) and _has_audio(item))]


def _extract_ydl(url, options, *, download, preview=False, youtube_video=False):
    youtube = analytics.platform_for(url) == "youtube"
    if youtube:
        options = dict(options, retries=0, fragment_retries=0, extractor_retries=0,
                       concurrent_fragment_downloads=1)

    def extract(cookie_file=None):
        opts = dict(options, cookiefile=str(cookie_file)) if cookie_file else options
        with (nullcontext() if preview or youtube else _ydl_lock), yt_dlp.YoutubeDL(opts) as ydl:
            if youtube and youtube_video:
                select = ydl.format_selector

                def select_quality(context):
                    formats = youtube_formats(context["formats"])
                    if not formats:
                        return []
                    return select({**context, "formats": formats})

                ydl.format_selector = select_quality
            info = ydl.extract_info(url, download=download)
            if download:
                return info
            if not isinstance(info, dict):
                raise MediaPreparationError("yt-dlp не вернул метаданные")
            return ydl.sanitize_info(info)

    if not youtube:
        return extract()
    if preview:
        return youtube_retry.run(extract, preview=True)

    files = cookie_files_for_url(url)

    def authenticated():
        # yt-dlp writes its cookie jar on close. Keep the original read-only.
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory) / "youtube.cookies.txt"
            shutil.copyfile(files[0], jar)
            return extract(jar)

    return youtube_retry.run(extract, authenticated=authenticated if files else None)


def inspect_media(url: str, *, preview: bool = False) -> MediaInspection:
    last_error: Exception | None = None
    with _ydl_option_variants(url) as variants:
        for index, opts in enumerate(variants):
            try:
                if preview:
                    # The download worker can hold its lock for an entire video.
                    # Preview uses its own yt-dlp instance and temporary cookie file.
                    opts = {
                        **opts, "socket_timeout": 3, "retries": 0,
                        "extractor_retries": 0, "playlist_items": f"1:{MAX_POST_ATTACHMENTS}",
                    }
                sanitized = _extract_ydl(url, opts, download=False, preview=preview)
                if not isinstance(sanitized, dict):
                    raise MediaPreparationError("yt-dlp вернул некорректные метаданные")
                return _inspection_from_snapshot(url, sanitized)
            except Exception as error:
                last_error = error
                if index + 1 < len(variants):
                    logging.info("yt-dlp: повторяем получение метаданных с cookies")
    if last_error is not None:
        raise last_error
    raise MediaPreparationError("yt-dlp не вернул метаданные")


def list_video_qualities(url: str) -> list[VideoQuality]:
    return list(inspect_media(url).qualities)


def needs_quality_choice(qualities: list[VideoQuality]) -> bool:
    """Only ask when the available source is too large for one Telegram video."""
    return any(
        quality.filesize is not None and quality.filesize > MAX_TELEGRAM_PART_BYTES
        for quality in qualities
    )


class _YtdlpLogger:
    def debug(self, message: str) -> None:
        logging.debug("yt-dlp: %s", message)

    def info(self, message: str) -> None:
        logging.debug("yt-dlp: %s", message)

    def warning(self, message: str) -> None:
        logging.info("yt-dlp: %s", message)

    def error(self, message: str) -> None:
        logging.debug("yt-dlp: %s", message)


def _ydl_base_options(cookie_file: Path | None = None) -> dict[str, object]:
    options: dict[str, object] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _YtdlpLogger(),
        "noplaylist": True,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "socket_timeout": 30,
        "ffmpeg_location": FFMPEG_EXE,
        "js_runtimes": {"deno": {}, "node": {}},
        # Не меняем 60 FPS на 30 ради разрешения; затем берём максимум детализации.
        "format_sort": ["fps", "res", "br"],
    }
    if cookie_file is not None:
        options["cookiefile"] = str(cookie_file)
    return options


@contextmanager
def _ydl_option_variants(url: str):
    variants = [_ydl_base_options()]
    if analytics.platform_for(url) == "youtube":
        # _extract_ydl owns both phases under one lock and one attempt budget.
        yield variants
        return
    cookie_copies: list[Path] = []
    for cookie_file in cookie_files_for_url(url):
        descriptor, temporary_name = tempfile.mkstemp(
            dir=VIDEO_DIR,
            prefix="media_cookies_",
            suffix=".txt",
        )
        os.close(descriptor)
        cookie_copy = Path(temporary_name)
        try:
            shutil.copyfile(cookie_file, cookie_copy)
            variants.append(_ydl_base_options(cookie_copy))
            cookie_copies.append(cookie_copy)
        except OSError as error:
            logging.warning("Не удалось подготовить cookie-файл: %s", error)
            cookie_copy.unlink(missing_ok=True)
    try:
        yield variants
    finally:
        for cookie_copy in cookie_copies:
            cookie_copy.unlink(missing_ok=True)


def _info_snapshot_path(filename: str) -> Path:
    return VIDEO_DIR / f"{filename}.info.json"


def write_info_snapshot(filename: str, info: dict[str, object]) -> Path:
    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=VIDEO_DIR,
        prefix=f"{filename}.",
        suffix=".info.tmp",
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    destination = _info_snapshot_path(filename)
    try:
        temporary_path.write_text(
            json.dumps(info, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary_path, destination)
        return destination
    finally:
        temporary_path.unlink(missing_ok=True)


def move_info_snapshot(snapshot_path: Path, filename: str) -> Path:
    """Atomically transfer a bounded pending snapshot to its durable queue job."""
    destination = _info_snapshot_path(filename)
    os.replace(snapshot_path, destination)
    return destination


def _load_info_snapshot(filename: str) -> dict[str, object]:
    try:
        loaded = json.loads(_info_snapshot_path(filename).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise StaleInfoSnapshotError("Info snapshot отсутствует") from error
    except (UnicodeError, json.JSONDecodeError) as error:
        raise StaleInfoSnapshotError("Info snapshot повреждён") from error
    if not isinstance(loaded, dict):
        raise StaleInfoSnapshotError("Info snapshot имеет неверный тип")
    return loaded


def _extract_dimensions(info: dict[str, object]) -> tuple[int | None, int | None]:
    """Возвращает (width, height) видео из info-dict yt-dlp."""
    w, h = info.get("width"), info.get("height")
    if w and h:
        return int(w), int(h)  # type: ignore[arg-type]
    downloads = info.get("requested_downloads")
    if isinstance(downloads, list):
        for rd in downloads:
            w, h = rd.get("width"), rd.get("height")
            if w and h:
                return int(w), int(h)
    return None, None


def _check_music_length(info: dict, *, incomplete=False) -> None:
    if (_to_float(info.get("duration")) or 0) > music.MAX_SECONDS:
        raise music.TooLong


def _ydl_download(
    url: str,
    outtmpl: str,
    format_id: str | None = None,
    *,
    music_only: bool = False,
) -> tuple[str | None, int | None, int | None, str | None, float | None]:
    """Скачивает лучший вариант с аудио и возвращает метаданные источника."""
    # noinspection SpellCheckingInspection
    last_error: Exception | None = None
    with _ydl_option_variants(url) as variants:
        for index, base_options in enumerate(variants):
            opts = {
                **base_options,
                "outtmpl": outtmpl,  # cspell:disable-line
                "format": format_id or DEFAULT_FORMAT,
                "max_filesize": settings.source_limit(),
            }
            if music_only:
                opts["match_filter"] = _check_music_length
            try:
                info = _extract_ydl(url, opts, download=True)
                if not info:
                    raise MediaPreparationError("yt-dlp не вернул метаданные")
                expected_size = _to_int(info.get("filesize") or info.get("filesize_approx"))
                if _source_video_too_large(expected_size):
                    raise VideoTooLargeError
                vid = str(info["id"]) if info.get("id") else None
                width, height = _extract_dimensions(info)
                raw_desc = info.get("description")
                description = str(raw_desc) if raw_desc else None
                return vid, width, height, description, _to_float(info.get("duration"))
            except (VideoTooLargeError, music.TooLong):
                raise
            except Exception as error:
                last_error = error
                if index + 1 < len(variants):
                    logging.info("yt-dlp: повторяем загрузку с cookies")
    raise MediaPreparationError("yt-dlp не смог скачать медиа") from last_error


def _ydl_download_from_info_file(
    url: str,
    info_path: Path,
    outtmpl: str,
    format_id: str | None,
) -> tuple[str | None, int | None, int | None, str | None, float | None]:
    if not format_id:
        raise NoFastH264FormatError("Не выбран совместимый H.264/AAC поток")
    last_error: Exception | None = None
    with _ydl_option_variants(url) as variants:
        for index, base_options in enumerate(variants):
            opts = {
                **base_options,
                "outtmpl": outtmpl,  # cspell:disable-line
                "format": format_id,
                "max_filesize": settings.source_limit(),
            }
            try:
                info = _load_info_snapshot(info_path.name.removesuffix(".info.json"))
                expected_size = _to_int(info.get("filesize") or info.get("filesize_approx"))
                formats = info.get("formats")
                if isinstance(formats, list):
                    selected_ids = format_id.split("+")
                    selected_sizes = [
                        _to_int(item.get("filesize") or item.get("filesize_approx"))
                        for item in formats
                        if isinstance(item, dict) and item.get("format_id") in selected_ids
                    ]
                    if selected_sizes:
                        expected_size = sum(size for size in selected_sizes if size is not None)
                if _source_video_too_large(expected_size):
                    raise VideoTooLargeError
                with _ydl_lock, yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[arg-type]
                    return_code = ydl.download_with_info_file(str(info_path))
                if return_code:
                    raise InfoSnapshotDownloadError(
                        f"yt-dlp завершился с кодом {return_code}"
                    )
                inspection = _inspection_from_snapshot(url, info)
                return (
                    inspection.identity.media_id if inspection.identity else None,
                    inspection.width,
                    inspection.height,
                    inspection.description,
                    inspection.duration,
                )
            except VideoTooLargeError:
                raise
            except (
                InfoSnapshotDownloadError,
                StaleInfoSnapshotError,
                yt_dlp.utils.DownloadError,
            ) as error:
                last_error = error
                if index + 1 < len(variants):
                    logging.info("yt-dlp: повторяем загрузку info-файла с cookies")
    raise InfoSnapshotDownloadError(
        "yt-dlp не смог скачать медиа из info-файла"
    ) from last_error


def _parse_frame_rate(value: object) -> float | None:
    if not isinstance(value, str) or not value or value in {"0/0", "N/A"}:
        return None
    try:
        numerator, separator, denominator = value.partition("/")
        if separator:
            denominator_value = float(denominator)
            return float(numerator) / denominator_value if denominator_value else None
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _probe_media_with_ffprobe(path: Path, input_options: tuple[str, ...] = ()) -> MediaProbe | None:
    if not FFPROBE_EXE:
        return None
    try:
        result = subprocess.run(
            [
                FFPROBE_EXE,
                "-v", "error",
                "-show_streams",
                "-show_format",
                "-of", "json",
                *input_options,
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            errors="replace",
        )
        data = json.loads(result.stdout)
    except Exception:
        return None

    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        streams = []
    video = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict)
            and stream.get("codec_type") == "video"
            and not (
                isinstance(stream.get("disposition"), dict)
                and stream["disposition"].get("attached_pic") == 1
            )
        ),
        None,
    )
    audio = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ),
        None,
    )

    rotation = 0
    if isinstance(video, dict):
        tags = video.get("tags")
        if isinstance(tags, dict):
            rotation = _to_int(tags.get("rotate")) or 0
        side_data = video.get("side_data_list")
        if isinstance(side_data, list):
            for item in side_data:
                if isinstance(item, dict) and item.get("rotation") is not None:
                    rotation = _to_int(item.get("rotation")) or rotation
                    break

    format_data = data.get("format") if isinstance(data, dict) else None
    duration = None
    if isinstance(format_data, dict):
        duration = _to_float(format_data.get("duration"))
    if duration is None and isinstance(video, dict):
        duration = _to_float(video.get("duration"))

    return MediaProbe(
        has_video=isinstance(video, dict),
        has_audio=isinstance(audio, dict),
        video_codec=str(video.get("codec_name")) if isinstance(video, dict) else None,
        audio_codec=str(audio.get("codec_name")) if isinstance(audio, dict) else None,
        width=_to_int(video.get("width")) if isinstance(video, dict) else None,
        height=_to_int(video.get("height")) if isinstance(video, dict) else None,
        fps=(
            _parse_frame_rate(video.get("avg_frame_rate"))
            or _parse_frame_rate(video.get("r_frame_rate"))
            if isinstance(video, dict)
            else None
        ),
        duration=duration,
        pixel_format=(
            str(video.get("pix_fmt"))
            if isinstance(video, dict) and video.get("pix_fmt")
            else None
        ),
        sample_aspect_ratio=(
            str(video.get("sample_aspect_ratio"))
            if isinstance(video, dict) and video.get("sample_aspect_ratio") not in (None, "N/A")
            else None
        ),
        rotation=rotation,
    )


def _probe_media(path: Path, input_options: tuple[str, ...] = ()) -> MediaProbe:
    probe = _probe_media_with_ffprobe(path, input_options)
    if probe is not None:
        return probe

    result = subprocess.run(
        [FFMPEG_EXE, "-hide_banner", *input_options, "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        errors="replace",
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", output)
    duration = None
    if duration_match:
        duration = (
            int(duration_match.group(1)) * 3600
            + int(duration_match.group(2)) * 60
            + float(duration_match.group(3))
        )

    video_line = next((line for line in output.splitlines() if " Video: " in line), "")
    audio_line = next((line for line in output.splitlines() if " Audio: " in line), "")
    video_codec_match = re.search(r"Video:\s*([^,\s]+)", video_line)
    audio_codec_match = re.search(r"Audio:\s*([^,\s]+)", audio_line)
    dimensions_match = re.search(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)", video_line)
    pixel_format_match = re.search(r"Video:\s*[^,]+,\s*([^,(\s]+)", video_line)
    fps_match = re.search(r"([\d.]+)\s+fps\b", video_line)
    sar_match = re.search(r"SAR\s+(\d+:\d+)", video_line)
    rotation_match = re.search(r"rotation of\s+(-?\d+(?:\.\d+)?)", output)

    return MediaProbe(
        has_video=bool(video_line),
        has_audio=bool(audio_line),
        video_codec=video_codec_match.group(1) if video_codec_match else None,
        audio_codec=audio_codec_match.group(1) if audio_codec_match else None,
        width=int(dimensions_match.group(1)) if dimensions_match else None,
        height=int(dimensions_match.group(2)) if dimensions_match else None,
        fps=float(fps_match.group(1)) if fps_match else None,
        duration=duration,
        pixel_format=pixel_format_match.group(1) if pixel_format_match else None,
        sample_aspect_ratio=sar_match.group(1) if sar_match else None,
        rotation=round(float(rotation_match.group(1))) if rotation_match else 0,
    )


def _gallery_url_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [url for url in value if isinstance(url, str)]
    if isinstance(value, dict):
        urls: list[str] = []
        for key in ("MainUrl", "BackupUrl", "FallbackUrl", "UrlList"):
            urls.extend(_gallery_url_list(value.get(key)))
        return list(dict.fromkeys(urls))
    return []


def _gallery_tiktok_context(
    url: str,
    cookie_file: Path | None = None,
) -> tuple[object, dict[str, object], str] | None:
    current = url
    seen: set[str] = set()
    for _ in range(3):
        if current in seen:
            return None
        seen.add(current)
        extractor = (
            TiktokPostExtractor.from_url(current)
            or TiktokVmpostExtractor.from_url(current)
        )
        if extractor is None or getattr(extractor, "category", None) != "tiktok":
            return None

        queued_url: str | None = None
        try:
            extractor.initialize()
            if cookie_file is not None:
                extractor.cookies_load(str(cookie_file))
            for message in extractor.items():
                if message[0] == GalleryMessage.Queue:
                    queued_url = str(message[1])
                    break
                if message[0] == GalleryMessage.Directory and isinstance(message[2], dict):
                    return extractor, message[2], current
        except Exception as error:
            logging.info("gallery-dl не получил метаданные TikTok: %s", error)
            return None
        if not queued_url:
            return None
        current = queued_url
    return None


def _tiktok_video_candidate_selection(
    post: dict[str, object],
) -> tuple[list[dict[str, object]], bool]:
    video = post.get("video")
    if not isinstance(video, dict):
        return [], False

    candidates: list[dict[str, object]] = []
    bitrate_info = video.get("bitrateInfo")
    if isinstance(bitrate_info, dict):
        bitrate_info = [bitrate_info]
    if isinstance(bitrate_info, list):
        for item in bitrate_info:
            if not isinstance(item, dict):
                continue
            address = item.get("PlayAddr")
            if not isinstance(address, dict):
                continue
            urls = _gallery_url_list(address.get("UrlList"))
            if not urls:
                continue
            audio_id = None
            video_extra = item.get("VideoExtra")
            if isinstance(video_extra, str):
                try:
                    extra_data = json.loads(video_extra)
                    if isinstance(extra_data, dict) and extra_data.get("audio_file_id"):
                        audio_id = str(extra_data["audio_file_id"])
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            candidates.append({
                "urls": urls,
                "width": _to_int(address.get("Width")),
                "height": _to_int(address.get("Height")),
                "fps": _to_float(item.get("BitrateFPS")),
                "bitrate": _to_int(item.get("Bitrate")),
                "codec": str(item.get("CodecType") or ""),
                "filesize": _to_int(address.get("DataSize")),
                "audio_id": audio_id,
            })

    root_url = video.get("playAddr")
    root_urls = _gallery_url_list(root_url)
    if root_urls:
        candidates.append({
            "urls": root_urls,
            "width": _to_int(video.get("width")),
            "height": _to_int(video.get("height")),
            "fps": None,
            "bitrate": _to_int(video.get("bitrate")),
            "codec": str(video.get("codecType") or ""),
            "filesize": _to_int(video.get("size")),
            "audio_id": None,
        })

    had_video_candidates = bool(candidates)
    candidates = [
        candidate
        for candidate in candidates
        if _is_h264(candidate.get("codec"))
    ]
    candidates.sort(
        key=lambda item: (
            _to_float(item.get("fps")) or 0.0,
            (_to_int(item.get("width")) or 0) * (_to_int(item.get("height")) or 0),
            _to_int(item.get("bitrate")) or 0,
        ),
        reverse=True,
    )
    return candidates, had_video_candidates


def _tiktok_video_candidates(post: dict[str, object]) -> list[dict[str, object]]:
    candidates, _ = _tiktok_video_candidate_selection(post)
    return candidates


def _tiktok_audio_urls(video: dict[str, object], audio_id: str | None) -> list[str]:
    audio_info = video.get("bitrateAudioInfo")
    if isinstance(audio_info, dict):
        audio_info = [audio_info]
    if not isinstance(audio_info, list):
        return []

    candidates = [item for item in audio_info if isinstance(item, dict)]
    candidates.sort(
        key=lambda item: (
            1 if audio_id and str(item.get("FileId") or "") == audio_id else 0,
            _to_int(item.get("Bitrate")) or 0,
        ),
        reverse=True,
    )
    for item in candidates:
        urls = _gallery_url_list(item.get("UrlList"))
        if urls:
            return urls
    return []


def _download_gallery_stream(
    extractor: object,
    urls: list[str],
    output: Path,
) -> None:
    last_error: Exception | None = None
    for url in urls:
        output.unlink(missing_ok=True)
        response = None
        try:
            response = extractor.request(url, stream=True)  # type: ignore[attr-defined]
            expected_size = _to_int(response.headers.get("content-length"))
            if _source_video_too_large(expected_size):
                raise VideoTooLargeError
            size = 0
            with output.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if _source_video_too_large(size):
                        raise VideoTooLargeError
                    file.write(chunk)
            if size:
                return
        except VideoTooLargeError:
            output.unlink(missing_ok=True)
            raise
        except Exception as error:
            last_error = error
            output.unlink(missing_ok=True)
        finally:
            if response is not None:
                response.close()
    raise MediaPreparationError("gallery-dl не смог скачать поток") from last_error


def _mux_external_audio(video: Path, audio: Path) -> None:
    audio_probe = _probe_media(audio)
    output = video.with_name(f"{video.stem}.muxed.mp4")
    command = [
        FFMPEG_EXE, "-loglevel", "error", "-y",
        "-i", str(video),
        "-i", str(audio),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
    ]
    if audio_probe.audio_codec == "aac":
        command.extend(("-c:a", "copy"))
    else:
        command.extend(("-c:a", "aac", "-b:a", "192k"))
    command.extend(("-shortest", "-movflags", "+faststart", str(output)))
    try:
        subprocess.run(command, check=True, capture_output=True)
        if not _probe_media(output).has_audio:
            raise MissingAudioError
        os.replace(output, video)
    finally:
        output.unlink(missing_ok=True)


def _download_tiktok_post(
    extractor: object,
    post: dict[str, object],
    output: Path,
) -> tuple[str | None, int | None, int | None, str | None, float | None] | None:
    if post.get("post_type") != "video":
        return None

    candidates, had_video_candidates = _tiktok_video_candidate_selection(post)
    if not candidates:
        if had_video_candidates:
            raise NoFastH264FormatError(
                "TikTok metadata не содержит совместимый H.264 видеопоток"
            )
        return None
    last_error: Exception | None = None
    no_fast_error: NoFastH264FormatError | None = None
    video_metadata = post.get("video")
    raw_description = post.get("desc")
    for selected in candidates:
        audio_path = output.with_name(f"{output.stem}.audio.m4a")
        try:
            expected_size = _to_int(selected.get("filesize"))
            if _source_video_too_large(expected_size):
                raise VideoTooLargeError
            urls = selected.get("urls")
            if not isinstance(urls, list):
                raise MediaPreparationError("TikTok не вернул URL видеопотока")
            _download_gallery_stream(extractor, urls, output)

            probe = _probe_media(output)
            if not probe.has_video or not _is_h264(probe.video_codec):
                raise NoFastH264FormatError(
                    "gallery-dl скачал видео без совместимого H.264 потока"
                )
            if not probe.has_audio:
                selected_audio_id = selected.get("audio_id")
                audio_urls = (
                    _tiktok_audio_urls(
                        video_metadata,
                        str(selected_audio_id) if selected_audio_id else None,
                    )
                    if isinstance(video_metadata, dict)
                    else []
                )
                if not audio_urls:
                    music = post.get("music")
                    if isinstance(music, dict):
                        audio_urls = _gallery_url_list(music.get("playUrl"))
                if not audio_urls:
                    raise MissingAudioError
                _download_gallery_stream(extractor, audio_urls, audio_path)
                _mux_external_audio(output, audio_path)
                probe = _probe_media(output)
            if not probe.has_audio:
                raise MissingAudioError
            return (
                str(post.get("id")) if post.get("id") else None,
                probe.width,
                probe.height,
                str(raw_description) if raw_description else None,
                probe.duration,
            )
        except Exception as error:
            last_error = error
            if isinstance(error, NoFastH264FormatError) and no_fast_error is None:
                no_fast_error = error
            output.unlink(missing_ok=True)
            logging.info(
                "Поток TikTok %sx%s/%s FPS не подошёл: %s",
                selected.get("width"),
                selected.get("height"),
                selected.get("fps"),
                error,
            )
        finally:
            audio_path.unlink(missing_ok=True)

    if no_fast_error is not None:
        raise no_fast_error
    if isinstance(last_error, (VideoTooLargeError, MissingAudioError)):
        raise last_error
    raise MediaPreparationError("Не удалось скачать ни один поток TikTok") from last_error


def _gallery_tiktok_video_download(
    url: str,
    output: Path,
) -> tuple[str | None, int | None, int | None, str | None, float | None] | None:
    cookie_variants: list[Path | None] = [None, *cookie_files_for_url(url)]
    last_error: Exception | None = None
    no_fast_error: NoFastH264FormatError | None = None
    for index, current_cookie_file in enumerate(cookie_variants):
        try:
            context = _gallery_tiktok_context(url, current_cookie_file)
            if context is None:
                if index + 1 < len(cookie_variants):
                    logging.info("gallery-dl: повторяем получение TikTok с cookies")
                continue
            extractor, post, _ = context
            return _download_tiktok_post(extractor, post, output)
        except VideoTooLargeError:
            raise
        except Exception as error:
            last_error = error
            if isinstance(error, NoFastH264FormatError) and no_fast_error is None:
                no_fast_error = error
            output.unlink(missing_ok=True)
            if index + 1 < len(cookie_variants):
                logging.info("gallery-dl: повторяем загрузку TikTok с cookies")
                continue
    if no_fast_error is not None:
        raise no_fast_error
    if last_error is not None:
        raise last_error
    return None


def _fast_remux_h264(path: Path, probe: MediaProbe) -> PreparedVideo:
    output = path.with_name(f"{path.stem}.telegram.mp4")
    final_path = path.with_suffix(".mp4")
    audio_to_aac = probe.audio_codec != "aac"
    command = [
        FFMPEG_EXE, "-loglevel", "error", "-y",
        "-i", str(path),
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-map_metadata", "-1",
        "-c:v", "copy",
    ]
    if audio_to_aac:
        command.extend(("-c:a", "aac", "-b:a", "192k"))
    else:
        command.extend(("-c:a", "copy"))
    command.extend(("-movflags", "+faststart", str(output)))

    try:
        subprocess.run(command, check=True, capture_output=True)
        prepared_probe = _probe_media(output)
        if not prepared_probe.has_video or not prepared_probe.has_audio:
            raise MediaPreparationError("FFmpeg создал неполный файл")
        if not _is_h264(prepared_probe.video_codec):
            raise MediaPreparationError("FFmpeg не сохранил H.264 видеопоток")
        if prepared_probe.audio_codec != "aac":
            raise MediaPreparationError("FFmpeg не подготовил AAC аудиопоток")
        if _source_video_too_large(output.stat().st_size):
            raise VideoTooLargeError
        os.replace(output, final_path)
        if path != final_path:
            path.unlink(missing_ok=True)
        return PreparedVideo(
            final_path,
            prepared_probe,
            False,
            "audio_to_aac" if audio_to_aac else "remux_copy",
        )
    finally:
        output.unlink(missing_ok=True)


def _prepare_telegram_video(path: Path) -> PreparedVideo:
    probe = _probe_media(path)
    if not probe.has_video:
        raise MediaPreparationError("В файле отсутствует видеодорожка")
    if not probe.has_audio:
        raise MissingAudioError
    if not _is_h264(probe.video_codec):
        raise NoFastH264FormatError("Источник не содержит H.264 видеопоток")
    if probe.pixel_format not in (None, "yuv420p"):
        raise NoFastH264FormatError("H.264 видеопоток использует несовместимый pixel format")
    if probe.sample_aspect_ratio not in (None, "1:1") or probe.rotation:
        raise NoFastH264FormatError("H.264 видеопоток требует геометрической нормализации")
    if _is_fast_h264_direct(path, probe):
        return PreparedVideo(path, probe, True, "direct")
    return _fast_remux_h264(path, probe)


def _build_slideshow(images: list[Path], audio: Path | None, output: Path) -> None:
    concat_file = images[0].parent / "slides.txt"
    lines: list[str] = []
    for image in images:
        lines.extend((f"file '{image.name}'", f"duration {PHOTO_DURATION}"))
    lines.append(f"file '{images[-1].name}'")
    concat_file.write_text("\n".join(lines), encoding="utf-8")

    command = [
        FFMPEG_EXE, "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", concat_file.name,
    ]
    if audio:
        command.extend(("-stream_loop", "-1", "-i", audio.name))
    command.extend((
        "-vf",
        f"scale={SLIDESHOW_WIDTH}:{SLIDESHOW_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={SLIDESHOW_WIDTH}:{SLIDESHOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
        "-t", str(len(images) * PHOTO_DURATION),
        "-c:v", "libx264", "-preset", SLIDESHOW_VIDEO_PRESET,
        "-crf", str(SLIDESHOW_VIDEO_CRF), "-threads", "1",
        "-pix_fmt", "yuv420p", "-fps_mode", "vfr",
    ))
    if audio:
        command.extend((
            "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac",
            "-b:a", SLIDESHOW_AUDIO_BITRATE,
        ))
    else:
        command.append("-an")
    command.extend(("-movflags", "+faststart", str(output)))
    subprocess.run(command, cwd=images[0].parent, check=True, capture_output=True)


def _gallery_download(
    url: str,
    output: Path,
) -> GalleryDownloadResult | None:
    local_identity = media_identity_from_source(url)
    local_media_id = local_identity.media_id if local_identity is not None else None
    advanced_no_fast_error: NoFastH264FormatError | None = None
    try:
        tiktok_video = _gallery_tiktok_video_download(url, output)
        if tiktok_video is not None:
            media_id, width, height, description, duration = tiktok_video
            probe = _probe_media(output)
            return GalleryDownloadResult(
                media_id,
                output,
                probe,
                probe.width or width,
                probe.height or height,
                description,
                probe.duration or duration,
            )
    except (VideoTooLargeError, MissingAudioError):
        raise
    except NoFastH264FormatError as error:
        advanced_no_fast_error = error
        logging.info("Расширенный TikTok fallback не нашёл H.264: %s", error)
    except Exception as error:
        logging.info("Расширенный TikTok fallback не сработал: %s", error)

    with tempfile.TemporaryDirectory(dir=VIDEO_DIR, prefix="slideshow_") as directory:
        work_dir = Path(directory)
        cookie_variants: list[Path | None] = [None, *cookie_files_for_url(url)]
        last_result: subprocess.CompletedProcess[str] | None = None
        for index, current_cookie_file in enumerate(cookie_variants):
            for path in work_dir.iterdir():
                if path.is_file():
                    path.unlink(missing_ok=True)
            command = [
                sys.executable, "-m", "gallery_dl", "--config-ignore", "--no-input",
                "--no-mtime", "--directory", str(work_dir),
                "--filename", "{num}_{type}.{extension}",
                "--option", "extractor.tiktok.videos=true",
                "--option", "extractor.tiktok.photos=true",
                "--option", "extractor.tiktok.audio=true",
                "--option", "extractor.instagram.videos=true",
            ]
            command.extend(("--filesize-max", str(settings.source_limit())))
            if current_cookie_file is not None:
                command.extend((
                    "--cookies", str(current_cookie_file),
                    "--option", "extractor.cookies-update=false",
                ))
            command.append(url)
            last_result = subprocess.run(command, capture_output=True, text=True)

            files = [path for path in work_dir.iterdir() if path.is_file()]
            audio = next(
                (path for path in files if path.suffix.lower() in _AUDIO_EXTENSIONS),
                None,
            )
            video = next(
                (path for path in files if path.suffix.lower() in _VIDEO_EXTENSIONS),
                None,
            )
            if video:
                probe = _probe_media(video)
                if not probe.has_video or not _is_h264(probe.video_codec):
                    raise NoFastH264FormatError(
                        "gallery-dl скачал видео без совместимого H.264 потока"
                    )
                if not probe.has_audio and audio is None and index + 1 < len(cookie_variants):
                    logging.info("gallery-dl: повторяем загрузку видео с cookies")
                    continue
                if _source_video_too_large(video.stat().st_size):
                    raise VideoTooLargeError
                target = output.with_suffix(video.suffix)
                video.replace(target)
                if not probe.has_audio and audio is not None:
                    _mux_external_audio(target, audio)
                    probe = _probe_media(target)
                return GalleryDownloadResult(
                    local_media_id,
                    target,
                    probe,
                    probe.width,
                    probe.height,
                    None,
                    probe.duration,
                )

            images = sorted(
                (path for path in files if path.suffix.lower() in _IMAGE_EXTENSIONS),
                key=lambda path: int(path.name.partition("_")[0]),
            )
            if images:
                if audio is None and index + 1 < len(cookie_variants):
                    logging.info("gallery-dl: повторяем загрузку слайд-шоу с cookies")
                    continue
                _build_slideshow(images, audio, output)
                if _source_video_too_large(output.stat().st_size):
                    raise VideoTooLargeError
                probe = _probe_media(output)
                if not probe.has_video or not _is_h264(probe.video_codec):
                    raise MediaPreparationError("FFmpeg не создал H.264 слайд-шоу")
                return GalleryDownloadResult(
                    local_media_id,
                    output,
                    probe,
                    SLIDESHOW_WIDTH,
                    SLIDESHOW_HEIGHT,
                    None,
                    probe.duration,
                    generated_slideshow=True,
                )

            if index + 1 < len(cookie_variants):
                logging.info("gallery-dl: повторяем загрузку с cookies")

        if last_result is not None and last_result.returncode:
            logging.info("gallery-dl не скачал медиа (код %s)", last_result.returncode)
        if advanced_no_fast_error is not None:
            raise advanced_no_fast_error
        return None


def _download_media(
    url: str,
    outtmpl: str,
    slideshow_path: Path,
    format_id: str | None = None,
    metrics: JobStageMetrics | None = None,
    *,
    music_only: bool = False,
) -> tuple[str | None, int | None, int | None, str | None, float | None]:
    if metrics is not None:
        metrics.download_backend = "url"
    try:
        downloaded = _ydl_download(url, outtmpl, format_id, music_only=music_only)
        return downloaded
    except (VideoTooLargeError, music.TooLong):
        raise
    except Exception as error:
        logging.info("yt-dlp не скачал медиа, используем fallback: %s", error)
        if metrics is not None:
            metrics.download_backend = "gallery"
            metrics.download_fallback = "gallery"
        downloaded = _gallery_download(url, slideshow_path)
        if downloaded is not None:
            return downloaded.metadata()
        raise


def _convert_download(
    source: Path, output: Path, *, audio_only: bool,
    input_options: tuple[str, ...] = (), probe: MediaProbe | None = None,
    circle_mask: bool = False, voice: bool = False,
) -> None:
    command = [FFMPEG_EXE, "-loglevel", "error", "-y", *input_options, "-i", str(source)]
    if audio_only or voice:
        if not (probe or _probe_media(source, input_options)).has_audio:
            raise MissingAudioError
        command.extend(("-map", "0:a:0", "-vn"))
        if voice:
            command.extend(("-c:a", "libopus", "-ac", "1", "-ar", "48000", "-b:a", "48k", "-f", "ogg"))
        else:
            command.extend(("-c:a", "libmp3lame", "-b:a", "128k"))
    else:
        square = (
            "crop='min(iw,ih/sar)':'min(ih,iw*sar)',"
            f"scale={VIDEO_NOTE_SIZE}:{VIDEO_NOTE_SIZE},setsar=1,fps=30"
        )
        if circle_mask:
            size = f"{VIDEO_NOTE_SIZE}x{VIDEO_NOTE_SIZE}"
            # Compute the antialiased edge once, then reuse the same mask for every frame.
            command.extend((
                "-filter_complex",
                f"[0:V:0]{square}[square];"
                f"nullsrc=s={size}:r=30,trim=end_frame=1,format=gray,"
                "geq=lum='clip(255*(W/2-hypot(X-(W-1)/2,Y-(H-1)/2)),0,255)',"
                "loop=loop=-1:size=1,setpts=N/(30*TB)[mask];"
                "[square][mask]alphamerge=shortest=1[circle];"
                f"color=black:s={size}:r=30[background];"
                "[background][circle]overlay=shortest=1[video]",
                "-map", "[video]",
            ))
        else:
            command.extend(("-map", "0:V:0", "-vf", square))
        command.extend((
            "-map", "0:a:0?",
            "-t", str(settings.get("note")),
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-maxrate", "2M", "-bufsize", "4M",
            "-c:a", "aac", "-b:a", "96k", "-af", "apad", "-shortest",
            "-movflags", "+faststart",
        ))
    if input_options:
        command.extend(("-fs", str(MAX_TELEGRAM_PART_BYTES + 1)))
    command.extend(("-map_metadata", "-1", str(output)))
    subprocess.run(command, check=True, capture_output=True, timeout=300 if input_options else None)


def _download_post_ytdlp(url: str, directory: Path, *, music_only=False) -> DownloadedPost:
    directory.mkdir()

    def reject_live(info: dict, *, incomplete: bool = False) -> str | None:
        if music_only:
            _check_music_length(info)
        return "Трансляция ещё идёт" if info.get("is_live") else None

    oversized = False
    with _ydl_option_variants(url) as variants:
        for base_options in variants:
            for path in directory.iterdir():
                if path.is_file():
                    path.unlink()
            options = {
                **base_options,
                "outtmpl": str(directory / "%(autonumber)05d.%(ext)s"),
                "format": "bv*[vcodec^=avc1]+ba[ext=m4a]/b[vcodec^=avc1]/bv*+ba/b/bv/ba",
                "playlist_items": f"1:{MAX_POST_ATTACHMENTS}",
                "match_filter": reject_live,
                "max_filesize": settings.source_limit(),
            }
            info = None
            try:
                info = _extract_ydl(url, options, download=True, youtube_video=True)
            except yt_dlp.utils.DownloadError:
                if analytics.platform_for(url) == "youtube":
                    raise
                logging.info("yt-dlp не получил все вложения публикации")

            paths = []
            skipped = 0
            for path in sorted(directory.iterdir()):
                if not path.is_file() or not path.stem.isdigit() or path.suffix.lower() not in POST_EXTENSIONS:
                    continue
                size = path.stat().st_size
                if _source_video_too_large(size):
                    oversized = True
                    skipped += 1
                elif size:
                    paths.append(path)
            if paths:
                description = (info.get("description") or info.get("title")) if isinstance(info, dict) else None
                return DownloadedPost(
                    tuple(paths[:MAX_POST_ATTACHMENTS]),
                    description if isinstance(description, str) else None,
                    skipped,
                )
            if isinstance(info, dict) and _source_video_too_large(_to_int(info.get("filesize") or info.get("filesize_approx"))):
                oversized = True
    if oversized:
        raise VideoTooLargeError
    return DownloadedPost()


def _download_post(url: str, directory: Path, *, music_only=False) -> DownloadedPost:
    if is_threads_url(url):
        return download_threads_post(url, directory)

    parts = urlsplit(url)
    host = parts.hostname or ""
    video_domains = ("youtube.com", "youtu.be", "soundcloud.com", "vk.com", "vkvideo.ru")
    prefers_video = (
        any(host == domain or host.endswith("." + domain) for domain in video_domains)
        or parts.path.startswith(("/reel/", "/watch", "/i/spaces/"))
    )
    if prefers_video:
        post = _download_post_ytdlp(url, directory / "video", music_only=music_only)
        if post.files or analytics.platform_for(url) == "youtube":
            return post

    gallery = directory / "gallery"
    gallery.mkdir()
    post = download_gallery_post(url, gallery)
    if not prefers_video and not post.files and (not post.description or post.skipped):
        fallback = _download_post_ytdlp(url, directory / "video", music_only=music_only)
        if fallback.files:
            return fallback
    return post


def _first_post_audio(files: tuple[Path, ...]) -> Path | None:
    return next(
        (
            path for path in files
            if path.suffix.lower() in (VIDEO_EXTENSIONS | AUDIO_EXTENSIONS)
            and _probe_media(path).has_audio
        ),
        None,
    )


def _prepare_post_file(path: Path) -> tuple[str, Path]:
    suffix = path.suffix.lower()
    size = path.stat().st_size
    if suffix in PHOTO_EXTENSIONS:
        # Telegram accepts photos up to 10 MB. Normalize formats it cannot display.
        probe = _probe_media(path)
        if not probe.width or not probe.height:
            raise MediaPreparationError("Не удалось определить размеры изображения")
        if max(probe.width, probe.height) > 20 * min(probe.width, probe.height):
            if size <= MAX_POST_FILE_BYTES:
                return "document", path
            raise ConvertedMediaTooLargeError
        if (
            suffix in {".jpg", ".jpeg", ".png"}
            and size <= 9_000_000
            and probe.width + probe.height <= 10_000
        ):
            return "photo", path
        output = path.with_suffix(".telegram.jpg")
        subprocess.run(
            [
                FFMPEG_EXE, "-loglevel", "error", "-y", "-i", str(path),
                "-frames:v", "1", "-vf", "scale=w='min(iw,2000)':h='min(ih,2000)':"
                "force_original_aspect_ratio=decrease",
                str(output),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        return "photo", output
    if suffix == ".gif" and size <= MAX_POST_FILE_BYTES:
        return "animation", path
    if suffix in DOCUMENT_EXTENSIONS and size <= MAX_POST_FILE_BYTES:
        return "document", path
    if suffix in AUDIO_EXTENSIONS:
        if suffix in {".mp3", ".m4a"} and size <= MAX_POST_FILE_BYTES:
            return "audio", path
        output = path.with_suffix(".telegram.mp3")
        _convert_download(path, output, audio_only=True)
        if output.stat().st_size <= MAX_POST_FILE_BYTES:
            return "audio", output
    if suffix in VIDEO_EXTENSIONS:
        if _source_video_too_large(size):
            raise VideoTooLargeError
        probe = _probe_media(path)
        if not probe.has_video and probe.has_audio:
            output = path.with_suffix(".telegram.mp3")
            _convert_download(path, output, audio_only=True)
            if output.stat().st_size <= MAX_POST_FILE_BYTES:
                return "audio", output
        elif probe.has_video:
            shrink_for_cloud = not LOCAL_BOT_API_URL and size > MAX_POST_FILE_BYTES
            if _is_fast_h264_direct(path, probe) and not shrink_for_cloud:
                return "video", path
            output = path.with_suffix(".telegram.mp4")
            if shrink_for_cloud and (not probe.duration or probe.duration > 1800):
                raise ConvertedMediaTooLargeError
            command = [
                FFMPEG_EXE, "-loglevel", "error", "-y", "-i", str(path),
                "-map", "0:V:0", "-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k",
            ]
            if (
                not shrink_for_cloud
                and _is_h264(probe.video_codec)
                and probe.pixel_format == "yuv420p"
                and probe.sample_aspect_ratio in (None, "1:1")
                and not probe.rotation
            ):
                command.extend(("-c:v", "copy"))
            else:
                command.extend((
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-vf", "scale=w='min(iw,1920)':h='min(ih,1920)':"
                    "force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
                ))
                if shrink_for_cloud:
                    bitrate = max(100_000, int(MAX_POST_FILE_BYTES * 7 / probe.duration) - 128_000)
                    command.extend(("-b:v", str(bitrate), "-maxrate", str(bitrate), "-bufsize", str(2 * bitrate)))
            command.extend(("-movflags", "+faststart", str(output)))
            subprocess.run(command, check=True, capture_output=True, timeout=None if LOCAL_BOT_API_URL else 300)
            if LOCAL_BOT_API_URL or output.stat().st_size <= MAX_POST_FILE_BYTES:
                return "video", output
    raise MediaPreparationError("Вложение не удалось подготовить для Telegram")


def _segment_time_seconds(size: int, duration: float | None) -> int:
    if duration is None or duration <= 0:
        return 30
    return max(1, int(duration * MAX_TELEGRAM_PART_BYTES / size * 0.97))


def _next_segment_time_seconds(part_seconds: int, largest_size: int) -> int:
    """Reduce the target duration in proportion to the largest part."""
    if part_seconds <= 1:
        return 1
    if largest_size <= 0:
        return max(1, part_seconds // 2)
    estimate = int(part_seconds * MAX_TELEGRAM_PART_BYTES / largest_size * 0.95)
    return min(part_seconds - 1, max(1, estimate))


def _split_video(
    video_path: Path,
    duration: float | None,
    *,
    part_root: Path | None = None,
) -> VideoSplitOutcome:
    size = video_path.stat().st_size
    if _source_video_too_large(size):
        raise VideoTooLargeError
    if size <= MAX_TELEGRAM_PART_BYTES:
        return VideoSplitOutcome([video_path], None, 0)

    part_dir = Path(tempfile.mkdtemp(dir=part_root or VIDEO_DIR, prefix=f"{video_path.stem}_parts_"))
    part_seconds = _segment_time_seconds(size, duration)
    suffix = video_path.suffix
    attempt = 0
    try:
        for attempt in range(1, 7):
            for part in part_dir.iterdir():
                part.unlink()
            output = part_dir / f"part_%03d{suffix}"
            command = [
                FFMPEG_EXE, "-loglevel", "error", "-y", "-i", str(video_path),
                "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
                "-f", "segment", "-segment_time", str(part_seconds),
                "-reset_timestamps", "1",
            ]
            if suffix.lower() == ".mp4":
                command.extend((
                    "-segment_format", "mp4",
                    "-segment_format_options", "movflags=+faststart",
                ))
            command.append(str(output))
            subprocess.run(command, check=True, capture_output=True)
            parts = sorted(part_dir.glob(f"part_*{suffix}"), key=lambda path: int(path.stem.removeprefix("part_")))
            largest_size = max((part.stat().st_size for part in parts), default=0)
            if parts and largest_size <= MAX_TELEGRAM_PART_BYTES:
                return VideoSplitOutcome(parts, part_dir, attempt)
            logging.info(
                "Разбиение видео: file=%s attempt=%s segment_seconds=%s largest_bytes=%s limit_bytes=%s",
                video_path.name, attempt, part_seconds, largest_size, MAX_TELEGRAM_PART_BYTES,
            )
            part_seconds = _next_segment_time_seconds(part_seconds, largest_size)
    except Exception as error:
        shutil.rmtree(part_dir, ignore_errors=True)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            logging.warning("FFmpeg не смог разделить видео: %s", error.stderr.decode("utf-8", "replace")[:2000])
        if isinstance(error, VideoSplitError):
            raise
        raise VideoSplitError(attempts=attempt) from error

    shutil.rmtree(part_dir, ignore_errors=True)
    raise VideoSplitError(attempts=attempt)


def _prepare_post_attachment(path: Path, work_dir: Path) -> list[tuple[str, Path]]:
    kind, prepared = _prepare_post_file(path)
    if LOCAL_BOT_API_URL and kind == "video":
        size = prepared.stat().st_size
        if _source_video_too_large(size):
            raise VideoTooLargeError
        if size > MAX_TELEGRAM_PART_BYTES:
            split = _split_video(prepared, _probe_duration(prepared), part_root=work_dir)
            return [(kind, part) for part in split.parts]
    return [(kind, prepared)]


async def _show_download_error(
    bot: Bot,
    chat_id: str,
    inline_message_id: str | None,
    placeholder_message_id: int | None,
) -> None:
    telemetry.fail("delivery")
    text = DOWNLOAD_ERROR
    if inline_message_id:
        try:
            await bot.edit_message_caption(
                inline_message_id=inline_message_id,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            try:
                await bot.edit_message_text(
                    inline_message_id=inline_message_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
                return
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
    if placeholder_message_id:
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=placeholder_message_id,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


def music_button_markup(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🎵 Распознать музыку",
            callback_data=f"{MUSIC_JOB_PREFIX}{token}",
        )
    ]])


def _music_result_markup(token: str, page: int, pages: int) -> InlineKeyboardMarkup | None:
    buttons: list[InlineKeyboardButton] = []
    if page:
        buttons.append(InlineKeyboardButton(
            text="◀️", callback_data=f"{MUSIC_PAGE_PREFIX}{token}:{page - 1}"
        ))
    if page + 1 < pages:
        buttons.append(InlineKeyboardButton(
            text="▶️", callback_data=f"{MUSIC_PAGE_PREFIX}{token}:{page + 1}"
        ))
    return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None


def _upload_options() -> dict[str, int]:
    return {"request_timeout": LOCAL_UPLOAD_TIMEOUT_SECONDS} if LOCAL_BOT_API_URL else {}


async def _upload_to_storage(
    bot: Bot,
    video_path: Path,
    width: int | None,
    height: int | None,
) -> tuple[str | None, int | None]:
    if not STORAGE_CHAT_ID:
        return None, None
    try:
        storage_msg = await bot.send_video(
            chat_id=STORAGE_CHAT_ID,
            video=FSInputFile(str(video_path)),
            width=width,
            height=height,
            supports_streaming=True,
            **_upload_options(),
        )
    except (TelegramBadRequest, TelegramForbiddenError) as error:
        logging.warning("Не удалось отправить в Storage-канал: %s", error)
        return None, None
    if not storage_msg.video:
        return None, None
    logging.info("Storage: message_id=%s", storage_msg.message_id)
    return storage_msg.video.file_id, storage_msg.message_id


async def _cleanup_storage_messages(
    bot: Bot,
    message_ids: Sequence[int],
) -> None:
    if not STORAGE_CHAT_ID:
        return
    for message_id in message_ids:
        try:
            await bot.delete_message(
                chat_id=STORAGE_CHAT_ID,
                message_id=message_id,
            )
        except Exception:
            logging.info(
                "Не удалось удалить незакешированное Storage-сообщение %s",
                message_id,
                exc_info=True,
            )


async def _deliver_video(
    bot: Bot,
    chat_id: str,
    inline_message_id: str | None,
    file_id: str | None,
    video_path: Path | None,
    width: int | None = None,
    height: int | None = None,
    description: str | None = None,
    source_url: str | None = None,
    likes: int | None = None,
    reply_to_message_id: int | None = None,
    placeholder_message_id: int | None = None,
    has_spoiler: bool = False,
    without_description: bool = False,
    music_deep_link: str | None = None,
    wait_for_placeholder: bool = True,
) -> str | None:
    """Отправляет видео пользователю, возвращает file_id для кеша (или None)."""
    # Inline-режим: редактируем сообщение через file_id из Storage
    if inline_message_id:
        if not file_id:
            # Без file_id в inline-режиме залить файл нельзя — меняем
            # плейсхолдер на ошибку, иначе он висит вечно.
            logging.warning("inline_message_id есть, но file_id отсутствует — пропускаем")
            await _show_download_error(bot, chat_id, inline_message_id, None)
            return None
        # Источник и лайки остаются в подписи видео.
        ready_at = _inline_placeholder_ready_at.pop(inline_message_id, 0)
        if wait_for_placeholder:
            await asyncio.sleep(max(0, ready_at - asyncio.get_running_loop().time()))
        try:
            await bot.edit_message_media(
                inline_message_id=inline_message_id,
                media=InputMediaVideo(
                    media=file_id,
                    supports_streaming=True,
                    caption=(
                        None
                        if without_description
                        else build_caption(
                            description,
                            source_url,
                            with_source=True,
                            likes=likes,
                            has_spoiler=has_spoiler,
                            music_deep_link=music_deep_link,
                        )
                    ),
                    parse_mode=ParseMode.HTML,
                    has_spoiler=has_spoiler,
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            )
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            logging.warning("edit_message_media failed: %s", e)
            raise
        return file_id

    # Обычный режим: send_video в чат. Источник — кликабельным текстом в подписи.
    caption = (
        None
        if without_description
        else build_caption(
            description,
            source_url,
            with_source=True,
            likes=likes,
            has_spoiler=has_spoiler,
            music_deep_link=music_deep_link,
        )
    )
    if placeholder_message_id:
        ready_at = _placeholder_ready_at.get((chat_id, placeholder_message_id), 0)
        await asyncio.sleep(max(0, ready_at - asyncio.get_running_loop().time()))
        if not file_id and not video_path:
            return None
        media = file_id or FSInputFile(str(video_path))
        msg = await bot.edit_message_media(
            chat_id=chat_id,
            message_id=placeholder_message_id,
            media=InputMediaVideo(
                media=media,
                width=width,
                height=height,
                supports_streaming=True,
                caption=caption,
                parse_mode=ParseMode.HTML,
                has_spoiler=has_spoiler,
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            **({} if file_id else _upload_options()),
        )
        if file_id:
            return file_id
        if msg.video:
            return msg.video.file_id
        return None

    if file_id:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=reply_to_message_id,
            allow_sending_without_reply=True,
            has_spoiler=has_spoiler,
            supports_streaming=True,
        )
        return file_id

    if video_path:
        msg = await bot.send_video(
            chat_id=chat_id,
            video=FSInputFile(str(video_path)),
            width=width,
            height=height,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=reply_to_message_id,
            allow_sending_without_reply=True,
            has_spoiler=has_spoiler,
            supports_streaming=True,
            **_upload_options(),
        )
        if msg.video:
            return msg.video.file_id

    return None


def _part_description(
    number: int,
    total: int,
    description: str | None,
) -> str:
    part_description = f"Часть {number}/{total}"
    if number == 1 and description:
        return f"{part_description}\n\n{description}"
    return part_description


def _part_caption(
    *,
    number: int,
    total: int,
    description: str | None,
    source_url: str | None,
    likes: int | None,
    has_spoiler: bool,
    without_description: bool,
    music_deep_link: str | None,
) -> str | None:
    if without_description:
        return None
    return build_caption(
        _part_description(number, total, description),
        source_url if number == 1 else None,
        with_source=True,
        likes=likes if number == 1 else None,
        has_spoiler=has_spoiler,
        music_deep_link=music_deep_link if number == 1 else None,
    )


def _media_batch_bounds(
    files: Sequence[Path | str],
    *,
    start: int = 0,
    max_items: int = MAX_MEDIA_GROUP_PARTS,
) -> Iterator[tuple[int, int]]:
    batch_bytes = 0
    for index in range(start, len(files)):
        file = files[index]
        size = file.stat().st_size if LOCAL_BOT_API_URL and isinstance(file, Path) else 0
        if index > start and (index - start >= max_items or batch_bytes + size > MAX_TELEGRAM_PART_BYTES):
            yield start, index
            start = index
            batch_bytes = 0
        batch_bytes += size
    if start < len(files):
        yield start, len(files)


async def _deliver_video_parts(
    bot: Bot,
    *,
    chat_id: str,
    parts: Sequence[Path | str],
    width: int | None,
    height: int | None,
    description: str | None,
    source_url: str | None,
    likes: int | None,
    reply_to_message_id: int | None,
    placeholder_message_id: int | None,
    has_spoiler: bool,
    without_description: bool,
    music_deep_link: str | None,
) -> tuple[str, ...] | None:
    """Отправляет части альбомами; возвращает file_id всех частей для кеша (или None)."""
    total = len(parts)
    if total == 0:
        return None

    # С плейсхолдером первая часть заменяет его (сохраняя ответ на исходное
    # сообщение в группе), остальные идут альбомами ответом на неё.
    if placeholder_message_id:
        batch_bounds = [(0, 1), *_media_batch_bounds(parts, start=1)]
        tail_reply_to: int | None = placeholder_message_id
    else:
        batch_bounds = list(_media_batch_bounds(parts))
        tail_reply_to = None

    file_ids: list[str | None] = []
    for batch_start, batch_end in batch_bounds:
        batch = parts[batch_start:batch_end]
        try:
            file_ids.extend(await _deliver_video_parts_batch(
                bot,
                chat_id=chat_id,
                batch=batch,
                first_number=batch_start + 1,
                total=total,
                width=width,
                height=height,
                description=description,
                source_url=source_url,
                likes=likes,
                reply_to_message_id=reply_to_message_id if batch_start == 0 else tail_reply_to,
                placeholder_message_id=placeholder_message_id if batch_start == 0 else None,
                has_spoiler=has_spoiler,
                without_description=without_description,
                music_deep_link=music_deep_link,
            ))
        except Exception as error:
            if batch_start == 0:
                raise
            # Часть видео уже в чате вместо плейсхолдера — сообщаем вызывающему коду.
            raise PartialVideoDeliveryError(batch_start, total) from error

    if any(file_id is None for file_id in file_ids):
        return None
    return tuple(file_id for file_id in file_ids if file_id is not None)


async def _deliver_video_parts_batch(
    bot: Bot,
    *,
    chat_id: str,
    batch: Sequence[Path | str],
    first_number: int,
    total: int,
    width: int | None,
    height: int | None,
    description: str | None,
    source_url: str | None,
    likes: int | None,
    reply_to_message_id: int | None,
    placeholder_message_id: int | None,
    has_spoiler: bool,
    without_description: bool,
    music_deep_link: str | None,
) -> list[str | None]:
    if len(batch) == 1:
        part = batch[0]
        for attempt in range(2):
            try:
                return [await _deliver_video(
                    bot,
                    chat_id,
                    None,
                    file_id=None if isinstance(part, Path) else part,
                    video_path=part if isinstance(part, Path) else None,
                    width=width,
                    height=height,
                    description=_part_description(first_number, total, description),
                    source_url=source_url if first_number == 1 else None,
                    likes=likes if first_number == 1 else None,
                    reply_to_message_id=reply_to_message_id,
                    placeholder_message_id=placeholder_message_id,
                    has_spoiler=has_spoiler,
                    without_description=without_description,
                    music_deep_link=music_deep_link if first_number == 1 else None,
                    wait_for_placeholder=True,
                )]
            except TelegramRetryAfter as error:
                if attempt:
                    raise
                await asyncio.sleep(error.retry_after)

    media: list[InputMediaVideo] = []
    for offset, part in enumerate(batch):
        number = first_number + offset
        media.append(
            InputMediaVideo(
                media=FSInputFile(str(part)) if isinstance(part, Path) else part,
                width=width,
                height=height,
                supports_streaming=True,
                caption=_part_caption(
                    number=number,
                    total=total,
                    description=description,
                    source_url=source_url,
                    likes=likes,
                    has_spoiler=has_spoiler,
                    without_description=without_description,
                    music_deep_link=music_deep_link,
                ),
                parse_mode=ParseMode.HTML,
                has_spoiler=has_spoiler,
            )
        )

    messages: Sequence[object] = ()
    for attempt in range(2):
        try:
            messages = await bot.send_media_group(
                chat_id=chat_id,
                media=media,
                reply_to_message_id=reply_to_message_id,
                allow_sending_without_reply=True,
                request_timeout=(
                    LOCAL_UPLOAD_TIMEOUT_SECONDS
                    if LOCAL_BOT_API_URL and any(isinstance(part, Path) for part in batch)
                    else MEDIA_GROUP_TIMEOUT_PER_PART_SECONDS * len(batch)
                ),
            )
            break
        except TelegramRetryAfter as error:
            if attempt:
                raise
            await asyncio.sleep(error.retry_after)

    sent_file_ids: list[str | None] = []
    for message in messages or ():
        video = getattr(message, "video", None)
        sent_file_ids.append(getattr(video, "file_id", None) if video else None)
    if len(sent_file_ids) != len(batch):
        return [None] * len(batch)
    return sent_file_ids


async def deliver_cached_video(
    bot: Bot,
    cached: CachedVideo,
    *,
    chat_id: str,
    fallback_source_url: str,
    inline_message_id: str | None = None,
    reply_to_message_id: int | None = None,
    placeholder_message_id: int | None = None,
    has_spoiler: bool = False,
    without_description: bool = False,
    music_deep_link: str | None = None,
    wait_for_placeholder: bool = False,
) -> None:
    """Доставляет сохранённое Telegram-видео без локального файла и плейсхолдера."""
    file_ids = cached.file_ids
    if cached.is_multipart and inline_message_id:
        identity = (
            media_identity_from_cache_key(cached.cache_key)
            or cache_media_identity(cached.source_url or fallback_source_url)
        )
        if identity is None:
            raise MediaPreparationError("Не удалось определить cached media identity")
        share_link = await create_video_share_link(bot, identity)
        if share_link is None:
            raise MediaPreparationError("Не удалось подготовить ссылку на cached media")
        await _publish_inline_video_preview(
            bot,
            inline_message_id,
            file_id=file_ids[0],
            width=None,
            height=None,
            description=cached.description,
            source_url=cached.source_url or fallback_source_url,
            likes=cached.likes,
            has_spoiler=has_spoiler,
            without_description=without_description,
            share_link=share_link,
        )
        return

    if cached.is_multipart:
        await _deliver_video_parts(
            bot,
            chat_id=chat_id,
            parts=file_ids,
            width=None,
            height=None,
            description=cached.description,
            source_url=cached.source_url or fallback_source_url,
            likes=cached.likes,
            reply_to_message_id=reply_to_message_id,
            placeholder_message_id=placeholder_message_id,
            has_spoiler=has_spoiler,
            without_description=without_description,
            music_deep_link=music_deep_link,
        )
        return

    await _deliver_video(
        bot,
        chat_id,
        inline_message_id,
        file_id=cached.file_id,
        video_path=None,
        description=cached.description,
        source_url=cached.source_url or fallback_source_url,
        likes=cached.likes,
        reply_to_message_id=reply_to_message_id,
        placeholder_message_id=placeholder_message_id,
        has_spoiler=has_spoiler,
        without_description=without_description,
        music_deep_link=music_deep_link,
        wait_for_placeholder=wait_for_placeholder,
    )


async def try_deliver_cached_video(
    bot: Bot,
    session: AsyncSession,
    canonical_url: str,
    *,
    chat_id: str,
    inline_message_id: str | None = None,
    reply_to_message_id: int | None = None,
    has_spoiler: bool = False,
    without_description: bool = False,
) -> bool:
    """Пытается отправить кеш; False оставляет вызывающему обычный путь очереди."""
    try:
        cached = await find_cached_video(session, canonical_url)
    except Exception:
        logging.exception("Cache lookup failed: url=%s", canonical_url)
        await session.rollback()
        return False
    if cached is None:
        await session.rollback()
        return False

    await session.rollback()
    music_deep_link: str | None = None
    is_multipart_inline = bool(inline_message_id and cached.is_multipart)
    if can_attach_music_link(without_description) and not is_multipart_inline:
        _, music_deep_link = await prepare_music_caption_link(
            bot,
            cached.source_url or canonical_url,
            None,
        )
    entry = "inline" if inline_message_id else "group" if str(chat_id).startswith("-") else "private"
    mode = "_".join(k for k, v in (("no_description", without_description), ("spoiler", has_spoiler)) if v)
    async with telemetry.track(canonical_url, entry, mode or "video"):
        try:
            await deliver_cached_video(
                bot,
                cached,
                chat_id=chat_id,
                fallback_source_url=canonical_url,
                inline_message_id=inline_message_id,
                reply_to_message_id=reply_to_message_id,
                has_spoiler=has_spoiler,
                without_description=without_description,
                music_deep_link=music_deep_link,
            )
            telemetry.delivered("video", cached=True)
            return True
        except TelegramBadRequest as error:
            if not is_invalid_cached_file_id_error(error):
                telemetry.fail('delivery')
                raise
            await invalidate_cached_video(session, cached.cache_key)
            return False
        except MediaPreparationError as error:
            if not is_multipart_inline:
                telemetry.fail('delivery')
                raise
            # Ссылку на полное видео подготовить не удалось (например, getMe недоступен) —
            # пусть очередь попробует ещё раз вместо мгновенной ошибки.
            logging.warning("Cached multipart inline delivery deferred to queue: %s", error)
            return False
        except PartialVideoDeliveryError as error:
            telemetry.fail("partial")
            if _is_invalid_file_id_cause(error):
                await invalidate_cached_video(session, cached.cache_key)
            await _show_download_error(bot, chat_id, None, None)
            return True
        except Exception:
            telemetry.fail("delivery")
            raise


def _is_invalid_file_id_cause(error: BaseException) -> bool:
    cause = error.__cause__
    return isinstance(cause, TelegramBadRequest) and is_invalid_cached_file_id_error(cause)


def _remove_download_files(filename: str) -> None:
    for path in VIDEO_DIR.glob(f"{filename}.*"):
        if path.is_file():
            path.unlink(missing_ok=True)
    for path in VIDEO_DIR.glob(f"{filename}_parts_*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


def can_offer_music(without_description: bool, _inline_message_id: str | None) -> bool:
    """Legacy status-card eligibility; inline videos never get an extra message."""
    return not without_description and _inline_message_id is None


def can_attach_music_link(without_description: bool) -> bool:
    """Caption deep-links work for every captioned video, including inline mode."""
    return settings.get("music") and not without_description


def _format_music_timestamp(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _add_music_track(tracks: list[MusicTrack], start: int, response: object) -> None:
    """Keep only adjacent duplicates; a track returning later remains useful."""
    if not isinstance(response, dict):
        return
    track = response.get("track")
    if not isinstance(track, dict):
        return

    title = public_description(str(track.get("title") or ""))
    artist = public_description(str(track.get("subtitle") or ""))
    if not title:
        return
    if not artist:
        artist = "Неизвестный исполнитель"

    if tracks and (
        tracks[-1][1].casefold(), tracks[-1][2].casefold()
    ) == (artist.casefold(), title.casefold()):
        return
    tracks.append((start, artist, title))


def _format_music_tracks(tracks: list[MusicTrack]) -> str | None:
    if not tracks:
        return None
    lines = ["🎵 Найденные треки:"]
    lines.extend(
        f"• {_format_music_timestamp(start)} — {html.quote(artist)} — {html.quote(title)}"
        for start, artist, title in tracks
    )
    return "\n".join(lines)


def _telegram_text_length(text: str) -> int:
    """Telegram measures text limits in UTF-16 code units, not Python characters."""
    return len(text.encode("utf-16-le")) // 2


def _truncate_telegram_text(text: str, limit: int) -> str:
    if _telegram_text_length(text) <= limit:
        return text

    result: list[str] = []
    used = 0
    for character in text:
        character_length = 2 if ord(character) > 0xFFFF else 1
        if used + character_length > limit - 1:
            break
        result.append(character)
        used += character_length
    return "".join(result) + "…"


def _music_message_parts(text: str, suffix: str | None = None) -> list[str]:
    """Split a long result at line boundaries while repeating its heading."""
    suffix_text = f"\n\n{suffix}" if suffix else ""
    message_limit = MUSIC_MESSAGE_LIMIT - _telegram_text_length(suffix_text)
    heading, *lines = text.splitlines()
    parts: list[str] = []
    current = [heading]
    heading_length = _telegram_text_length(heading)
    current_length = heading_length
    for line in lines:
        line = _truncate_telegram_text(
            line,
            message_limit - heading_length - 1,
        )
        added_length = _telegram_text_length(line) + 1
        if len(current) > 1 and current_length + added_length > message_limit:
            parts.append("\n".join(current) + suffix_text)
            current = [heading, line]
            current_length = heading_length + added_length
        else:
            current.append(line)
            current_length += added_length
    parts.append("\n".join(current) + suffix_text)
    return parts


def _music_status_text(text: str, source_url: str | None) -> str:
    source = source_link(source_url) if source_url else ""
    return f"{text}\n\n{source}" if source else text


def _probe_duration(video_path: Path) -> float | None:
    return _probe_media(video_path).duration


async def run_media_work(function, *args, **kwargs):
    """Keep the working directory alive until the FFmpeg thread has stopped."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _recognize_music_tracks(
    video_path: Path,
    duration: float | None,
    metrics: JobStageMetrics | None = None,
    *,
    input_options: tuple[str, ...] = (),
    clip: clips.Clip | None = None,
) -> str | None:
    """Keep the original text / no match / service failure delivery contract."""
    try:
        if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
            with _job_stage(metrics, "prepare"):
                duration = (await run_media_work(_probe_media, video_path, input_options)).duration
        if not duration or not math.isfinite(duration) or duration <= 0:
            telemetry.music_error("format")
            return None
        if clip and clip.end > duration:
            return clips.OUTSIDE
        if not clip and duration > music.MAX_SECONDS:
            return music.TOO_LONG
        result = await music.scan(
            FFMPEG_EXE, video_path, input_options, lambda name: _job_stage(metrics, name), clip,
        )
    except music.TooLong:
        return music.TOO_LONG
    except Exception as error:
        logging.warning("Music recognition failed (%s)", type(error).__name__)
        telemetry.music_error("conversion" if isinstance(error, OSError) else "recognition")
        return None

    if metrics is not None:
        metrics.music_errors = result.errors.total()
    for reason, count in result.errors.items():
        telemetry.music_error(reason, count)
    if result.misses:
        telemetry.delivered("music_miss", count=result.misses)
    tracks: list[MusicTrack] = []
    for start, response in sorted(result.hits, key=lambda hit: hit[0]):
        _add_music_track(tracks, start + (clip.start if clip else 0), response)
    text = _format_music_tracks(tracks)
    if not text and result.unreliable_miss:
        return None
    return text or ""


async def update_music_request_message(
    bot: Bot,
    request: MusicRequest | MusicRequestSnapshot,
    text: str,
    retry: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
    include_source: bool = True,
) -> None:
    """Update the requested music card instead of sending an unsolicited message."""
    markup = music_button_markup(request.token) if retry else reply_markup
    if include_source:
        text = _music_status_text(text, request.tiktok_link)
    try:
        if request.inline_message_id:
            await bot.edit_message_text(
                inline_message_id=request.inline_message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        elif request.status_message_id:
            await bot.edit_message_text(
                chat_id=request.chat_id,
                message_id=request.status_message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
    except Exception as error:
        logging.warning("Не удалось обновить карточку распознавания: %s", error)


def _music_result_parts(tracks: str | None, url: str | None = None) -> list[str]:
    source = source_link(url) if url else ""
    suffix = f"{source}\n\n{clips.RESULT_HINT}" if source else clips.RESULT_HINT
    return _music_message_parts(tracks or "🎵 Музыка не найдена.", suffix)


async def show_music_request_page(
    bot: Bot,
    request: MusicRequest | MusicRequestSnapshot,
    page: int,
) -> None:
    """Show one inline page so a long result remains fully accessible."""
    parts = _music_result_parts(request.music_tracks, request.tiktok_link)
    page = min(max(page, 0), len(parts) - 1)
    markup = _music_result_markup(request.token, page, len(parts))
    username = await _get_music_bot_username(bot)
    if username:
        markup = clips.markup(url=f"https://t.me/{username}?start=clip_{request.token}", navigation=markup)
    await update_music_request_message(
        bot,
        request,
        parts[page],
        include_source=False,
        reply_markup=markup,
    )


async def show_music_request_result(
    bot: Bot,
    request: MusicRequest | MusicRequestSnapshot,
    music_tracks: str | None,
) -> None:
    if request.inline_message_id:
        await show_music_request_page(bot, request, 0)
        return

    parts = _music_result_parts(music_tracks, request.tiktok_link)
    source = clips.Source(url=request.tiktok_link, format_id=request.format_id)
    if request.status_message_id:
        clips.register(int(request.user_id), int(request.chat_id), request.status_message_id, source)
    await update_music_request_message(bot, request, parts[0], include_source=False, reply_markup=clips.markup())
    for part in parts[1:]:
        try:
            sent = await bot.send_message(request.chat_id, part, parse_mode=ParseMode.HTML, reply_markup=clips.markup())
            clips.bind(int(request.user_id), sent, source)
        except Exception as error:
            logging.warning("Не удалось отправить продолжение списка треков: %s", error)
            return


async def _recognize_music_from_source(
    tiktok_link: str,
    filename: str,
    format_id: str | None,
    *,
    metrics: JobStageMetrics | None = None,
    clip: clips.Clip | None = None,
) -> str | None:
    """Download only after a button press, then clean the temporary source file."""
    if uses_post_downloader(tiktok_link):
        try:
            with tempfile.TemporaryDirectory(dir=VIDEO_DIR, prefix=f"{filename}_parts_") as folder:
                with _job_stage(metrics, "download"):
                    post = await run_media_work(_download_post, tiktok_link, Path(folder), music_only=clip is None)
                    audio = await run_media_work(_first_post_audio, post.files)
                return await _recognize_music_tracks(audio, None, metrics, clip=clip) if audio else None
        except music.TooLong:
            return music.TOO_LONG
        except Exception as error:
            logging.info("Не удалось скачать публикацию для распознавания музыки: %s", error)
            return None
    outtmpl = str(VIDEO_DIR / f"{filename}.%(ext)s")  # cspell:disable-line
    slideshow_path = VIDEO_DIR / f"{filename}.mp4"
    try:
        with _job_stage(metrics, "download"):
            _, _, _, _, duration = await run_media_work(
                _download_media,
                tiktok_link,
                outtmpl,
                slideshow_path,
                format_id,
                metrics,
                music_only=clip is None,
            )
        matches = [
            path for path in VIDEO_DIR.glob(f"{filename}.*")
            if path.suffix.lower() in _VIDEO_EXTENSIONS
        ]
        if not matches:
            return None
        return await _recognize_music_tracks(matches[0], duration, metrics, clip=clip)
    except music.TooLong:
        return music.TOO_LONG
    except Exception as error:
        logging.info("Не удалось скачать ролик для распознавания музыки: %s", error)
        return None
    finally:
        _remove_download_files(filename)


def _music_request_snapshot(request: MusicRequest) -> MusicRequestSnapshot:
    return MusicRequestSnapshot(
        token=request.token,
        user_id=request.user_id,
        chat_id=request.chat_id,
        status_message_id=request.status_message_id,
        inline_message_id=request.inline_message_id,
        tiktok_link=request.tiktok_link,
        format_id=request.format_id,
        state=request.state,
        music_tracks=request.music_tracks,
    )



async def scrub_finished_music_requests() -> None:
    """Remove identity from historical finished and retryable requests at startup.

    Queued jobs retain routing until finalization. Unclaimed deep links remain usable.
    Old completed buttons expire across restarts because their context is in memory only.
    """
    async with SessionLocal() as session:
        await session.execute(
            update(MusicRequest)
            .where(MusicRequest.state == "ready", or_(MusicRequest.user_id != "", MusicRequest.chat_id != "", MusicRequest.status_message_id.is_not(None), MusicRequest.inline_message_id.is_not(None)))
            .values(state="expired", user_id="", chat_id="", status_message_id=None, inline_message_id=None)
        )
        await session.execute(
            update(MusicRequest)
            .where(MusicRequest.state == "done")
            .values(user_id="", chat_id="", status_message_id=None, inline_message_id=None)
        )
        await session.commit()

async def _load_music_request(token: str) -> MusicRequestSnapshot | None:
    async with SessionLocal() as session:
        request = await session.get(MusicRequest, token)
        if request is None:
            return None
        return _music_request_snapshot(request)


async def _retry_finalization_transaction(
    job_id: int,
    operation_name: str,
    operation: Callable[[AsyncSession], Awaitable[_FinalizationResult]],
) -> _FinalizationResult:
    """Retry only a completed job's short DB transaction, with capped backoff."""
    failures = 0
    delay = FINALIZATION_RETRY_INITIAL_SECONDS
    while True:
        try:
            async with SessionLocal() as session:
                try:
                    return await operation(session)
                except Exception:
                    try:
                        await session.rollback()
                    except Exception:
                        logging.exception(
                            "Не удалось откатить DB finalization: operation=%s job_id=%s",
                            operation_name,
                            job_id,
                        )
                    raise
        except Exception:
            failures += 1
            logging.exception(
                "DB finalization retry: operation=%s job_id=%s attempt=%s delay=%.2f",
                operation_name,
                job_id,
                failures,
                delay,
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, FINALIZATION_RETRY_MAX_SECONDS)


async def _finish_music_job(
    job_id: int,
    token: str,
    music_tracks: str | None,
    retry: bool,
) -> MusicRequestSnapshot | None:
    async def finish(session: AsyncSession) -> MusicRequestSnapshot | None:
        request = await session.get(MusicRequest, token)
        item = await session.get(DownloadQueue, job_id)
        if request is not None:
            request.state = "ready" if retry else "done"
            if not retry:
                request.music_tracks = music_tracks or ""
        snapshot = _music_request_snapshot(request) if request is not None else None
        if request is not None:
            if retry:
                request.format_id = "music-retry:" + (request.format_id or "")
            request.user_id = ""
            request.chat_id = ""
            request.status_message_id = None
            request.inline_message_id = None
        if item is not None:
            await session.delete(item)
        await session.commit()
        if snapshot is not None:
            music_context.put(snapshot)
        return snapshot

    return await _retry_finalization_transaction(job_id, "finish_music", finish)


async def _offer_music_clip(bot: Bot, request: MusicRequestSnapshot, notice: str) -> None:
    if request.inline_message_id:
        username = await _get_music_bot_username(bot)
        markup = None
        if username:
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="🎵 Выбрать отрывок", url=f"https://t.me/{username}?start=clip_{request.token}",
            )]])
        await update_music_request_message(
            bot, request, "🎵 Запись длиннее 7 минут. Выберите отрывок в личном чате с ботом.",
            reply_markup=markup,
        )
        return
    if request.status_message_id:
        clips.register(int(request.user_id), int(request.chat_id), request.status_message_id,
                       clips.Source(url=request.tiktok_link, format_id=request.format_id))
    await update_music_request_message(bot, request, notice)


async def enqueue_music_clip(session: AsyncSession, user_id: int, status, source: clips.Source,
                             clip: clips.Clip) -> bool:
    token = uuid.uuid4().hex
    chat_id = str(status.chat.id)
    session.add(MusicRequest(
        token=token, user_id=str(user_id), chat_id=chat_id, status_message_id=status.message_id,
        tiktok_link=source.url, format_id=source.format_id, state="queued",
    ))
    item = DownloadQueue(
        chat_id=chat_id, filename=f"music_{uuid.uuid4().hex}", tiktok_link=source.url,
        format_id=source.format_id, inline_message_id=f"{MUSIC_JOB_PREFIX}{token}:{clip.start}:{clip.end}",
    )
    if await enqueue_download(session, item, str(user_id)):
        return True
    await session.rollback()
    return False


async def _process_music_job(
    bot: Bot,
    job: QueueJob,
    token: str,
) -> None:
    """Run one requested recognition without retaining an ORM session."""
    metrics = JobStageMetrics(job_id=job.id)
    queue_wait_ms = _queue_wait_ms(job.enqueued_at)
    request: MusicRequestSnapshot | None = None
    music_tracks: str | None = None
    retry = False
    try:
        try:
            request = await _load_music_request(token)
            if request is None or request.state != "queued":
                await _discard_job(job.id)
                return

            if request.inline_message_id and analytics.platform_for(request.tiktok_link) == "youtube":
                await _finish_music_job(job.id, token, None, retry=False)
                return
            clip = job.music_clip
            key = music.cache_key(request.tiktok_link, request.format_id, clip)
            music_tracks = music.lookup(key)
            if music_tracks is None:
                music_tracks = await _recognize_music_from_source(
                    request.tiktok_link, job.filename, request.format_id, metrics=metrics, clip=clip,
                )
                if not metrics.music_errors:
                    music.remember(key, music_tracks)
            else:
                telemetry.delivered("music_cache")
            retry = music_tracks is None
            result_text = music.FAILED

            request = await _finish_music_job(
                job.id,
                token,
                music_tracks,
                retry,
            )
            if request is None:
                return
        except Exception:
            logging.exception("Ошибка распознавания музыки: job_id=%s", job.id)
            request = await _finish_music_job(job.id, token, None, retry=True)
            result_text = DOWNLOAD_ERROR
            music_tracks = None
            retry = True

        if request is None:
            return
        with metrics.stage("delivery"):
            if music_tracks in clips.NOTICES:
                await _offer_music_clip(bot, request, music_tracks)
                return
            telemetry.delivered("recognition")
            if music_tracks:
                telemetry.delivered("match")
            if retry:
                await update_music_request_message(bot, request, result_text, include_source=False)
            else:
                await show_music_request_result(bot, request, music_tracks)
    finally:
        metrics.log_summary(
            cache_status="not_applicable",
            ffmpeg_bypassed=None,
            queue_wait_ms=queue_wait_ms,
        )


async def _get_music_bot_username(bot: Bot) -> str | None:
    configured = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if configured:
        return configured

    global _music_bot_username_cache
    if _music_bot_username_cache:
        return _music_bot_username_cache
    async with _music_bot_username_lock:
        if _music_bot_username_cache:
            return _music_bot_username_cache
        try:
            me = await bot.get_me()
        except Exception as error:
            logging.warning("Не удалось получить username бота для deep-link: %s", error)
            return None
        if not me.username:
            logging.warning("У бота нет username, deep-link распознавания недоступен")
            return None
        _music_bot_username_cache = me.username
        return _music_bot_username_cache


def _video_start_payload(identity: MediaIdentity) -> str | None:
    payload = f"{VIDEO_START_PREFIX}{identity.provider.value}_{identity.media_id}"
    if len(payload) > TELEGRAM_START_PAYLOAD_LIMIT:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]+", payload) is None:
        return None
    return payload


async def create_video_share_link(
    bot: Bot,
    identity: MediaIdentity,
) -> str | None:
    payload = _video_start_payload(identity)
    if payload is None:
        logging.warning("Video share payload exceeds Telegram limit: %s", identity)
        return None
    username = await _get_music_bot_username(bot)
    if not username:
        return None
    return f"https://t.me/{username}?start={payload}"


def _inline_large_video_caption(
    *,
    description: str | None,
    source_url: str | None,
    likes: int | None,
    has_spoiler: bool,
    without_description: bool,
) -> str | None:
    if without_description:
        return None
    notice = (
        "С вами поделились большим видео. "
        "Кнопка ниже открывает всё видео, включая эту часть."
    )
    caption = build_caption(
        description,
        source_url,
        with_source=True,
        likes=likes,
        has_spoiler=has_spoiler,
    )
    combined = f"{notice}\n\n{caption}" if caption else notice
    if len(combined) <= CAPTION_LIMIT:
        return combined
    source_only = build_caption(
        None,
        source_url,
        with_source=True,
        likes=likes,
        has_spoiler=has_spoiler,
    )
    source_combined = f"{notice}\n\n{source_only}" if source_only else notice
    if len(source_combined) <= CAPTION_LIMIT:
        return source_combined
    return notice[:CAPTION_LIMIT]


async def _publish_inline_video_preview(
    bot: Bot,
    inline_message_id: str,
    *,
    file_id: str,
    width: int | None,
    height: int | None,
    description: str | None,
    source_url: str | None,
    likes: int | None,
    has_spoiler: bool,
    without_description: bool,
    share_link: str,
) -> None:
    ready_at = _inline_placeholder_ready_at.pop(inline_message_id, 0)
    await asyncio.sleep(max(0, ready_at - asyncio.get_running_loop().time()))
    await bot.edit_message_media(
        inline_message_id=inline_message_id,
        media=InputMediaVideo(
            media=file_id,
            width=width,
            height=height,
            supports_streaming=True,
            caption=_inline_large_video_caption(
                description=description,
                source_url=source_url,
                likes=likes,
                has_spoiler=has_spoiler,
                without_description=without_description,
            ),
            parse_mode=ParseMode.HTML,
            has_spoiler=has_spoiler,
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Смотреть всё видео",
                url=share_link,
            )
        ]]),
    )


async def create_music_deep_link(
    bot: Bot,
    tiktok_link: str,
    format_id: str | None,
) -> tuple[MusicRequest, str] | None:
    """Reserve one unclaimed recognition job and return its private-bot link."""
    username = await _get_music_bot_username(bot)
    if not username:
        return None
    request = MusicRequest(
        token=uuid.uuid4().hex,
        # The user is deliberately assigned only after following the deep-link.
        user_id="",
        chat_id="",
        tiktok_link=tiktok_link,
        format_id=format_id,
        state="ready",
        music_tracks=None,
    )
    async with SessionLocal() as session:
        session.add(request)
        await session.commit()
    return request, f"https://t.me/{username}?start={MUSIC_START_PREFIX}{request.token}"


async def prepare_music_caption_link(
    bot: Bot,
    tiktok_link: str,
    format_id: str | None,
) -> tuple[str | None, str | None]:
    """Create a caption deep-link without blocking video delivery on failure."""
    try:
        result = await create_music_deep_link(bot, tiktok_link, format_id)
    except Exception as error:
        logging.warning("Не удалось подготовить ссылку распознавания: %s", error)
        return None, None
    if result is None:
        return None, None
    request, link = result
    return request.token, link


async def queue_music_deep_link(
    session: AsyncSession,
    token: str,
    user_id: str,
    chat_id: str,
    status_message_id: int,
) -> bool:
    """Atomically claim a caption deep-link and put recognition into FIFO."""
    claimed = await session.execute(
        update(MusicRequest)
        .where(
            MusicRequest.token == token,
            MusicRequest.state == "ready",
            (MusicRequest.format_id.is_(None) | ~MusicRequest.format_id.startswith("music-retry:")),
            MusicRequest.user_id == "",
            MusicRequest.chat_id == "",
            MusicRequest.status_message_id.is_(None),
            MusicRequest.inline_message_id.is_(None),
        )
        .values(
            user_id=user_id,
            chat_id=chat_id,
            status_message_id=status_message_id,
            state="queued",
        )
    )
    if claimed.rowcount != 1:
        return False

    request = await session.get(MusicRequest, token)
    if request is None:
        await session.rollback()
        return False
    await session.refresh(request)
    queue_item = DownloadQueue(
        chat_id=chat_id,
        filename=f"music_{uuid.uuid4().hex}",
        tiktok_link=request.tiktok_link,
        format_id=request.format_id,
        inline_message_id=f"{MUSIC_JOB_PREFIX}{token}",
    )
    if await enqueue_download(session, queue_item, user_id):
        return True

    await session.execute(
        update(MusicRequest)
        .where(MusicRequest.token == token)
        .values(
            user_id="",
            chat_id="",
            status_message_id=None,
            state="ready",
        )
    )
    await session.commit()
    return False


async def _load_next_job() -> QueueJob | None:
    async with SessionLocal() as session:
        priority = case(
            (DownloadQueue.inline_message_id.startswith(MUSIC_JOB_PREFIX), 1),
            else_=0,
        )
        result = await session.execute(
            select(DownloadQueue)
            .order_by(priority, DownloadQueue.id)
            .limit(1)
        )
        item = result.scalar()
        if item is None:
            return None
        return QueueJob(
            id=item.id,
            chat_id=item.chat_id,
            user_id=item.user_id,
            filename=item.filename,
            tiktok_link=item.tiktok_link,
            format_id=item.format_id,
            reply_to_message_id=item.reply_to_message_id,
            inline_message_id=item.inline_message_id,
            enqueued_at=item.enqueued_at,
        )


async def _wait_for_next_job() -> QueueJob:
    while True:
        job = await _load_next_job()
        if job is not None:
            return job

        _queue_wakeup.clear()
        job = await _load_next_job()
        if job is not None:
            return job

        try:
            await asyncio.wait_for(
                _queue_wakeup.wait(),
                timeout=QUEUE_WAKEUP_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            pass


async def _find_worker_cached_video(
    canonical_url: str,
    identity: MediaIdentity | None = None,
) -> CachedVideo | None:
    async with SessionLocal() as session:
        try:
            if identity is None:
                return await find_cached_video(session, canonical_url)
            if LOCAL_BOT_API_URL:
                return await find_cached_video_by_identity(
                    session, identity, canonical_url, allow_cloud_multipart=False,
                )
            return await find_cached_video_by_identity(session, identity, canonical_url)
        except Exception:
            logging.exception("Cache lookup failed: url=%s", canonical_url)
            await session.rollback()
            return None


async def _invalidate_worker_cached_video(cache_key: str) -> None:
    async with SessionLocal() as session:
        await invalidate_cached_video(session, cache_key)


async def _discard_job(job_id: int) -> None:
    async def discard(session: AsyncSession) -> None:
        item = await session.get(DownloadQueue, job_id)
        if item is not None:
            await session.delete(item)
            await session.commit()

    await _retry_finalization_transaction(job_id, "discard", discard)


async def _finish_video_job(
    job_id: int,
    cache_update: VideoCacheUpdate | None,
) -> None:
    async def finish(session: AsyncSession) -> None:
        item = await session.get(DownloadQueue, job_id)
        if item is None:
            return
        if cache_update is not None:
            await upsert_cached_video(session, cache_update)
        await session.delete(item)
        await session.commit()

    await _retry_finalization_transaction(job_id, "finish_video", finish)


async def _try_deliver_worker_cache(
    bot: Bot,
    job: QueueJob,
    cached: CachedVideo,
    *,
    chat_id: str,
    inline_message_id: str | None,
    reply_to_message_id: int | None,
    placeholder_message_id: int | None,
    has_spoiler: bool,
    without_description: bool,
) -> bool:
    source_url = cached.source_url or job.tiktok_link
    music_deep_link: str | None = None
    is_multipart_inline = bool(inline_message_id and cached.is_multipart)
    if can_attach_music_link(without_description) and not is_multipart_inline:
        _, music_deep_link = await prepare_music_caption_link(
            bot,
            source_url,
            job.format_id,
        )
    try:
        await deliver_cached_video(
            bot,
            cached,
            chat_id=chat_id,
            fallback_source_url=source_url,
            inline_message_id=inline_message_id,
            reply_to_message_id=reply_to_message_id,
            placeholder_message_id=placeholder_message_id,
            has_spoiler=has_spoiler,
            without_description=without_description,
            music_deep_link=music_deep_link,
            wait_for_placeholder=True,
        )
    except TelegramBadRequest as error:
        if not is_invalid_cached_file_id_error(error):
            raise
        await _invalidate_worker_cached_video(cached.cache_key)
        return False
    except PartialVideoDeliveryError as error:
        if _is_invalid_file_id_cause(error):
            await _invalidate_worker_cached_video(cached.cache_key)
        raise

    telemetry.delivered("video", cached=True)
    _remove_download_files(job.filename)
    await _finish_video_job(job.id, None)
    return True


async def _process_video_job(bot: Bot, job: QueueJob) -> None:
    metrics = JobStageMetrics(job_id=job.id)
    queue_wait_ms = _queue_wait_ms(job.enqueued_at)
    cache_status = "not_applicable" if job.format_id is not None else "miss"
    ffmpeg_bypassed: bool | None = None
    if job.chat_id is None or job.filename is None or job.tiktok_link is None:
        try:
            await _discard_job(job.id)
        finally:
            metrics.log_summary(
                cache_status=cache_status,
                ffmpeg_bypassed=ffmpeg_bypassed,
                queue_wait_ms=queue_wait_ms,
            )
        return

    chat_id = job.chat_id
    filename = job.filename
    tiktok_link = job.tiktok_link
    format_id = job.format_id
    inline_message_id = job.inline_message_id
    reply_to_message_id = job.reply_to_message_id
    placeholder_message_id = (
        -reply_to_message_id
        if reply_to_message_id is not None and reply_to_message_id < 0
        else None
    )
    if placeholder_message_id:
        reply_to_message_id = None
    placeholder_for_cleanup = placeholder_message_id
    part_dir: Path | None = None
    source_url = tiktok_link
    direct_mode = job.direct_mode
    has_spoiler = direct_mode in ("spoiler", "no_description_spoiler")
    without_description = direct_mode in ("no_description", "no_description_spoiler")
    if direct_mode:
        inline_message_id = None
    elif inline_message_id:
        while True:
            if inline_message_id.startswith("spoiler:"):
                has_spoiler = True
                inline_message_id = inline_message_id.removeprefix("spoiler:")
            elif inline_message_id.startswith("no_description:"):
                without_description = True
                inline_message_id = inline_message_id.removeprefix("no_description:")
            else:
                break

    try:
        loop = asyncio.get_running_loop()
        if format_id is None:
            with metrics.stage("cache"):
                cached = await _find_worker_cached_video(tiktok_link)
            if cached is not None:
                with metrics.stage("delivery"):
                    delivered_from_cache = await _try_deliver_worker_cache(
                        bot,
                        job,
                        cached,
                        chat_id=chat_id,
                        inline_message_id=inline_message_id,
                        reply_to_message_id=reply_to_message_id,
                        placeholder_message_id=placeholder_message_id,
                        has_spoiler=has_spoiler,
                        without_description=without_description,
                    )
                if delivered_from_cache:
                    cache_status = "hit"
                    return

        inspection: MediaInspection | None = None
        inspection_error: Exception | None = None
        info_path: Path | None = None
        with metrics.stage("inspect"):
            try:
                snapshot = _load_info_snapshot(filename)
            except StaleInfoSnapshotError:
                snapshot = None
            if snapshot is None:
                try:
                    inspection = await loop.run_in_executor(None, inspect_media, tiktok_link)
                except Exception as error:
                    inspection_error = error
                else:
                    info_path = write_info_snapshot(filename, inspection.info)
            else:
                inspection = _inspection_from_snapshot(tiktok_link, snapshot)
                info_path = _info_snapshot_path(filename)
        if inspection is not None:
            source_url = inspection.source_url
            likes = inspection.likes
        else:
            source_url = tiktok_link
            likes = None
        selector_error: NoFastH264FormatError | None = None
        download_format_id: str | None = None
        if inspection is not None:
            try:
                download_format_id = require_fast_h264_format(inspection)
            except NoFastH264FormatError as error:
                selector_error = error

        if inspection is not None and inspection.identity and format_id is None:
            with metrics.stage("cache"):
                cached = await _find_worker_cached_video(source_url, inspection.identity)
            if cached is not None:
                with metrics.stage("delivery"):
                    delivered_from_cache = await _try_deliver_worker_cache(
                        bot,
                        job,
                        cached,
                        chat_id=chat_id,
                        inline_message_id=inline_message_id,
                        reply_to_message_id=reply_to_message_id,
                        placeholder_message_id=placeholder_message_id,
                        has_spoiler=has_spoiler,
                        without_description=without_description,
                    )
                if delivered_from_cache:
                    cache_status = "hit"
                    return

        outtmpl = str(VIDEO_DIR / f"{filename}.%(ext)s")  # cspell:disable-line
        slideshow_path = VIDEO_DIR / f"{filename}.mp4"
        gallery_result: GalleryDownloadResult | None = None
        with metrics.stage("download"):
            if download_format_id is None:
                metrics.download_backend = "gallery"
                metrics.download_fallback = "gallery"
                gallery_result = await loop.run_in_executor(
                    None,
                    _gallery_download,
                    tiktok_link,
                    slideshow_path,
                )
                if gallery_result is None:
                    if inspection_error is not None:
                        raise MediaPreparationError("Fallback не скачал медиа") from inspection_error
                    if selector_error is not None:
                        raise selector_error
                    raise NoFastH264FormatError(
                        "Fallback не нашёл совместимый H.264 источник"
                    )
                downloaded = gallery_result.metadata()
            else:
                try:
                    metrics.download_backend = "info_snapshot"
                    downloaded = await loop.run_in_executor(
                        None,
                        _ydl_download_from_info_file,
                        tiktok_link,
                        info_path,
                        outtmpl,
                        download_format_id,
                    )
                except VideoTooLargeError:
                    raise
                except InfoSnapshotDownloadError as error:
                    logging.info(
                        "Info snapshot download failed, using gallery fallback: %s",
                        error,
                    )
                    metrics.download_backend = "gallery"
                    metrics.download_fallback = "gallery"
                    gallery_result = await loop.run_in_executor(
                        None,
                        _gallery_download,
                        tiktok_link,
                        slideshow_path,
                    )
                    if gallery_result is None:
                        raise MediaPreparationError("Fallback не скачал медиа") from error
                    downloaded = gallery_result.metadata()
        downloaded_id, width, height, description, duration = downloaded
        final_identity = (
            (inspection.identity if inspection is not None else None)
            or media_identity_from_source(source_url, downloaded_id)
            or media_identity_from_source(tiktok_link, downloaded_id)
        )

        if gallery_result is not None:
            video_path = gallery_result.path
        else:
            matches = [
                path
                for path in VIDEO_DIR.glob(f"{filename}.*")
                if path.suffix.lower() in _VIDEO_EXTENSIONS
            ]
            if not matches:
                raise FileNotFoundError(f"Файл после загрузки не найден: {filename}")
            video_path = matches[0]
        if _source_video_too_large(video_path.stat().st_size):
            raise VideoTooLargeError

        with metrics.stage("prepare"):
            if gallery_result is not None and gallery_result.generated_slideshow:
                prepared_video = PreparedVideo(
                    gallery_result.path,
                    gallery_result.probe,
                    False,
                    "slideshow_encode",
                )
            else:
                try:
                    prepared_video = await loop.run_in_executor(
                        None,
                        _prepare_telegram_video,
                        video_path,
                    )
                except NoFastH264FormatError as error:
                    # Формат выбран без известного кодека (Instagram) и оказался не H.264:
                    # пробуем gallery fallback, как если бы быстрого формата не было.
                    if gallery_result is not None:
                        raise
                    logging.info("yt-dlp вариант несовместим, используем gallery fallback: %s", error)
                    _remove_download_files(filename)
                    metrics.download_backend = "gallery"
                    metrics.download_fallback = "gallery"
                    gallery_result = await loop.run_in_executor(
                        None,
                        _gallery_download,
                        tiktok_link,
                        slideshow_path,
                    )
                    if gallery_result is None:
                        raise
                    downloaded_id, width, height, description, duration = (
                        gallery_result.metadata()
                    )
                    final_identity = final_identity or media_identity_from_source(
                        tiktok_link,
                        downloaded_id,
                    )
                    video_path = gallery_result.path
                    if _source_video_too_large(video_path.stat().st_size):
                        raise VideoTooLargeError from error
                    if gallery_result.generated_slideshow:
                        prepared_video = PreparedVideo(
                            gallery_result.path,
                            gallery_result.probe,
                            False,
                            "slideshow_encode",
                        )
                    else:
                        prepared_video = await loop.run_in_executor(
                            None,
                            _prepare_telegram_video,
                            video_path,
                        )
        ffmpeg_bypassed = prepared_video.bypassed_ffmpeg
        metrics.preparation_mode = prepared_video.preparation_mode
        music_deep_link: str | None = None
        music_deep_link_prepared = False
        video_path = prepared_video.path
        media_probe = prepared_video.probe
        width = media_probe.width or width
        height = media_probe.height or height
        duration = media_probe.duration or duration

        if (
            not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration <= 0
        ):
            with metrics.stage("prepare"):
                duration = await loop.run_in_executor(None, _probe_duration, video_path)
        with metrics.stage("split"):
            try:
                split_outcome = await loop.run_in_executor(
                    None,
                    _split_video,
                    video_path,
                    duration,
                )
            except VideoSplitError as error:
                metrics.split_attempts += error.attempts
                raise
        parts = split_outcome.parts
        output_bytes = sum(telemetry.file_size(path) for path in parts)
        part_dir = split_outcome.part_dir
        metrics.split_attempts += split_outcome.attempts
        if len(parts) > 1:
            if inline_message_id:
                if format_id is not None or final_identity is None:
                    raise MediaPreparationError(
                        "Большое inline-видео не имеет валидной cache identity"
                    )
                part_file_ids: list[str] = []
                storage_message_ids: list[int] = []
                try:
                    with metrics.stage("storage"):
                        for part in parts:
                            part_file_id, storage_message_id = await _upload_to_storage(
                                bot,
                                part,
                                width,
                                height,
                            )
                            if not part_file_id:
                                raise MediaPreparationError(
                                    "Не удалось сохранить часть большого видео"
                                )
                            part_file_ids.append(part_file_id)
                            if storage_message_id is not None:
                                storage_message_ids.append(storage_message_id)
                except Exception:
                    await _cleanup_storage_messages(bot, storage_message_ids)
                    raise
                share_link = await create_video_share_link(bot, final_identity)
                if share_link is None:
                    await _cleanup_storage_messages(bot, storage_message_ids)
                    raise MediaPreparationError(
                        "Не удалось подготовить ссылку на большое видео"
                    )
                cache_update = VideoCacheUpdate(
                    cache_key=media_cache_key(final_identity),
                    file_id=part_file_ids[0],
                    storage_message_id=(
                        storage_message_ids[0] if storage_message_ids else None
                    ),
                    description=description,
                    source_url=source_url,
                    likes=likes,
                    file_ids=tuple(part_file_ids),
                    storage_message_ids=tuple(storage_message_ids),
                )
                try:
                    await _finish_video_job(job.id, cache_update)
                except Exception:
                    await _cleanup_storage_messages(bot, storage_message_ids)
                    raise
                _remove_download_files(filename)
                with metrics.stage("delivery"):
                    await _publish_inline_video_preview(
                        bot,
                        inline_message_id,
                        file_id=part_file_ids[0],
                        width=width,
                        height=height,
                        description=description,
                        source_url=source_url,
                        likes=likes,
                        has_spoiler=has_spoiler,
                        without_description=without_description,
                        share_link=share_link,
                    )
                telemetry.delivered("video", output_bytes)
                return
            if (
                can_attach_music_link(without_description)
                and not music_deep_link_prepared
            ):
                _, music_deep_link = await prepare_music_caption_link(
                    bot,
                    source_url,
                    format_id,
                )
                music_deep_link_prepared = True
            with metrics.stage("delivery"):
                delivered_file_ids = await _deliver_video_parts(
                    bot,
                    chat_id=chat_id,
                    parts=parts,
                    width=width,
                    height=height,
                    description=description,
                    source_url=source_url,
                    likes=likes,
                    reply_to_message_id=reply_to_message_id,
                    placeholder_message_id=placeholder_message_id,
                    has_spoiler=has_spoiler,
                    without_description=without_description,
                    music_deep_link=music_deep_link,
                )
            telemetry.delivered("video", output_bytes)
            placeholder_message_id = None
            for part in parts:
                part.unlink(missing_ok=True)
            video_path.unlink(missing_ok=True)
            _remove_download_files(filename)
            multipart_cache_update = None
            if format_id is None and final_identity and delivered_file_ids:
                multipart_cache_update = VideoCacheUpdate(
                    cache_key=media_cache_key(final_identity),
                    file_id=delivered_file_ids[0],
                    storage_message_id=None,
                    description=description,
                    source_url=source_url,
                    likes=likes,
                    file_ids=delivered_file_ids,
                )
            await _finish_video_job(job.id, multipart_cache_update)
            return

        file_id: str | None = None
        storage_message_id: int | None = None
        if inline_message_id:
            with metrics.stage("storage"):
                file_id, storage_message_id = await _upload_to_storage(
                    bot,
                    video_path,
                    width,
                    height,
                )

        if (
            can_attach_music_link(without_description)
            and not music_deep_link_prepared
        ):
            _, music_deep_link = await prepare_music_caption_link(
                bot,
                source_url,
                format_id,
            )
            music_deep_link_prepared = True
        with metrics.stage("delivery"):
            result_file_id = await _deliver_video(
                bot,
                chat_id,
                inline_message_id,
                file_id=file_id,
                video_path=video_path,
                width=width,
                height=height,
                description=description,
                source_url=source_url,
                likes=likes,
                reply_to_message_id=reply_to_message_id,
                placeholder_message_id=placeholder_message_id,
                has_spoiler=has_spoiler,
                without_description=without_description,
                music_deep_link=music_deep_link,
            )
        if not inline_message_id or result_file_id:
            telemetry.delivered("video", output_bytes)
        if result_file_id and not file_id:
            file_id = result_file_id
        cache_update = None
        if format_id is None and final_identity and file_id:
            cache_update = VideoCacheUpdate(
                cache_key=media_cache_key(final_identity),
                file_id=file_id,
                storage_message_id=storage_message_id,
                description=description,
                source_url=source_url,
                likes=likes,
            )
        _remove_download_files(filename)
        await _finish_video_job(job.id, cache_update)
        return

    except PartialVideoDeliveryError as error:
        telemetry.fail("partial")
        logging.warning(
            "Видео доставлено частично: chat=%s url=%s %s/%s",
            chat_id,
            tiktok_link,
            error.delivered,
            error.total,
            exc_info=error.__cause__,
        )
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            # Плейсхолдер уже заменён первыми частями — пишем отдельным сообщением.
            await _show_download_error(bot, chat_id, None, None)
        await _discard_job(job.id)

    except MissingAudioError:
        telemetry.fail("unsupported")
        logging.warning("Источник не отдал аудиодорожку: chat=%s url=%s", chat_id, tiktok_link)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except NoFastH264FormatError:
        metrics.preparation_mode = "rejected_no_fast_h264"
        telemetry.fail("unsupported")
        logging.info("Источник не отдал быстрый H.264-вариант: chat=%s url=%s", chat_id, tiktok_link)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except MediaPreparationError:
        telemetry.fail("conversion")
        logging.exception("Не удалось подготовить совместимое видео: chat=%s url=%s", chat_id, tiktok_link)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except VideoTooLargeError:
        telemetry.fail("size")
        logging.info("Исходное видео превышает лимит %s байт: chat=%s url=%s", settings.source_limit(), chat_id, tiktok_link)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except VideoSplitError:
        telemetry.fail("conversion")
        logging.warning("Не удалось разделить видео: chat=%s url=%s", chat_id, tiktok_link, exc_info=True)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except (TelegramBadRequest, TelegramEntityTooLarge, TelegramForbiddenError) as error:
        logging.warning("Telegram delivery error for chat %s: %s", chat_id, error)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await _discard_job(job.id)

    except Exception:
        telemetry.fail("download")
        logging.exception("Ошибка загрузки: chat=%s url=%s", chat_id, tiktok_link)
        _remove_download_files(filename)
        with metrics.stage("delivery"):
            await _show_download_error(bot, chat_id, inline_message_id, placeholder_message_id)
        await asyncio.sleep(3)
        await _discard_job(job.id)
    finally:
        if part_dir:
            shutil.rmtree(part_dir, ignore_errors=True)
        if placeholder_for_cleanup:
            _placeholder_ready_at.pop((chat_id, placeholder_for_cleanup), None)
        if inline_message_id:
            _inline_placeholder_ready_at.pop(inline_message_id, None)
        metrics.log_summary(
            cache_status=cache_status,
            ffmpeg_bypassed=ffmpeg_bypassed,
            queue_wait_ms=queue_wait_ms,
        )


async def _prepare_inline_message(bot: Bot, job: QueueJob, inline_id: str, output: Path, *, circle=False) -> None:
    if not STORAGE_CHAT_ID:
        raise MediaPreparationError("Для inline-конвертации требуется канал-хранилище")
    options = dict(chat_id=STORAGE_CHAT_ID, disable_notification=True, **_upload_options())
    if circle:
        stored = await bot.send_video(video=FSInputFile(output), supports_streaming=True, **options)
    else:
        stored = await bot.send_voice(voice=FSInputFile(output), **options)
    try:
        media = stored.video if circle else stored.voice
        if not media:
            raise MediaPreparationError("Telegram не распознал тип сообщения")
        key = inline_voice.prepare(
            str(job.user_id or job.chat_id), media.file_id, analytics.platform_for(job.tiktok_link),
            telemetry.file_size(output), circle=circle, caption=source_link(job.tiktok_link) if circle else None,
        )
        ready = "⭕ Кружок готов." if circle else "🎙 Голосовое готово."
        await bot.edit_message_text(
            inline_message_id=inline_id,
            text=f"{ready} Нажмите кнопку и выберите запись в этом чате в течение 10 минут.",
            reply_markup=inline_voice.markup(key),
        )
    finally:
        await _cleanup_storage_messages(bot, [stored.message_id])


async def _process_converted_download(bot: Bot, job: QueueJob) -> None:
    if not job.chat_id or not job.filename or not job.tiktok_link:
        await _discard_job(job.id)
        return

    inline_conversion = job.inline_conversion
    mode, inline_id = inline_conversion if inline_conversion else (job.direct_mode, None)
    voice = mode == VOICE_MODE
    audio_only = mode in (AUDIO_ONLY_MODE, VOICE_MODE)
    circle_mask = bool(inline_id) and not audio_only
    metrics = JobStageMetrics(job_id=job.id)
    queue_wait_ms = _queue_wait_ms(job.enqueued_at)
    placeholder_id = (
        -job.reply_to_message_id
        if job.reply_to_message_id is not None and job.reply_to_message_id < 0
        else None
    )
    source_base = VIDEO_DIR / job.filename
    output = source_base.with_suffix(".voice.ogg" if voice else ".audio.mp3" if audio_only else ".note.mp4")
    source_format = "bestaudio/best/bestvideo" if audio_only else f"{DEFAULT_FORMAT}/bestvideo"
    try:
        try:
            loop = asyncio.get_running_loop()
            if uses_post_downloader(job.tiktok_link):
                with tempfile.TemporaryDirectory(dir=VIDEO_DIR, prefix=f"{job.filename}_parts_") as folder:
                    work = Path(folder)
                    with metrics.stage("download"):
                        post = await asyncio.to_thread(_download_post, job.tiktok_link, work)
                        if audio_only:
                            source = await asyncio.to_thread(_first_post_audio, post.files)
                            if source is None:
                                raise MissingAudioError
                        else:
                            source = next(
                                (path for path in post.files if path.suffix.lower() in (VIDEO_EXTENSIONS | {".gif"})),
                                None,
                            )
                            if source is None:
                                raise MediaPreparationError("Публикация не содержит видео")
                    with metrics.stage("prepare"):
                        metrics.preparation_mode = mode
                        await asyncio.to_thread(
                            _convert_download, source, output, audio_only=audio_only, circle_mask=circle_mask, voice=voice,
                        )
            else:
                with metrics.stage("download"):
                    await asyncio.to_thread(
                        _download_media,
                        job.tiktok_link,
                        str(source_base.with_suffix(".%(ext)s")),
                        source_base.with_suffix(".mp4"),
                        source_format,
                        metrics,
                    )
                    source = next(
                        (
                            path for path in VIDEO_DIR.glob(f"{job.filename}.*")
                            if path.stem == job.filename
                            and path.suffix.lower() in (_VIDEO_EXTENSIONS | _AUDIO_EXTENSIONS)
                        ),
                        None,
                    )
                    if source is None:
                        raise MediaPreparationError("Файл после загрузки не найден")
                    if _source_video_too_large(source.stat().st_size):
                        raise VideoTooLargeError
                with metrics.stage("prepare"):
                    metrics.preparation_mode = mode
                    await asyncio.to_thread(
                        _convert_download, source, output, audio_only=audio_only, circle_mask=circle_mask, voice=voice,
                    )

            if output.stat().st_size > MAX_TELEGRAM_PART_BYTES:
                raise ConvertedMediaTooLargeError

            with metrics.stage("delivery"):
                if placeholder_id:
                    ready_at = _placeholder_ready_at.get((job.chat_id, placeholder_id), 0)
                    await asyncio.sleep(max(0, ready_at - loop.time()))
                separate_message = inline_id and (voice or circle_mask)
                if separate_message:
                    await _prepare_inline_message(bot, job, inline_id, output, circle=circle_mask)
                elif voice:
                    await bot.send_voice(chat_id=job.chat_id, voice=FSInputFile(output), **_upload_options())
                elif inline_id:
                    if not STORAGE_CHAT_ID:
                        raise MediaPreparationError("Для inline-конвертации требуется канал-хранилище")
                    await _deliver_inline_post(
                        bot, inline_id, [("audio", output)],
                        source_link(job.tiktok_link), False, job.tiktok_link,
                    )
                elif audio_only:
                    await bot.send_audio(
                        chat_id=job.chat_id,
                        audio=FSInputFile(output, filename="audio.mp3"),
                        caption=source_link(job.tiktok_link),
                        parse_mode=ParseMode.HTML,
                        **_upload_options(),
                    )
                else:
                    await bot.send_video_note(
                        chat_id=job.chat_id,
                        video_note=FSInputFile(output),
                        length=VIDEO_NOTE_SIZE,
                    )
                # Count separate messages only after the user selects the cached result.
                if not separate_message:
                    telemetry.delivered("voice" if voice else "audio" if audio_only else "video",
                                        telemetry.file_size(output))
        except MissingAudioError:
            telemetry.fail("unsupported")
        except VideoTooLargeError:
            telemetry.fail("size")
        except ConvertedMediaTooLargeError:
            telemetry.fail("size")
        except Exception:
            telemetry.fail("conversion")
            logging.exception("Ошибка загрузки в формате %s: job=%s", mode, job.id)
        else:
            await _discard_job(job.id)
            if placeholder_id:
                try:
                    await bot.delete_message(chat_id=job.chat_id, message_id=placeholder_id)
                except Exception:
                    logging.warning("Не удалось удалить сообщение о загрузке", exc_info=True)
            return

        with metrics.stage("delivery"):
            await _show_download_error(bot, job.chat_id, inline_id, placeholder_id)
        await _discard_job(job.id)
    finally:
        if placeholder_id:
            release_placeholder(job.chat_id, placeholder_id)
        try:
            _remove_download_files(job.filename)
        except OSError:
            logging.warning("Не удалось удалить файлы загрузки: job=%s", job.id, exc_info=True)
        metrics.log_summary(
            cache_status="not_applicable",
            ffmpeg_bypassed=False if metrics.preparation_mode in CONVERTED_DOWNLOAD_MODES else None,
            queue_wait_ms=queue_wait_ms,
        )


_POST_MEDIA_TYPES = {
    "photo": InputMediaPhoto,
    "video": InputMediaVideo,
    "animation": InputMediaAnimation,
    "audio": InputMediaAudio,
    "document": InputMediaDocument,
}


def _post_media_options(kind: str, caption: str | None, has_spoiler: bool) -> dict:
    options = {"caption": caption, "parse_mode": ParseMode.HTML}
    if kind in {"photo", "video", "animation"}:
        options["has_spoiler"] = has_spoiler
    if kind == "video":
        options["supports_streaming"] = True
    return options


async def _send_post_file(bot: Bot, chat_id: str, kind: str, path: Path | str, **options):
    send = getattr(bot, f"send_{kind}")
    media = FSInputFile(path) if isinstance(path, Path) else path
    return await send(chat_id=chat_id, **{kind: media}, **options, **_upload_options())


async def _deliver_post_files(
    bot: Bot,
    chat_id: str,
    files: Sequence[tuple[str, Path | str]],
    caption: str | None,
    has_spoiler: bool,
) -> None:
    for can_mix, run in groupby(files, key=lambda file: file[0] in {"photo", "video"}):
        attachments = list(run)
        paths = [path for _, path in attachments]
        for start, end in _media_batch_bounds(paths, max_items=MAX_MEDIA_GROUP_PARTS if can_mix else 1):
            batch = attachments[start:end]
            if len(batch) == 1:
                kind, path = batch[0]
                await _send_post_file(bot, chat_id, kind, path, **_post_media_options(kind, caption, has_spoiler))
            else:
                media = []
                for index, (kind, path) in enumerate(batch):
                    options = _post_media_options(kind, caption if index == 0 else None, has_spoiler)
                    attachment = FSInputFile(path) if isinstance(path, Path) else path
                    media.append(_POST_MEDIA_TYPES[kind](media=attachment, **options))
                await bot.send_media_group(chat_id=chat_id, media=media, **_upload_options())
            caption = None


async def deliver_album(bot: Bot, session: AsyncSession, chat_id: str, token: str) -> None:
    album = await session.get(AlbumCache, token)
    if album is None or settings.blocked(album.platform):
        raise PostUnavailableError(DOWNLOAD_ERROR)
    files = json.loads(album.files)
    platform, spoiler = album.platform, bool(album.spoiler)
    await session.rollback()
    async with telemetry.track("", "private", "album", platform=platform):
        try:
            await _deliver_post_files(bot, chat_id, files, None, spoiler)
        except Exception:
            telemetry.fail("delivery")
            raise
        telemetry.delivered("album", cached=True)
        for kind, _ in files:
            telemetry.delivered(kind)


async def _deliver_inline_post(
    bot: Bot,
    inline_id: str,
    files: list[tuple[str, Path]],
    caption: str | None,
    has_spoiler: bool,
    source_url: str,
) -> None:
    markup = None
    if files and not STORAGE_CHAT_ID:
        telemetry.fail("delivery")
        raise PostUnavailableError(DOWNLOAD_ERROR)
    if not files:
        await bot.edit_message_text(
            inline_message_id=inline_id,
            text=caption or DOWNLOAD_ERROR,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    stored_ids = []
    cached = []
    try:
        for kind, path in files:
            stored = await _send_post_file(bot, STORAGE_CHAT_ID, kind, path)
            stored_ids.append(stored.message_id)
            media = getattr(stored, kind)
            file_id = media[-1].file_id if kind == "photo" else media.file_id
            cached.append((kind, file_id))

        if len(cached) > 1:
            username = await _get_music_bot_username(bot)
            if not username:
                raise PostUnavailableError(DOWNLOAD_ERROR)
            token = uuid.uuid4().hex
            async with SessionLocal() as session:
                session.add(AlbumCache(token=token, platform=analytics.platform_for(source_url),
                                       files=json.dumps(cached), spoiler=int(has_spoiler)))
                await session.commit()
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="Получить весь альбом", url=f"https://t.me/{username}?start=album_{token}",
            )]])
            if caption:
                caption = caption.removesuffix(source_link(source_url)).rstrip() or None

        first_kind, first_id = cached[0]
        await bot.edit_message_media(
            inline_message_id=inline_id,
            media=_POST_MEDIA_TYPES[first_kind](
                media=first_id, **_post_media_options(first_kind, caption, has_spoiler),
            ),
            reply_markup=markup,
        )
    finally:
        await _cleanup_storage_messages(bot, stored_ids)


async def _process_post_job(bot: Bot, job: QueueJob) -> None:
    chat_id = job.chat_id
    source_url = job.tiktok_link
    placeholder_id = (
        -job.reply_to_message_id if job.reply_to_message_id is not None and job.reply_to_message_id < 0 else None
    )
    inline_id = None if job.direct_mode else job.inline_message_id
    mode = job.direct_mode or ""
    has_spoiler = mode.endswith("spoiler")
    without_description = mode in {"no_description", "no_description_spoiler"}
    if inline_id:
        has_spoiler = inline_id.startswith("spoiler:")
        inline_id = inline_id.removeprefix("spoiler:")
        without_description = inline_id.startswith("no_description:")
        inline_id = inline_id.removeprefix("no_description:")

    try:
        with tempfile.TemporaryDirectory(dir=VIDEO_DIR, prefix=f"{job.filename}_parts_") as directory:
            work_dir = Path(directory)
            started = time.monotonic()
            post = await asyncio.to_thread(_download_post, source_url, work_dir)
            telemetry.stage("download", round((time.monotonic() - started) * 1000))
            started = time.monotonic()
            files = []
            skipped = post.skipped
            oversized = False
            for path in post.files:
                try:
                    files.extend(await asyncio.to_thread(_prepare_post_attachment, path, work_dir))
                except VideoTooLargeError:
                    skipped += 1
                    oversized = True
                except (MediaPreparationError, ConvertedMediaTooLargeError, MissingAudioError,
                        VideoSplitError, subprocess.SubprocessError, OSError):
                    skipped += 1
                    logging.warning("Не удалось подготовить вложение: job=%s", job.id, exc_info=True)
            telemetry.stage("prepare", round((time.monotonic() - started) * 1000))
            if not files and (not post.description or skipped):
                if oversized:
                    raise VideoTooLargeError
                raise PostUnavailableError("В публикации нет доступных вложений")

            caption = None if without_description else build_caption(
                post.description, source_url, with_source=True, has_spoiler=has_spoiler,
            )
            if not files:
                text = html.quote(_truncate_telegram_text(public_description(post.description) or "Нет доступного текста.", 3800))
                if has_spoiler:
                    text = f"<tg-spoiler>{text}</tg-spoiler>"
                caption = f"{text}\n\n{source_link(source_url)}"
            started = time.monotonic()
            loop = asyncio.get_running_loop()
            if inline_id:
                ready_at = _inline_placeholder_ready_at.get(inline_id, 0)
                await asyncio.sleep(max(0, ready_at - loop.time()))
                await _deliver_inline_post(bot, inline_id, files, caption, has_spoiler, source_url)
            else:
                if placeholder_id:
                    ready_at = _placeholder_ready_at.get((chat_id, placeholder_id), 0)
                    await asyncio.sleep(max(0, ready_at - loop.time()))
                if files:
                    await _deliver_post_files(bot, chat_id, files, caption, has_spoiler)
                    if skipped:
                        await bot.send_message(chat_id=chat_id, text=DOWNLOAD_ERROR)
                else:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=caption,
                        parse_mode=ParseMode.HTML,
                    )
                if placeholder_id:
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=placeholder_id)
                    except Exception:
                        logging.warning("Не удалось удалить сообщение о загрузке", exc_info=True)
            telemetry.stage("delivery", round((time.monotonic() - started) * 1000))
            if skipped:
                telemetry.fail("partial")
            sent = files[:1] if inline_id else files
            if len(sent) > 1:
                telemetry.delivered("album")
            for kind, path in sent:
                telemetry.delivered(kind, telemetry.file_size(path))
            if not sent:
                telemetry.delivered("text")
    except VideoTooLargeError:
        telemetry.fail("size")
        await _show_download_error(bot, chat_id, inline_id, placeholder_id)
    except Exception:
        telemetry.fail("download")
        logging.info("Не удалось скачать публикацию: job=%s", job.id, exc_info=True)
        await _show_download_error(bot, chat_id, inline_id, placeholder_id)
    finally:
        if inline_id:
            release_inline_placeholder(inline_id)
        if placeholder_id:
            release_placeholder(chat_id, placeholder_id)
    await _discard_job(job.id)


async def process_queue(bot: Bot) -> None:
    """Фоновый цикл обработки очереди загрузок."""
    while True:
        job: QueueJob | None = None
        try:
            job = await _wait_for_next_job()
            recheck_priority = job.is_music and media_work_lock.locked()
            async with media_work_lock:
                if recheck_priority:
                    # A video may have arrived while an attachment held the worker.
                    job = None
                    job = await _load_next_job()
                    if job is None:
                        continue
                async with telemetry.job_tracking(job):
                    telemetry.stage("queue", _queue_wait_ms(job.enqueued_at) or 0)
                    platform = analytics.platform_for(job.tiktok_link or "")
                    if platform == "youtube" and (
                        str(job.chat_id).startswith("-")
                        or (job.inline_message_id and not job.direct_mode and not job.is_music)
                    ):
                        telemetry.fail("unsupported")
                        await _drop_failed_job(job)
                        continue
                    if platform in settings.RETIRED:
                        telemetry.fail("unsupported")
                        if job.is_music:
                            token = job.music_token
                            request = await _finish_music_job(job.id, token, None, retry=False)
                            if request:
                                await update_music_request_message(bot, request, DOWNLOAD_ERROR, include_source=False)
                        else:
                            inline_id = None if job.direct_mode else job.inline_message_id
                            if job.inline_conversion:
                                inline_id = job.inline_conversion[1]
                            elif inline_id:
                                inline_id = inline_id.removeprefix("spoiler:").removeprefix("no_description:")
                            placeholder = -(job.reply_to_message_id or 0)
                            await _show_download_error(bot, job.chat_id, inline_id, placeholder if placeholder > 0 else None)
                            await _drop_failed_job(job)
                    elif job.is_music:
                        await _process_music_job(
                            bot,
                            job,
                            job.music_token,
                        )
                    elif job.direct_mode in CONVERTED_DOWNLOAD_MODES or job.inline_conversion:
                        await _process_converted_download(bot, job)
                    elif job.tiktok_link and uses_post_downloader(job.tiktok_link):
                        await _process_post_job(bot, job)
                    else:
                        await _process_video_job(bot, job)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Одна сломанная задача (сеть, БД) не должна навсегда останавливать очередь.
            logging.exception("Необработанная ошибка в цикле очереди: job=%s", job and job.id)
            if job is not None:
                await _drop_failed_job(job)
            await asyncio.sleep(QUEUE_ERROR_BACKOFF_SECONDS)


async def _drop_failed_job(job: QueueJob) -> None:
    """Убирает упавшую задачу из головы очереди, чтобы она не повторялась бесконечно."""
    try:
        if job.is_music:
            await _finish_music_job(
                job.id,
                job.music_token,
                None,
                retry=True,
            )
        else:
            if job.filename:
                _remove_download_files(job.filename)
            await _discard_job(job.id)
    except Exception:
        logging.exception("Не удалось убрать упавшую задачу из очереди: job=%s", job.id)

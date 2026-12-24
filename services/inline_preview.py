import asyncio
import logging
from collections.abc import Iterator
from enum import Enum, auto
from urllib.parse import urlsplit

from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError

from services.post_media import (
    AUDIO_EXTENSIONS,
    POST_EXTENSIONS,
    VIDEO_EXTENSIONS,
    PostPreview,
    PostUnavailableError,
    inspect_gallery_post,
    inspect_threads_post,
)
from services.queue import MediaPreparationError, inspect_media
from services import settings, youtube_retry, analytics
from utils.links import is_source_host, is_threads_url, uses_post_downloader


class PreviewStatus(Enum):
    UNAVAILABLE = auto()
    RETRY = auto()


_PREVIEW_TIMEOUT = 8
_MAX_PREVIEWS = 4
_in_flight: dict[str, asyncio.Task[PostPreview | PreviewStatus]] = {}


def thumbnail_url(value: object) -> str | None:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme in {"http", "https"} and url.hostname and url.username is None:
        # Never pass a social share page through as a thumbnail. Keep signed
        # CDN image URLs intact, since changing their query breaks the image.
        if is_source_host(url.hostname):
            return None
        return value
    return None


def _preview_from_info(info: dict) -> PostPreview:
    cover = thumbnail_url(info.get("thumbnail"))
    thumbnails = info.get("thumbnails")
    if not cover and isinstance(thumbnails, list):
        cover = next((
            url for item in reversed(thumbnails)
            if isinstance(item, dict) and (url := thumbnail_url(item.get("url")))
        ), None)
    description = info.get("description") or info.get("title")
    return PostPreview(description if isinstance(description, str) else None, cover)


def _within_source_limit(info: dict) -> bool:
    size = info.get("filesize") or info.get("filesize_approx")
    return not isinstance(size, (int, float)) or 0 < size <= settings.source_limit()


def _fast_video_within_source_limit(info: dict, selector: str) -> bool:
    formats = info.get("formats")
    if not isinstance(formats, list):
        return _within_source_limit(info)
    selected_ids = set(selector.split("+"))
    sizes = [
        item.get("filesize") or item.get("filesize_approx")
        for item in formats
        if isinstance(item, dict) and item.get("format_id") in selected_ids
    ]
    return sum(size for size in sizes if isinstance(size, (int, float))) <= settings.source_limit()


def _downloadable_post_entries(info: dict) -> Iterator[dict]:
    entries = info.get("entries")
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict):
                yield from _downloadable_post_entries(item)
        return
    extension = "." + str(info.get("ext") or "").lower()
    if (
        not info.get("is_live") and _within_source_limit(info)
        and extension in POST_EXTENSIONS and (info.get("url") or info.get("requested_formats"))
    ):
        yield info


def _post_has_audio(entry: dict) -> bool:
    extension = "." + str(entry.get("ext") or "").lower()
    return extension in AUDIO_EXTENSIONS or (
        extension in VIDEO_EXTENSIONS and entry.get("acodec") != "none"
    )


def _post_has_video(entry: dict) -> bool:
    extension = "." + str(entry.get("ext") or "").lower()
    return extension in VIDEO_EXTENSIONS | {".gif"} and entry.get("vcodec") != "none"


def _temporary_download_error(error: Exception) -> bool:
    while isinstance(error, DownloadError) and error.exc_info and error.exc_info[1] is not error:
        error = error.exc_info[1]
    cause = getattr(error, "cause", None) or error
    return isinstance(cause, (TimeoutError, TransportError)) or (
        isinstance(cause, HTTPError) and (cause.status == 429 or cause.status >= 500)
    )


def _inspect_preview(url: str) -> PostPreview | PreviewStatus:
    if is_threads_url(url):
        return inspect_threads_post(url) or PreviewStatus.UNAVAILABLE

    as_post = uses_post_downloader(url)
    retry = False
    try:
        inspection = inspect_media(url, preview=True)
    except youtube_retry.Busy:
        return PreviewStatus.RETRY
    except (DownloadError, MediaPreparationError) as error:
        if analytics.platform_for(url) == "youtube" and youtube_retry.reason(error) in youtube_retry.TRANSIENT:
            return PreviewStatus.RETRY
        retry = _temporary_download_error(error)
    else:
        info = inspection.info
        if as_post and (entries := list(_downloadable_post_entries(info))):
            post = _preview_from_info(info)
            media = _preview_from_info(entries[0])
            return PostPreview(
                post.description or media.description,
                media.thumbnail_url or post.thumbnail_url,
                has_audio=any(_post_has_audio(entry) for entry in entries),
                has_video=any(_post_has_video(entry) for entry in entries),
            )
        if (
            not as_post and not info.get("is_live") and inspection.fast_format_id
            and _fast_video_within_source_limit(info, inspection.fast_format_id)
        ):
            preview = _preview_from_info(info)
            return PostPreview(preview.description, preview.thumbnail_url, has_audio=True, has_video=True)

    gallery = inspect_gallery_post(url, as_post=as_post)
    if gallery is not None:
        return gallery
    return PreviewStatus.RETRY if retry else PreviewStatus.UNAVAILABLE


async def _run_preview(url: str) -> PostPreview | PreviewStatus:
    try:
        return await asyncio.to_thread(_inspect_preview, url)
    except PostUnavailableError:
        return PreviewStatus.UNAVAILABLE
    except Exception:
        logging.debug("Не удалось проверить доступность inline-публикации", exc_info=True)
        return PreviewStatus.RETRY
    finally:
        _in_flight.pop(url, None)


async def check_inline_preview(url: str) -> PostPreview | PreviewStatus:
    task = _in_flight.get(url)
    if task is None:
        if len(_in_flight) >= _MAX_PREVIEWS:
            return PreviewStatus.RETRY
        task = _in_flight[url] = asyncio.create_task(_run_preview(url))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=_PREVIEW_TIMEOUT)
    except TimeoutError:
        return PreviewStatus.RETRY

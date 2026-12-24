import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from gallery_dl.extractor.message import Message as GalleryMessage

from services import settings
from utils.links import is_threads_url
from utils.media_cookies import cookie_files_for_url
from utils.telegram_api import LOCAL_BOT_API_URL, MAX_TELEGRAM_UPLOAD_BYTES


MAX_POST_ATTACHMENTS = 20
MAX_POST_FILE_BYTES = MAX_TELEGRAM_UPLOAD_BYTES
_THREADS_HTML_LIMIT = 12_000_000
_THREADS_CDN_DOMAINS = ("cdninstagram.com", "fbcdn.net")
_HTTP_TIMEOUT = (10, 25)

PHOTO_EXTENSIONS = {".avif", ".heic", ".jpeg", ".jpg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".m4v", ".mkv", ".mov", ".mp4", ".webm"}
AUDIO_EXTENSIONS = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
DOCUMENT_EXTENSIONS = {".pdf"}
POST_EXTENSIONS = PHOTO_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | DOCUMENT_EXTENSIONS | {".gif"}


@dataclass(frozen=True)
class DownloadedPost:
    files: tuple[Path, ...] = ()
    description: str | None = None
    skipped: int = 0


@dataclass(frozen=True)
class PostPreview:
    description: str | None = None
    thumbnail_url: str | None = None
    has_audio: bool = False
    has_video: bool = False


class PostUnavailableError(Exception):
    pass


class VideoTooLargeError(Exception):
    pass


_GALLERY_MEDIA_OPTIONS = (
    "--option", "extractor.twitter.videos=true",
    "--option", "extractor.tiktok.photos=true",
    "--option", "extractor.tiktok.audio=true",
)


def _gallery_cookie_options(cookies: Path | None) -> list[str]:
    return ["--cookies", str(cookies), "--option", "extractor.cookies-update=false"] if cookies else []


def _is_twitter_post(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host.removeprefix("www.").removeprefix("mobile.") in {"x.com", "twitter.com"}


def inspect_gallery_post(url: str, *, as_post: bool) -> PostPreview | None:
    command = [
        sys.executable, "-m", "gallery_dl", "--config-ignore", "--no-input",
        "--no-colors", "--http-timeout", "3", "--retries", "0", "--resolve-json",
        "--range", f"1-{MAX_POST_ATTACHMENTS}", *_GALLERY_MEDIA_OPTIONS,
        "--option", "extractor.tiktok.covers=true",
    ]
    text_post = as_post and _is_twitter_post(url)
    if text_post:
        command.extend(("--option", "extractor.twitter.text-tweets=true"))

    for cookies in (None, *cookie_files_for_url(url)):
        result = subprocess.run(
            [*command, *_gallery_cookie_options(cookies), url], capture_output=True, timeout=5,
        )
        if not result.stdout:
            continue
        messages = json.loads(result.stdout)
        preview = _gallery_preview(messages, as_post=as_post, allow_text=text_post)
        if preview is not None:
            return preview
    return None


def _gallery_preview(messages: list, *, as_post: bool, allow_text: bool) -> PostPreview | None:
    post_text = None
    thumbnail = None
    has_attachment = False
    has_text_post = False
    has_audio = False
    has_video = False
    extensions = POST_EXTENSIONS if as_post else PHOTO_EXTENSIONS | VIDEO_EXTENSIONS
    video_limit = settings.source_limit() if LOCAL_BOT_API_URL or not as_post else MAX_POST_FILE_BYTES
    for message in messages:
        if not isinstance(message, list) or not message or not isinstance(message[-1], dict):
            continue
        info = message[-1]
        if message[0] == GalleryMessage.Directory:
            content = info.get("content") or info.get("description") or info.get("desc")
            if isinstance(content, str) and content.strip():
                post_text = post_text or content
                has_text_post |= allow_text and info.get("count") == 0
        elif message[0] == GalleryMessage.Url and len(message) == 3 and isinstance(message[1], str):
            media_url = message[1]
            extension = "." + str(info.get("extension") or "").lower()
            if info.get("type") == "cover":
                thumbnail = thumbnail or media_url
                continue
            size = info.get("filesize")
            limit = video_limit if extension in VIDEO_EXTENSIONS else MAX_POST_FILE_BYTES
            if isinstance(size, (int, float)) and size > limit:
                continue
            if extension in extensions:
                has_attachment = True
                has_audio |= extension in VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
                has_video |= extension in VIDEO_EXTENSIONS or extension == ".gif"
                image = info.get("display_url") or info.get("thumbnail") or info.get("media_url_https")
                if isinstance(image, str):
                    thumbnail = thumbnail or image
                elif extension in PHOTO_EXTENSIONS:
                    thumbnail = thumbnail or media_url
                content = info.get("content") or info.get("description") or info.get("desc")
                if isinstance(content, str):
                    post_text = post_text or content
    if has_attachment or has_text_post:
        return PostPreview(post_text, thumbnail, has_audio=has_audio, has_video=has_video)
    return None


def download_gallery_post(url: str, directory: Path) -> DownloadedPost:
    directory = directory.resolve()
    manifest = directory / "downloads.txt"
    text_path = directory / "post.txt"
    count_path = directory / "count.txt"
    command = [
        sys.executable, "-m", "gallery_dl", "--config-ignore", "--no-input",
        "--no-mtime", "--no-colors", "--http-timeout", "25", "--retries", "2",
        "--range", f"1-{MAX_POST_ATTACHMENTS}", "--directory", str(directory),
        "--Print-to-file", "after:{_path}", str(manifest),
        *_GALLERY_MEDIA_OPTIONS,
    ]
    limit = settings.source_limit() if LOCAL_BOT_API_URL else MAX_POST_FILE_BYTES
    command.extend(("--filesize-max", str(limit)))
    if _is_twitter_post(url):
        command.extend((
            "--option", "extractor.twitter.text-tweets=true",
            "--Print-to-file", "post:{content}", str(text_path),
            "--Print-to-file", "post:{count}", str(count_path),
        ))

    fallback = DownloadedPost()
    for cookies in (None, *cookie_files_for_url(url)):
        manifest.unlink(missing_ok=True)
        text_path.unlink(missing_ok=True)
        count_path.unlink(missing_ok=True)
        try:
            subprocess.run(
                [*command, *_gallery_cookie_options(cookies), url],
                capture_output=True,
                timeout=None if LOCAL_BOT_API_URL else 180,
            )
        except subprocess.TimeoutExpired:
            logging.warning("Истекло время загрузки публикации через gallery-dl")

        files = {}
        if manifest.is_file():
            for name in manifest.read_text(encoding="utf-8").splitlines():
                path = (directory / name).resolve()
                if (
                    path.is_relative_to(directory)
                    and path.suffix.lower() in POST_EXTENSIONS
                    and path.is_file()
                ):
                    size = path.stat().st_size
                    if size > 0 and (
                        size <= MAX_POST_FILE_BYTES
                        or (LOCAL_BOT_API_URL and path.suffix.lower() in VIDEO_EXTENSIONS and size <= limit)
                    ):
                        files[path] = None
        description = text_path.read_text(encoding="utf-8").strip() if text_path.is_file() else None
        count = count_path.read_text(encoding="utf-8").strip() if count_path.is_file() else ""
        expected = min(int(count), MAX_POST_ATTACHMENTS) if count.isascii() and count.isdigit() else 0
        skipped = max(0, expected - len(files))
        if files or (description and not skipped):
            return DownloadedPost(tuple(files)[:MAX_POST_ATTACHMENTS], description, skipped)
        if description:
            fallback = DownloadedPost(description=description, skipped=skipped)
    return fallback


class _ThreadsPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.payloads: list[str] = []
        self.canonical_url: str | None = None
        self._in_json_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script":
            self._in_json_script = attributes.get("type") == "application/json"
        elif tag == "meta" and attributes.get("property") == "og:url":
            self.canonical_url = attributes.get("content")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_json_script = False

    def handle_data(self, data: str) -> None:
        if self._in_json_script:
            self.payloads.append(data)


def _threads_record(page: _ThreadsPage, code: str) -> dict:
    matching = None
    for payload in page.payloads:
        try:
            stack = [json.loads(payload)]
        except (ValueError, RecursionError):
            continue
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if (node.get("code") or node.get("shortcode")) == code:
                    if any(node.get(key) for key in ("carousel_media", "image_versions2", "video_versions")):
                        return node
                    if node.get("caption"):
                        matching = node
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return matching or {}


def _threads_cdn_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme == "https"
            and parts.username is None
            and parts.port is None
            and any(host == domain or host.endswith("." + domain) for domain in _THREADS_CDN_DOMAINS)
        )
    except ValueError:
        return False


def _size_of_candidate(candidate: dict) -> int:
    width = candidate.get("width")
    height = candidate.get("height")
    return width * height if isinstance(width, int) and isinstance(height, int) else 0


def _threads_items(post: dict) -> list:
    carousel = post.get("carousel_media")
    return carousel[:MAX_POST_ATTACHMENTS] if isinstance(carousel, list) and carousel else [post]


def _threads_image_candidates(item: dict) -> object:
    images = item.get("image_versions2")
    return images.get("candidates") if isinstance(images, dict) else None


def _best_threads_candidate(candidates: object) -> dict | None:
    if not isinstance(candidates, list):
        return None
    return max(
        (item for item in candidates if isinstance(item, dict) and _threads_cdn_url(item.get("url"))),
        key=_size_of_candidate,
        default=None,
    )


def _threads_attachments(post: dict) -> list[tuple[str, str]]:
    files = []
    for item in _threads_items(post):
        if not isinstance(item, dict):
            continue
        video = item.get("video_versions")
        best = _best_threads_candidate(video or _threads_image_candidates(item))
        if best:
            files.append((best["url"], "video" if video else "image"))
    return files


def _stream_response(response: requests.Response, limit: int):
    response.raise_for_status()
    if response.is_redirect:
        raise PostUnavailableError("Получена переадресация на другой ресурс")
    content_length = response.headers.get("Content-Length", "")
    if content_length.isascii() and content_length.isdigit() and int(content_length) > limit:
        raise VideoTooLargeError
    total = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        total += len(chunk)
        if total > limit:
            raise VideoTooLargeError
        yield chunk


def _get_threads_page(
    session: requests.Session, url: str, *, timeout: tuple[int, int],
) -> tuple[_ThreadsPage, str]:
    for _ in range(4):
        with session.get(url, timeout=timeout, allow_redirects=False, stream=True) as response:
            if response.is_redirect:
                redirect = urljoin(url, response.headers["Location"])
                if not is_threads_url(redirect):
                    break
                url = redirect
                continue
            html = b"".join(_stream_response(response, _THREADS_HTML_LIMIT)).decode("utf-8", "replace")
            page = _ThreadsPage()
            page.feed(html)
            page.close()
            return page, url
    raise PostUnavailableError("Не удалось открыть публикацию Threads")


def _get_threads_post(session: requests.Session, url: str, *, preview: bool = False) -> dict:
    session.headers["User-Agent"] = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
    timeout = (3, 3) if preview else _HTTP_TIMEOUT
    last_timeout = None
    for cookies in (None, *cookie_files_for_url(url)):
        try:
            if cookies:
                jar = MozillaCookieJar(str(cookies))
                jar.load(ignore_discard=True)
                session.cookies.update(jar)
            page, final_url = _get_threads_page(session, url, timeout=timeout)
            canonical = page.canonical_url
            if "/share/" in urlsplit(final_url).path and canonical and is_threads_url(canonical):
                code = urlsplit(canonical).path.rstrip("/").rsplit("/", 1)[-1]
                post = _threads_record(page, code)
                if not post:
                    page, final_url = _get_threads_page(session, canonical, timeout=timeout)
            else:
                post = {}
            if not post:
                code = urlsplit(final_url).path.rstrip("/").rsplit("/", 1)[-1]
                post = _threads_record(page, code)
            if post:
                return post
        except requests.Timeout as error:
            last_timeout = error
        except (OSError, requests.RequestException, PostUnavailableError, VideoTooLargeError):
            continue
    if preview and last_timeout is not None:
        raise last_timeout
    raise PostUnavailableError("Threads не вернул содержимое публикации")


def _threads_description(post: dict) -> str | None:
    caption = post.get("caption")
    description = caption.get("text") if isinstance(caption, dict) else None
    return description if isinstance(description, str) else None


def inspect_threads_post(url: str) -> PostPreview | None:
    with requests.Session() as session:
        post = _get_threads_post(session, url, preview=True)
    description = _threads_description(post)
    attachments = _threads_attachments(post)
    if not attachments and not description:
        return None
    has_video = any(kind == "video" for _, kind in attachments)
    thumbnail = None
    for item in _threads_items(post):
        if isinstance(item, dict) and (cover := _best_threads_candidate(_threads_image_candidates(item))):
            thumbnail = cover["url"]
            break
    return PostPreview(description, thumbnail, has_audio=has_video, has_video=has_video)


def download_threads_post(url: str, directory: Path) -> DownloadedPost:
    with requests.Session() as session:
        post = _get_threads_post(session, url)
        files = []
        skipped = 0
        oversized_video = False
        for index, (media_url, kind) in enumerate(_threads_attachments(post), start=1):
            try:
                with session.get(media_url, timeout=_HTTP_TIMEOUT, allow_redirects=False, stream=True) as response:
                    mime = response.headers.get("Content-Type", "").partition(";")[0].lower()
                    if not mime.startswith(kind + "/") and mime != "application/octet-stream":
                        raise PostUnavailableError("Threads вернул вложение другого типа")
                    extension = {
                        "image/webp": ".webp",
                        "image/png": ".png",
                        "image/avif": ".avif",
                        "image/gif": ".gif",
                    }.get(mime, ".mp4" if kind == "video" else ".jpg")
                    path = directory / f"{index:02d}{extension}"
                    limit = settings.source_limit() if LOCAL_BOT_API_URL and kind == "video" else MAX_POST_FILE_BYTES
                    with path.open("wb") as file:
                        for chunk in _stream_response(response, limit):
                            file.write(chunk)
                    if not path.stat().st_size:
                        raise PostUnavailableError("Threads вернул пустое вложение")
                    files.append(path)
            except VideoTooLargeError:
                skipped += 1
                oversized_video = oversized_video or kind == "video"
            except (requests.RequestException, PostUnavailableError):
                skipped += 1
        if oversized_video and not files:
            raise VideoTooLargeError
    return DownloadedPost(tuple(files), _threads_description(post), skipped)

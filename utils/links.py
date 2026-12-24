import html
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

import requests

from gallery_dl.extractor.message import Message as GalleryMessage
from gallery_dl.extractor.tiktok import TiktokVmpostExtractor


_TRAILING_URL_CHARS = ".,!?;:)]}>\"'»…"
_SHORT_LINK_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}
_TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", *_SHORT_LINK_HOSTS}
_INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_X_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
_THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
_MEDIA_PATHS: tuple[tuple[set[str], str], ...] = (
    (_SHORT_LINK_HOSTS, r"/[\w-]+/?"),
    (_TIKTOK_HOSTS, r"/(?:(?:(?:@[^/]+|share)/)?(?:video|photo)/[0-9]+|(?:t|embed(?:/v2)?)/[\w-]+)/?"),
    (_INSTAGRAM_HOSTS, r"/(?:p|reels?|tv)/[A-Za-z0-9_-]+/?"),
    (
        _X_HOSTS,
        r"/(?:(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+(?:/(?:photo|video)/[0-9]+)?"
        r"|i/spaces/[A-Za-z0-9]{13})/?",
    ),
    (_THREADS_HOSTS, r"/(?:@[A-Za-z0-9_.]+/post|t|share)/[A-Za-z0-9_-]+/?"),
    (_YOUTUBE_HOSTS, r"/(?:shorts|live|embed)/[A-Za-z0-9_-]{11}/?"),
    ({"youtu.be"}, r"/[A-Za-z0-9_-]{11}/?"),
    (
        {"vk.com", "www.vk.com", "m.vk.com", "vkvideo.ru", "www.vkvideo.ru"},
        r"/(?:video|clip)-?[0-9]+_[0-9]+/?",
    ),
    ({"pinterest.com", "www.pinterest.com", "ru.pinterest.com"}, r"/pin/(?:[\w-]+--)?[0-9]+/?"),
    ({"pin.it"}, r"/[\w-]+/?"),
    ({"bsky.app"}, r"/profile/(?:[\w.-]+|did:plc:[a-z0-9]+)/post/[a-z0-9]+/?"),
    ({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}, r"/[\w-]+/(?!sets/?$)[\w-]+/?"),
)

_SUPPORTED_HOSTS = set().union(*(hosts for hosts, _ in _MEDIA_PATHS))
SUPPORTED_URL_RE = re.compile(
    r"(?<![\w.@/:])(?:https?://)?(?:"
    + "|".join(re.escape(host) for host in sorted(_SUPPORTED_HOSTS))
    + r")/[^\s<>()\[\]{}]+",
    flags=re.IGNORECASE,
)
_URL_PREFIXES = tuple(
    f"{scheme}{host}/"
    for scheme in ("https://", "http://", "")
    for host in (*_SUPPORTED_HOSTS, "www.instagram.com/reel", "instagram.com/reel")
)


def clean_video_url(url: str) -> str:
    """Очищает ссылку от трекинга, сохраняя параметры, определяющие публикацию."""
    url = html.unescape(url).strip().replace("\\_", "_").rstrip(_TRAILING_URL_CHARS)
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in _SUPPORTED_HOSTS or parts.username is not None or parts.port is not None:
        raise ValueError("Неподдерживаемый адрес видео")

    path = parts.path.rstrip(_TRAILING_URL_CHARS)
    query = parse_qs(parts.query)
    if host in _YOUTUBE_HOSTS and path.rstrip("/") == "/watch":
        query_keys = ("v",)
    else:
        query_keys = ()
    cleaned_query = urlencode({key: query[key][0] for key in query_keys if key in query})
    if host in _THREADS_HOSTS:
        host = "www.threads.com"
    return urlunsplit(("https", host, path, cleaned_query, ""))


# Download links can contain opaque sharing tokens. Only direct public post
# paths are allowed to leave the bot, even when read from an old cache.
_PUBLIC_PATHS = (
    (_TIKTOK_HOSTS - _SHORT_LINK_HOSTS, r"/(?:@[A-Za-z0-9._]+/)?(?:video|photo)/[0-9]+/?"),
    (_INSTAGRAM_HOSTS, r"/(?:p|reels?|tv)/[A-Za-z0-9_-]+/?"),
    (_THREADS_HOSTS, r"/@[A-Za-z0-9_.]+/post/[A-Za-z0-9_-]+/?"),
    (_YOUTUBE_HOSTS, r"/(?:watch|(?:shorts|live|embed)/[A-Za-z0-9_-]{11})/?"),
    ({"youtu.be"}, r"/[A-Za-z0-9_-]{11}/?"),
    (_X_HOSTS,
     r"/(?:(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+(?:/(?:photo|video)/[0-9]+)?|i/spaces/[A-Za-z0-9]{13})/?"),
    ({"vk.com", "www.vk.com", "m.vk.com", "vkvideo.ru", "www.vkvideo.ru"}, r"/(?:video|clip)-?[0-9]+_[0-9]+/?"),
    ({"bsky.app"}, r"/profile/(?:[A-Za-z0-9.-]+|did:plc:[a-z0-9]+)/post/[a-z0-9]+/?"),
    ({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}, r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?"),
)


def public_source_url(url: str | None) -> str | None:
    """Fail closed. Never echo a short link, arbitrary redirect or access token."""
    if not url or len(url) > 2048 or any(ord(c) < 32 for c in url):
        return None
    try:
        cleaned = clean_video_url(url)
        if not is_downloadable_video_url(cleaned):
            return None
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    host, path = parts.hostname, parts.path
    if host in _X_HOSTS:
        status = re.search(r"/status/([0-9]+)", path)
        if status:
            return f"https://x.com/i/web/status/{status[1]}"
    if host in {"pinterest.com", "www.pinterest.com", "ru.pinterest.com"}:
        match = re.fullmatch(r"/pin/(?:[\w-]+--)?([0-9]+)/?", path)
        return f"https://www.pinterest.com/pin/{match[1]}/" if match else None
    if parts.query and host not in _YOUTUBE_HOSTS:
        return None
    if any(host in hosts and re.fullmatch(pattern, path) for hosts, pattern in _PUBLIC_PATHS):
        return cleaned
    return None


# Extractor text can include redirects and bare domains that the input parser
# deliberately ignores. Match the entire URL before inspecting its destination.
_DESCRIPTION_URL = re.compile(
    r"(?:https?://|//|(?<![\w.-])(?:[\w-]{1,63}\.)+[a-z]{2,63}(?=[/?#]))"
    r"""[^\s<>"«»]+""",
    re.IGNORECASE,
)


def public_description(text: str | None) -> str:
    """Keep punctuation around links while removing unverified destinations."""
    def replace(match: re.Match) -> str:
        value = match[0]
        address = value.rstrip(_TRAILING_URL_CHARS)
        safe = public_source_url(address.removeprefix("//"))
        return (safe or "") + value[len(address):]

    return _DESCRIPTION_URL.sub(replace, text or "").strip()


def is_source_host(host: str) -> bool:
    return host.lower().rstrip(".") in _SUPPORTED_HOSTS


def _share_hosts(host: str, path: str) -> set[str] | None:
    if host == "pin.it":
        return {"pin.it", "pinterest.com", "www.pinterest.com", "ru.pinterest.com"}
    if host in _THREADS_HOSTS and path.startswith(("/share/", "/t/")):
        return _THREADS_HOSTS
    return None


def _resolve_share(url: str, hosts: set[str]) -> str:
    """Only request known share routes and validate each hop before following it."""
    current = url
    seen = set()
    for _ in range(3):
        if current in seen or not is_downloadable_video_url(current):
            break
        seen.add(current)
        try:
            response = requests.head(current, allow_redirects=False, timeout=(2, 2))
            location = response.headers.get("Location")
            if response.status_code not in {301, 302, 303, 307, 308} or not location:
                break
            current = clean_video_url(urljoin(current, location))
            target = urlsplit(current)
        except (ValueError, requests.RequestException):
            break
        if target.hostname not in hosts:
            break
        if public_source_url(current):
            return current
        if not _share_hosts(target.hostname, target.path):
            break
    # The downloader may still support the short form. It cannot be published.
    return url


def canonicalize_video_url(url: str) -> str:
    """Resolve supported share links for downloading, independently of publication."""
    cleaned = clean_video_url(url)
    parts = urlsplit(cleaned)
    hosts = _share_hosts(parts.hostname, parts.path)
    if hosts:
        return _resolve_share(cleaned, hosts)
    if parts.hostname not in _TIKTOK_HOSTS or (
        parts.hostname not in _SHORT_LINK_HOSTS and not parts.path.startswith("/t/")
    ):
        return cleaned

    current = cleaned
    for _ in range(3):
        extractor = TiktokVmpostExtractor.from_url(current)
        if extractor is None:
            break
        queued_url: str | None = None
        try:
            for message in extractor:
                if message[0] == GalleryMessage.Queue:
                    queued_url = str(message[1])
                    break
        except Exception:
            break
        if not queued_url:
            break
        current = clean_video_url(queued_url)
        if urlsplit(current).hostname not in _TIKTOK_HOSTS:
            break
        if public_source_url(current):
            return current
        if urlsplit(current).hostname not in _SHORT_LINK_HOSTS:
            break
    return cleaned


def cache_media_id(url: str) -> str | None:
    """Compatibility wrapper; provider-aware identity lives in media_cache."""
    from services.media_cache import cache_media_identity

    identity = cache_media_identity(url)
    return identity.media_id if identity is not None else None


def find_video_url(text: str, *, allow_youtube: bool = True) -> str | None:
    for match in SUPPORTED_URL_RE.finditer(text):
        try:
            url = clean_video_url(match.group(0))
        except ValueError:
            continue
        if not allow_youtube and urlsplit(url).hostname in _YOUTUBE_HOSTS | {"youtu.be"}:
            continue
        if is_downloadable_video_url(url):
            return url
    return None


def is_downloadable_video_url(url: str) -> bool:
    """Проверяет без сети, что ссылка указывает на конкретную публикацию."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    query = parse_qs(parts.query)
    path = parts.path.rstrip("/")
    if host in _YOUTUBE_HOSTS and path == "/watch":
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", query.get("v", [""])[0]))
    return any(
        host in hosts and re.fullmatch(pattern, parts.path)
        for hosts, pattern in _MEDIA_PATHS
    )


def is_threads_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.hostname in _THREADS_HOSTS
            and parts.username is None
            and parts.port is None
        )
    except ValueError:
        return False


def uses_post_downloader(url: str) -> bool:
    """Определяет ссылки, из которых нужно извлечь вложения публикации."""
    parts = urlsplit(url)
    if parts.hostname in _TIKTOK_HOSTS:
        return "/photo/" in parts.path
    if parts.hostname in _INSTAGRAM_HOSTS:
        return parts.path.startswith(("/p/", "/tv/"))
    return parts.hostname in _SUPPORTED_HOSTS


def is_partial_video_url(text: str) -> bool:
    """True, если текст похож на ещё не дописанную ссылку на поддерживаемую публикацию."""
    text = text.strip().lower()
    return bool(text) and any(prefix.startswith(text) for prefix in _URL_PREFIXES)

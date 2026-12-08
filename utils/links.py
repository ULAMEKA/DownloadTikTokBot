import html
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from gallery_dl.extractor.message import Message as GalleryMessage
from gallery_dl.extractor.tiktok import TiktokVmpostExtractor


_TRAILING_URL_CHARS = ".,!?;:)]}>\"'»…"
_SHORT_LINK_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}
_TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", *_SHORT_LINK_HOSTS}
_INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"}
_THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
_MEDIA_PATHS: tuple[tuple[set[str], str], ...] = (
    (_SHORT_LINK_HOSTS, r"/[\w-]+/?"),
    (_TIKTOK_HOSTS, r"/(?:(?:(?:@[^/]+|share)/)?(?:video|photo)/[0-9]+|(?:t|embed(?:/v2)?)/[\w-]+)/?"),
    (_INSTAGRAM_HOSTS, r"/(?:p|reels?|tv)/[A-Za-z0-9_-]+/?"),
    (
        {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"},
        r"/(?:(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+(?:/(?:photo|video)/[0-9]+)?"
        r"|i/spaces/[A-Za-z0-9]{13})/?",
    ),
    (_THREADS_HOSTS, r"/(?:@[A-Za-z0-9_.]+/post|t|share)/[A-Za-z0-9_-]+/?"),
    (_YOUTUBE_HOSTS, r"/(?:shorts|live|embed)/[A-Za-z0-9_-]{11}/?"),
    ({"youtu.be"}, r"/[A-Za-z0-9_-]{11}/?"),
    (
        _FACEBOOK_HOSTS,
        r"/(?:(?:reel|videos)/[0-9]+|share/(?:r/|v/|p/)?[\w-]+|"
        r"[^/]+/(?:videos/(?:[^/]+/)?[0-9]+|posts/[\w.-]+|photos/(?:[^/]+/)*[0-9]+))/?",
    ),
    ({"fb.watch"}, r"/[\w-]+/?"),
    (
        {"reddit.com", "www.reddit.com", "old.reddit.com"},
        r"/(?:(?:r/[^/]+/|user/[^/]+/)?comments/[a-z0-9]+(?:/[^/]+)?|"
        r"gallery/[a-z0-9]+|(?:r|u|user)/[^/]+/s/[A-Za-z0-9]+)/?",
    ),
    ({"redd.it", "v.redd.it"}, r"/[a-z0-9]+/?"),
    ({"i.redd.it"}, r"/[\w.-]+"),
    (
        {"vk.com", "www.vk.com", "m.vk.com", "vkvideo.ru", "www.vkvideo.ru"},
        r"/(?:video|clip)-?[0-9]+_[0-9]+/?",
    ),
    ({"pinterest.com", "www.pinterest.com", "ru.pinterest.com"}, r"/pin/(?:[\w-]+--)?[0-9]+/?"),
    ({"pin.it"}, r"/[\w-]+/?"),
    ({"bsky.app"}, r"/profile/(?:[\w.-]+|did:plc:[a-z0-9]+)/post/[a-z0-9]+/?"),
    ({"vimeo.com", "www.vimeo.com", "player.vimeo.com"}, r"/(?:video/)?[0-9]+(?:/[\w-]+)?/?"),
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
    elif host in _FACEBOOK_HOSTS and path.rstrip("/") in {"/watch", "/photo", "/photo.php"}:
        query_keys = ("v",) if path.rstrip("/") == "/watch" else ("fbid",)
    elif host == "player.vimeo.com":
        query_keys = ("h",)
    else:
        query_keys = ()
    cleaned_query = urlencode({key: query[key][0] for key in query_keys if key in query})
    if host in _THREADS_HOSTS:
        host = "www.threads.com"
    return urlunsplit(("https", host, path, cleaned_query, ""))


def canonicalize_video_url(url: str) -> str:
    """Разворачивает короткую TikTok-ссылку и возвращает очищенный URL."""
    cleaned = clean_video_url(url)
    parts = urlsplit(cleaned)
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
        if urlsplit(current).hostname not in _SHORT_LINK_HOSTS:
            return current
    return cleaned


def cache_media_id(url: str) -> str | None:
    """Compatibility wrapper; provider-aware identity lives in media_cache."""
    from services.media_cache import cache_media_identity

    identity = cache_media_identity(url)
    return identity.media_id if identity is not None else None


def find_video_url(text: str) -> str | None:
    for match in SUPPORTED_URL_RE.finditer(text):
        try:
            url = clean_video_url(match.group(0))
        except ValueError:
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
    if host in _FACEBOOK_HOSTS and path in {"/watch", "/photo", "/photo.php"}:
        key = "v" if path == "/watch" else "fbid"
        return bool(re.fullmatch(r"[0-9]+", query.get(key, [""])[0]))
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

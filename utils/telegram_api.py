import os
from urllib.parse import urlsplit

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer


LOCAL_BOT_API_URL = os.getenv("TELEGRAM_BOT_API_URL", "").strip().rstrip("/")
MAX_TELEGRAM_UPLOAD_BYTES = 2_000_000_000 if LOCAL_BOT_API_URL else 48_000_000
MAX_SOURCE_VIDEO_BYTES = 5_000_000_000 if LOCAL_BOT_API_URL else 1_000_000_000
LOCAL_UPLOAD_TIMEOUT_SECONDS = 3600


def create_bot_api_session(base_url: str = LOCAL_BOT_API_URL) -> AiohttpSession | None:
    if not base_url:
        return None

    url = urlsplit(base_url)
    if (
        url.scheme not in {"http", "https"} or not url.hostname
        or url.username is not None or url.query or url.fragment
    ):
        raise ValueError("TELEGRAM_BOT_API_URL должен быть базовым HTTP(S)-адресом Bot API")
    return AiohttpSession(api=TelegramAPIServer.from_base(base_url.rstrip("/"), is_local=True))

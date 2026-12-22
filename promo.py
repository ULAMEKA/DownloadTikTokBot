"""Общий рекламный текст и заглушка бота."""

from pathlib import Path

AD_DISPLAY_SECONDS = 5
BOT_USERNAME = "@dwlttbot"
BOT_PROMO_HTML = (
    f"💡 В любом чате введите: <code>{BOT_USERNAME} *ссылка*</code> — "
    "и материал отправится прямо в чат"
)
TELEGRAM_PROFILE = "@polarisim"
TELEGRAM_PROFILE_LINK = '<a href="tg://resolve?domain=polarisim">@polarisim</a>'
AD_PLACEHOLDER_HTML = f"Здесь могла быть ваша реклама. Заказать - {TELEGRAM_PROFILE_LINK}"
AD_PLACEHOLDER_ANIMATION = Path(__file__).parent / "assets" / "video_loading_minimal.gif"
AD_PLACEHOLDER_ANIMATION_FILE_ID_PATH = (
    Path(__file__).parent / "assets" / "video_loading_minimal.file_id"
)
try:
    AD_PLACEHOLDER_ANIMATION_FILE_ID = (
        AD_PLACEHOLDER_ANIMATION_FILE_ID_PATH.read_text(encoding="utf-8").strip()
        or None
    )
except FileNotFoundError:
    AD_PLACEHOLDER_ANIMATION_FILE_ID = None


def loading_placeholder_caption(position: int | None = None) -> str:
    queue_position = (
        f"\nВаша позиция в очереди: <b>{position}</b>"
        if position is not None
        else ""
    )
    return (
        f"⏳ <b>Загружаю материалы…</b>{queue_position}\n\n"
        f"{AD_PLACEHOLDER_HTML}\n\n{BOT_PROMO_HTML}"
    )

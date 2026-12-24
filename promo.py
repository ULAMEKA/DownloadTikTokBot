"""Общий рекламный текст и заглушка бота."""

from pathlib import Path
import secrets
import time
from collections import OrderedDict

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


def campaign_caption(campaign, position=None):
    from html import escape
    if not campaign:
        return loading_placeholder_caption(position)
    queue_position = f'\nВаша позиция в очереди: <b>{position}</b>' if position is not None else ''
    return f'⏳ <b>Загружаю материалы…</b>{queue_position}\n\n{escape(campaign["text"])}\n\n{BOT_PROMO_HTML}'


campaigns_enabled = False
_cta_tokens = OrderedDict()


def _cta_token(campaign):
    if "_cta" not in campaign:
        campaign["_cta"] = secrets.token_urlsafe(16)
        _cta_tokens[campaign["_cta"]] = (time.monotonic() + 3600, campaign["id"], campaign["cta_url"])
        while len(_cta_tokens) > 4096:
            _cta_tokens.popitem(last=False)
    return campaign["_cta"]


def consume_cta(token):
    from services import campaigns
    item = _cta_tokens.pop(token, None)
    if not item or item[0] <= time.monotonic():
        return None
    ad = campaigns.get_campaign(item[1])
    if ad and ad["enabled"] and ad["cta_url"] == item[2]:
        return ad
    return None


def campaign_markup(campaign, *, inline=False):
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    rows = []
    if campaign and campaign.get('cta_text') and campaign.get('cta_url'):
        rows.append([InlineKeyboardButton(text=campaign['cta_text'], callback_data=f'ad:click:{_cta_token(campaign)}')])
    if inline:
        rows.append([InlineKeyboardButton(text='⏳ Загружается…', callback_data='inline_loading')])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None



_ad_reservations = {}


def select_campaign():
    if not campaigns_enabled:
        return None
    import logging
    from services import campaigns
    try:
        campaign = campaigns.next_campaign(_ad_reservations)
        if campaign:
            _ad_reservations[campaign["id"]] = _ad_reservations.get(campaign["id"], 0) + 1
            campaign["_reserved"] = True
        return campaign
    except Exception:
        logging.exception('Не удалось выбрать рекламную кампанию')
        return None


def release_campaign(campaign):
    if campaign and campaign.pop('_reserved', False):
        campaign_id = campaign['id']
        remaining = _ad_reservations.get(campaign_id, 0) - 1
        if remaining > 0:
            _ad_reservations[campaign_id] = remaining
        else:
            _ad_reservations.pop(campaign_id, None)


def count_campaign_impression(campaign):
    import logging
    from services import campaigns
    if campaign:
        try:
            campaigns.record_impression(campaign['id'])
        except Exception:
            logging.exception('Не удалось записать рекламный показ')
        finally:
            release_campaign(campaign)

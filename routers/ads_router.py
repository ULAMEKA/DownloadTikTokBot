"""Private campaign administration and anonymous CTA interaction counter."""
from datetime import date
from urllib.parse import urlparse
from aiogram import Router, F, Bot
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup
from services import admin_access, campaigns
from promo import campaign_caption, consume_cta

ads_router = Router()

class AdForm(StatesGroup):
    text = State()
    media = State()
    cta = State()
    dates = State()
    limit = State()


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=c)] for t, c in rows])


async def authorized(event):
    user = event.from_user
    private = (event.message and event.message.chat.type == 'private') if isinstance(event, CallbackQuery) else event.chat.type == 'private'
    if not user or not private or not await admin_access.is_admin(user.id):
        if isinstance(event, CallbackQuery):
            await event.answer('Доступ запрещён', show_alert=True)
        return False
    return True


async def home(message):
    rows = [('➕ Создать кампанию', 'ads:new')]
    for ad in campaigns.list_campaigns():
        rows.append((f'{"🟢" if ad["enabled"] else "⚪"} #{ad["id"]} {ad["text"][:30]}', f'ads:view:{ad["id"]}'))
    rows.append(('⬅️ Админ-панель', 'adm:home'))
    await message.answer('📣 Рекламные кампании\nПоказы и нажатия считаются без данных пользователей.', reply_markup=keyboard(rows))


@ads_router.callback_query(F.data == 'ads:home')
async def ads_home(callback: CallbackQuery, state: FSMContext):
    if not await authorized(callback): return
    await state.clear()
    await callback.answer()
    await home(callback.message)


@ads_router.callback_query(F.data == 'ads:new')
async def ads_new(callback: CallbackQuery, state: FSMContext):
    if not await authorized(callback): return
    await state.clear()
    await state.set_state(AdForm.text)
    await callback.answer()
    await callback.message.answer('Введите текст рекламы (до 700 символов). /cancel — отмена.')


@ads_router.message(Command('cancel'), AdForm())
async def cancel(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    await state.clear()
    await message.answer('Создание отменено.')
    await home(message)


@ads_router.message(AdForm.text)
async def ad_text(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    if not message.text or len(message.text) > 700:
        return await message.answer('Введите текст до 700 символов.')
    await state.update_data(text=message.text)
    await state.set_state(AdForm.media)
    await message.answer('Отправьте фото, GIF или видео для рекламы; либо «-» для стандартной анимации.')


@ads_router.message(AdForm.media)
async def ad_media(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    kind, file_id = None, None
    if message.photo: kind, file_id = 'photo', message.photo[-1].file_id
    elif message.animation: kind, file_id = 'animation', message.animation.file_id
    elif message.video: kind, file_id = 'video', message.video.file_id
    elif message.text != '-': return await message.answer('Отправьте фото, GIF, видео или «-».')
    await state.update_data(media_type=kind, media_id=file_id)
    await state.set_state(AdForm.cta)
    await message.answer('Кнопка: отправьте название и ссылку через перенос строки, либо «-» без кнопки.')


@ads_router.message(AdForm.cta)
async def ad_cta(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    text, url = None, None
    if message.text != '-':
        parts = (message.text or '').splitlines()
        if len(parts) != 2 or not (1 <= len(parts[0]) <= 64) or len(parts[1]) > 1024 or urlparse(parts[1]).scheme not in ('http', 'https') or not urlparse(parts[1]).netloc:
            return await message.answer('Нужны название кнопки и ссылка https://… на двух строках, либо «-».')
        text, url = parts
    await state.update_data(cta_text=text, cta_url=url)
    await state.set_state(AdForm.dates)
    await message.answer('Период включительно в UTC: ГГГГ-ММ-ДД ГГГГ-ММ-ДД, либо «-» без ограничений.')


@ads_router.message(AdForm.dates)
async def ad_dates(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    starts = ends = None
    if message.text != '-':
        try:
            starts, ends = (message.text or '').split()
            if date.fromisoformat(starts) > date.fromisoformat(ends): raise ValueError()
            if len(starts) != 10 or len(ends) != 10: raise ValueError()
        except ValueError:
            return await message.answer('Укажите две даты ГГГГ-ММ-ДД или «-».')
    await state.update_data(starts=starts, ends=ends)
    await state.set_state(AdForm.limit)
    await message.answer('Максимум показов: положительное число или «-» без ограничения.')


@ads_router.message(AdForm.limit)
async def ad_limit(message: Message, state: FSMContext):
    if not await authorized(message):
        await state.clear()
        return
    limit = None
    if message.text != '-':
        try:
            limit = int(message.text or '')
            if not 0 < limit <= 2_000_000_000: raise ValueError()
        except ValueError:
            return await message.answer('Введите положительное число или «-».')
    data = await state.get_data()
    campaign_id = data.pop('campaign_id', None)
    if campaign_id is None:
        campaign_id = campaigns.create_campaign(**data, limit=limit)
        result = 'создана выключенной'
    else:
        campaigns.update_campaign(campaign_id, **data, limit=limit)
        result = 'обновлена'
    await state.clear()
    await message.answer(f'Кампания #{campaign_id} {result}.', reply_markup=keyboard([('Открыть', f'ads:view:{campaign_id}'), ('К списку', 'ads:home')]))


@ads_router.callback_query(F.data.startswith('ads:view:'))
async def ad_view(callback: CallbackQuery):
    if not await authorized(callback): return
    try: ad = campaigns.get_campaign(int(callback.data.rsplit(':', 1)[1]))
    except ValueError: ad = None
    if not ad: return await callback.answer('Кампания не найдена', show_alert=True)
    await callback.answer()
    rate = campaigns.ctr(ad)
    ctr_text = f'{rate:.1f}%' if rate is not None else '—'
    await callback.message.answer(
        f'Кампания #{ad["id"]}\nСтатус: {"включена" if ad["enabled"] else "выключена"}\n'
        f'Период UTC: {ad["starts"] or "—"} — {ad["ends"] or "—"}\n'
        f'Показы: {ad["impressions"]} / {ad["impression_limit"] or "∞"}\n'
        f'Нажатия кнопки: {ad["clicks"]} (не внешние посещения)\n'
        f'CTR: {ctr_text} (нажатия / показы)',
        reply_markup=keyboard([('Выключить' if ad['enabled'] else 'Включить', f'ads:toggle:{ad["id"]}'), ('Предпросмотр', f'ads:preview:{ad["id"]}'), ('Изменить', f'ads:edit:{ad["id"]}'), ('Удалить', f'ads:delete:{ad["id"]}'), ('⬅️ К списку', 'ads:home')]))


@ads_router.callback_query(F.data.startswith('ads:toggle:'))
async def ad_toggle(callback: CallbackQuery):
    if not await authorized(callback): return
    try: ad = campaigns.get_campaign(int(callback.data.rsplit(':', 1)[1]))
    except ValueError: ad = None
    if not ad: return await callback.answer('Кампания не найдена', show_alert=True)
    campaigns.set_enabled(ad['id'], not ad['enabled'])
    await callback.answer('Статус изменён')
    await home(callback.message)


@ads_router.callback_query(F.data.startswith('ads:edit:'))
async def ad_edit(callback: CallbackQuery, state: FSMContext):
    if not await authorized(callback): return
    try: ad = campaigns.get_campaign(int(callback.data.rsplit(':', 1)[1]))
    except ValueError: ad = None
    if not ad: return await callback.answer('Кампания не найдена', show_alert=True)
    await state.clear()
    await state.update_data(campaign_id=ad['id'])
    await state.set_state(AdForm.text)
    await callback.answer()
    await callback.message.answer('Введите новый текст (до 700 символов). Все параметры будут запрошены заново. /cancel — отмена.')


@ads_router.callback_query(F.data.startswith('ads:delete:'))
async def ad_delete_confirm(callback: CallbackQuery):
    if not await authorized(callback): return
    try: ad = campaigns.get_campaign(int(callback.data.rsplit(':', 1)[1]))
    except ValueError: ad = None
    if not ad: return await callback.answer('Кампания не найдена', show_alert=True)
    await callback.answer()
    await callback.message.answer('Удалить кампанию и её счётчики?', reply_markup=keyboard([('Да, удалить', f'ads:delete_confirm:{ad["id"]}'), ('Отмена', f'ads:view:{ad["id"]}')]))


@ads_router.callback_query(F.data.startswith('ads:delete_confirm:'))
async def ad_delete(callback: CallbackQuery):
    if not await authorized(callback): return
    try: campaign_id = int(callback.data.rsplit(':', 1)[1])
    except ValueError: return await callback.answer('Некорректная кампания', show_alert=True)
    campaigns.delete_campaign(campaign_id)
    await callback.answer('Удалено')
    await home(callback.message)


@ads_router.callback_query(F.data.startswith('ads:preview:'))
async def ad_preview(callback: CallbackQuery):
    if not await authorized(callback): return
    try: ad = campaigns.get_campaign(int(callback.data.rsplit(':', 1)[1]))
    except ValueError: ad = None
    if not ad: return await callback.answer('Кампания не найдена', show_alert=True)
    await callback.answer()
    from aiogram.types import FSInputFile
    from promo import AD_PLACEHOLDER_ANIMATION, AD_PLACEHOLDER_ANIMATION_FILE_ID
    media = ad['media_id'] or AD_PLACEHOLDER_ANIMATION_FILE_ID or FSInputFile(AD_PLACEHOLDER_ANIMATION)
    method = getattr(callback.message, 'answer_' + (ad['media_type'] or 'animation'))
    preview_markup = None
    if ad['cta_text'] and ad['cta_url']:
        preview_markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=ad['cta_text'], url=ad['cta_url'])]])
    await method(media, caption=campaign_caption(ad, 1), parse_mode='HTML', reply_markup=preview_markup)


@ads_router.callback_query(F.data.startswith('ad:click:'))
async def ad_click(callback: CallbackQuery, bot: Bot):
    ad = consume_cta(callback.data.rsplit(':', 1)[1])
    if not ad or not ad['cta_url']: return await callback.answer('Ссылка недоступна', show_alert=True)
    campaigns.record_click(ad['id'])
    try:
        await bot.send_message(callback.from_user.id, 'Ссылка рекламодателя:', reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=ad['cta_text'], url=ad['cta_url'])]]))
        await callback.answer('Ссылка отправлена в личные сообщения')
    except Exception:
        await callback.answer(ad['cta_url'][:180], show_alert=True)

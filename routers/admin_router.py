"""Private Telegram administration dashboard."""
from datetime import date, datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.exceptions import TelegramBadRequest

from services import admin_access, settings

admin_router = Router(name='admin_dashboard')


class AdminInput(StatesGroup):
    period = State()
    grant = State()
    revoke = State()


SECTIONS = {
    'home': 'Главная', 'audience': 'Аудитория', 'downloads': 'Загрузки',
    'platforms': 'Площадки', 'features': 'Функции', 'errors': 'Ошибки',
    'performance': 'Производительность', 'chart': 'Динамика', 'inline': 'Inline',
}
PLATFORM_NAMES = {**settings.PLATFORMS, 'telegram': 'Telegram', 'other': 'Другое'}
PLATFORMS = tuple(PLATFORM_NAMES)
PERIOD_LABELS = {'today': 'Сегодня', 'yesterday': 'Вчера', '7': '7 дней', '30': '30 дней', '90': '90 дней', 'all': 'Всё время', 'custom': 'Свой период'}


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


async def _authorized(user_id: int | None, chat_type: str | None) -> bool:
    return bool(user_id and chat_type == 'private' and await admin_access.is_admin(user_id))


def parse_custom_period(text: str) -> tuple[date, date]:
    parts = text.strip().split()
    if len(parts) != 2:
        raise ValueError('Ожидаются две даты')
    start, end = (date.fromisoformat(part) for part in parts)
    if start > end:
        raise ValueError('Начало позже конца')
    return start, end


def _period(data: dict) -> tuple[date | None, date]:
    today = datetime.now(timezone.utc).date()
    value = data.get('admin_period', 'today')
    if value == 'custom':
        return date.fromisoformat(data['admin_start']), date.fromisoformat(data['admin_end'])
    if value == 'all':
        return None, today
    if value == 'yesterday':
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if value in {'7', '30', '90'}:
        return today - timedelta(days=int(value) - 1), today
    return today, today


def _keyboard(section: str, data: dict, owner: bool) -> InlineKeyboardMarkup:
    rows = [
        [_button('🏠 Главная', 'adm:home'), _button('👥 Аудитория', 'adm:audience'), _button('📥 Загрузки', 'adm:downloads')],
        [_button('🌐 Площадки', 'adm:platforms'), _button('🧩 Функции', 'adm:features'), _button('⚠️ Ошибки', 'adm:errors')],
        [_button('⏱ Скорость', 'adm:performance'), _button('📈 Динамика', 'adm:chart'), _button('🔎 Inline', 'adm:inline')],
    ]
    if section == 'platforms' or section.startswith('platform_'):
        rows.extend([[_button(PLATFORM_NAMES[name], 'adm:platform_' + name) for name in PLATFORMS[i:i+3]] for i in range(0, len(PLATFORMS), 3)])
    period = data.get('admin_period', 'today')
    for choices in (('today', 'yesterday', '7'), ('30', '90', 'all'), ('custom',)):
        rows.append([_button(('✓ ' if period == choice else '') + PERIOD_LABELS[choice], 'adm:period:' + choice) for choice in choices])
    rows.append([_button(('✓ ' if data.get('admin_compare', False) else '') + 'Сравнение', 'adm:compare'), _button('🔄 Обновить', 'adm:refresh'), _button('📄 CSV', 'adm:csv')])
    rows.append([_button('🔔 Подписки', 'adm:subscriptions'), _button('🖥 Сервер и очередь', 'ops:home')])
    rows.append([_button('⚙️ Настройки', 'cfg:home'), _button('📣 Кампании', 'ads:home')])
    if owner:
        rows.append([_button('🔐 Администраторы', 'adm:admins')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(message: Message, state: FSMContext, section: str, *, edit: bool = True) -> None:
    from services import reports
    data = await state.get_data()
    start, end = _period(data)
    text = await reports.render(section, start, end, compare=bool(data.get('admin_compare', False)))
    if section == 'home':
        from services import monitor
        text += '\n\n' + str(await monitor.summary())
    # Telegram message limit; keep room for monitoring summary.
    text = text[:4000]
    markup = _keyboard(section, data, message.chat.id == admin_access.OWNER_ID)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup, parse_mode=None)
        except TelegramBadRequest as exc:
            if 'message is not modified' not in str(exc).lower():
                raise
    else:
        await message.answer(text, reply_markup=markup, parse_mode=None)


@admin_router.message(Command('admin'))
async def admin_command(message: Message, state: FSMContext) -> None:
    if not await _authorized(message.from_user.id if message.from_user else None, message.chat.type):
        return
    await state.clear()
    await state.update_data(admin_section='home')
    await _show(message, state, 'home', edit=False)


@admin_router.message(Command('cancel'), StateFilter(AdminInput.period, AdminInput.grant, AdminInput.revoke))
async def cancel_input(message: Message, state: FSMContext) -> None:
    if not await _authorized(message.from_user.id if message.from_user else None, message.chat.type):
        await state.clear()
        return
    await state.set_state(None)
    await message.answer('Действие отменено.')
    data = await state.get_data()
    await _show(message, state, data.get('admin_section', 'home'), edit=False)


@admin_router.callback_query(F.data.startswith('adm:'))
async def admin_callback(callback: CallbackQuery, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message) or not await _authorized(callback.from_user.id, message.chat.type):
        await callback.answer()
        return
    action = callback.data[4:]
    data = await state.get_data()
    section = data.get('admin_section', 'home')
    await callback.answer()
    await state.set_state(None)
    if action in SECTIONS or (action.startswith('platform_') and action[9:] in PLATFORMS):
        section = action
        await state.set_state(None)
        await state.update_data(admin_section=section)
    elif action.startswith('period:'):
        value = action[7:]
        if value not in PERIOD_LABELS:
            return
        if value == 'custom':
            await state.set_state(AdminInput.period)
            await message.answer('Введите начальную и конечную даты UTC включительно: ГГГГ-ММ-ДД ГГГГ-ММ-ДД. Отмена: /cancel')
            return
        await state.set_state(None)
        await state.update_data(admin_period=value)
    elif action == 'compare':
        await state.update_data(admin_compare=not bool(data.get('admin_compare', False)))
    elif action == 'csv':
        from services import reports
        start, end = _period(data)
        content = await reports.export_csv(start, end)
        await message.answer_document(BufferedInputFile(content, filename='report.csv'), caption='Отчёт за выбранный период (UTC).')
        return
    elif action == 'subscriptions':
        rows = []
        for period, label in (('daily', 'Ежедневно'), ('weekly', 'Еженедельно'), ('alerts', 'Оповещения')):
            enabled = callback.from_user.id in await admin_access.subscribers(period)
            rows.append([_button(('✅ ' if enabled else '▫️ ') + label, 'adm:sub:' + period)])
        rows.append([_button('Назад', 'adm:home')])
        await message.edit_text('Подписки на отчёты и оповещения:', reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)
        return
    elif action.startswith('sub:'):
        period = action[4:]
        if period not in admin_access.PERIODS:
            return
        enabled = callback.from_user.id in await admin_access.subscribers(period)
        await admin_access.set_subscription(callback.from_user.id, period, not enabled)
        rows = []
        for name, label in (('daily', 'Ежедневно'), ('weekly', 'Еженедельно'), ('alerts', 'Оповещения')):
            active = callback.from_user.id in await admin_access.subscribers(name)
            rows.append([_button(('✅ ' if active else '▫️ ') + label, 'adm:sub:' + name)])
        rows.append([_button('Назад', 'adm:home')])
        await message.edit_text('Подписки на отчёты и оповещения:', reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)
        return
    elif action == 'admins' and callback.from_user.id == admin_access.OWNER_ID:
        ids = await admin_access.list_admins()
        rows = [[_button('Добавить', 'adm:grant'), _button('Удалить', 'adm:revoke')], [_button('Назад', 'adm:home')]]
        await message.edit_text('Администраторы:\n' + '\n'.join(map(str, ids)), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)
        return
    elif action in {'grant', 'revoke'} and callback.from_user.id == admin_access.OWNER_ID:
        await state.set_state(AdminInput.grant if action == 'grant' else AdminInput.revoke)
        await message.answer('Введите числовой Telegram ID. Отмена: /cancel')
        return
    elif action != 'refresh':
        return
    await _show(message, state, section)


@admin_router.message(StateFilter(AdminInput.period, AdminInput.grant, AdminInput.revoke))
async def admin_input(message: Message, state: FSMContext) -> None:
    uid = message.from_user.id if message.from_user else None
    if not await _authorized(uid, message.chat.type):
        await state.clear()
        return
    current = await state.get_state()
    if current == AdminInput.period.state:
        try:
            start, end = parse_custom_period(message.text or '')
        except ValueError:
            await message.answer('Неверные даты. Введите ГГГГ-ММ-ДД ГГГГ-ММ-ДД или /cancel.')
            return
        await state.update_data(admin_period='custom', admin_start=start.isoformat(), admin_end=end.isoformat())
    else:
        if uid != admin_access.OWNER_ID:
            await state.clear()
            return
        raw = (message.text or '').strip()
        if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) < 2**63:
            await message.answer('Нужен положительный числовой Telegram ID или /cancel.')
            return
        if current == AdminInput.grant.state:
            result = await admin_access.grant(uid, int(raw))
        else:
            result = await admin_access.revoke(uid, int(raw))
        await message.answer('Готово.' if result else 'Изменить доступ не удалось.')
    await state.set_state(None)
    data = await state.get_data()
    await _show(message, state, data.get('admin_section', 'home'), edit=False)

"""Private operational controls for the polling bot."""
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from services import admin_access, monitor, settings

operations_router = Router(name="operations")


class Notice(StatesGroup):
    text = State()


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
        for row in rows
    ])


def config_rows():
    rows = []
    for key, label in settings.SWITCHES.items():
        enabled = settings.get(key)
        next_value = int(not enabled)
        row = [(("🟢 " if enabled else "⚪ ") + label, f"cfg:set:{key}:{next_value}")]
        if key in settings.PLATFORMS:
            row.append(("Сообщение", "cfg:notice:" + key))
        rows.append(row)
    for key, (label, _, _) in settings.LIMITS.items():
        rows.append([(f"{label} · {settings.get(key)}", "cfg:limit:" + key)])
    return rows


@operations_router.callback_query(F.data.startswith(("ops:", "cfg:")))
async def controls(callback: CallbackQuery, state: FSMContext):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != "private" or not await admin_access.is_admin(callback.from_user.id):
        await callback.answer()
        return
    await callback.answer()
    await state.set_state(None)
    action = callback.data
    rows = []
    if action.startswith("ops:"):
        if action == "ops:confirm":
            text = "Удалить устаревшие временные файлы старше суток?"
            rows = [[("Подтвердить очистку", "ops:clean")]]
        elif action == "ops:check":
            text = await monitor.availability()
        elif action == "ops:clean":
            text = await monitor.cleanup()
        else:
            text = await monitor.details()
            rows = [[("Проверить площадки", "ops:check"), ("Очистка", "ops:confirm")]]
        rows.append([("Обновить состояние", "ops:home")])
    else:
        key = action.split(":")[-1]
        if action.startswith("cfg:limit:") and key in settings.LIMITS:
            label, choices, _ = settings.LIMITS[key]
            text = f"{label} · сейчас {settings.get(key)}"
            buttons = [(str(n), f"cfg:set:{key}:{n}") for n in choices]
            rows = [buttons[i:i+4] for i in range(0, len(buttons), 4)]
        elif action.startswith("cfg:notice:") and key in settings.PLATFORMS:
            await state.update_data(notice_platform=key)
            await state.set_state(Notice.text)
            current = settings.values.get("notice_" + key) or "стандартное"
            text = (f"{settings.PLATFORMS[key]} · сообщение при отключении\nСейчас — {current}\n\n"
                    "Пришлите текст до 180 символов или «-» для сброса. /cancel для отмены.")
        else:
            if action.startswith("cfg:set:"):
                parts = action.split(":")
                if len(parts) != 4 or not parts[3].isdecimal():
                    return
                key, raw = parts[2], int(parts[3])
                if key in settings.SWITCHES and raw in (0, 1):
                    settings.change(key, bool(raw))
                elif key in settings.LIMITS and raw in settings.LIMITS[key][1]:
                    settings.change(key, raw)
                else:
                    return
            text = "Настройки бота\n🟢 Включено   ⚪ Выключено\nИзменения применяются сразу."
            rows = config_rows()
        if not rows or action.startswith("cfg:limit:"):
            rows.append([("Назад", "cfg:home")])
    rows.append([("🏠 Главная", "adm:home")])
    try:
        await message.edit_text(text, reply_markup=keyboard(rows), parse_mode=None)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@operations_router.message(Notice.text)
async def save_notice(message: Message, state: FSMContext):
    if message.chat.type != "private" or not message.from_user or not await admin_access.is_admin(message.from_user.id):
        await state.clear()
        return
    key = (await state.get_data()).get("notice_platform")
    text = (message.text or "").strip()
    if text != "/cancel" and key in settings.PLATFORMS:
        if not 1 <= len(text) <= 180:
            await message.answer("Пришлите от 1 до 180 символов.")
            return
        settings.change("notice_" + key, "" if text == "-" else text)
    await state.set_state(None)
    await message.answer("Отменено." if text == "/cancel" else "Сообщение сохранено.",
                         reply_markup=keyboard([[("Настройки", "cfg:home")]]))

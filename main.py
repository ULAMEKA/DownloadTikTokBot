import asyncio
import logging
import os
import promo

from dotenv import load_dotenv
load_dotenv()

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from handlers.link import link
from handlers.telegram_media import router as telegram_media_router
from middleware.activity import ActivityMiddleware
from routers.admin_router import admin_router
from routers.ads_router import ads_router
from routers.operations_router import operations_router
from services import analytics, monitor, settings, telemetry
from middleware.db_session import DBSessionMiddleware
from db.models import AlbumCache
from db.session import engine
from routers.command_router import commands_router
from routers.inline_router import inline_router
from services.queue import process_queue, scrub_finished_music_requests
from utils.logging_config import configure_logging
from utils.telegram_api import create_bot_api_session

bot = Bot(token=os.getenv('TOKEN'), session=create_bot_api_session())  # type: ignore[arg-type]
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# Middleware для сессии БД
dp.message.middleware(DBSessionMiddleware())
dp.callback_query.middleware(DBSessionMiddleware())
dp.inline_query.middleware(DBSessionMiddleware())
dp.chosen_inline_result.middleware(DBSessionMiddleware())


def _log_queue_task_exit(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logging.error("Цикл очереди остановился", exc_info=error)


def register_routes(dispatcher):
    user_routers = (commands_router, telegram_media_router, link, inline_router)
    for router in user_routers:
        for observer in (router.message, router.callback_query, router.inline_query, router.chosen_inline_result):
            observer.middleware(ActivityMiddleware())
    dispatcher.include_routers(admin_router, ads_router, operations_router, *user_routers)


async def main():
    # Схему БД создаёт отдельный скрипт init_db.py — запусти его вручную
    # перед первым стартом (или после изменения схемы). Здесь таблицы
    # считаются уже существующими.
    settings.load()
    async with engine.begin() as connection:
        await connection.run_sync(AlbumCache.__table__.create, checkfirst=True)
    await analytics.init()
    await scrub_finished_music_requests()
    telemetry.enabled = True
    promo.campaigns_enabled = True
    register_routes(dp)
    await bot.delete_webhook(drop_pending_updates=True)
    # Держим ссылку на задачу: иначе GC может собрать её, а падение останется незамеченным.
    queue_task = asyncio.create_task(process_queue(bot))
    queue_task.add_done_callback(_log_queue_task_exit)
    monitor_task = asyncio.create_task(monitor.run(bot))
    try:
        await dp.start_polling(bot)
    finally:
        for task in (queue_task, monitor_task):
            task.cancel()
        await asyncio.gather(queue_task, monitor_task, return_exceptions=True)


if __name__ == '__main__':
    configure_logging()

    try:
        asyncio.run(main())
    except Exception as e:
        logging.exception(e)

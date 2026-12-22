"""Upload the inline placeholder animation to Telegram storage once."""

import asyncio
import os

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import FSInputFile
from dotenv import load_dotenv

from promo import AD_PLACEHOLDER_HTML, AD_PLACEHOLDER_ANIMATION, AD_PLACEHOLDER_ANIMATION_FILE_ID_PATH


async def main() -> None:
    load_dotenv()
    from utils.telegram_api import create_bot_api_session

    token = os.getenv("TOKEN")
    storage_chat_id = os.getenv("STORAGE_CHAT_ID")
    if not token or not storage_chat_id:
        raise SystemExit("TOKEN and STORAGE_CHAT_ID are required")

    bot = Bot(token=token, session=create_bot_api_session())
    try:
        message = await bot.send_animation(
            chat_id=storage_chat_id,
            animation=FSInputFile(AD_PLACEHOLDER_ANIMATION),
            caption=AD_PLACEHOLDER_HTML,
            parse_mode=ParseMode.HTML,
        )
        if not message.animation:
            raise RuntimeError("Telegram did not return an animation")
        file_id = message.animation.file_id
        AD_PLACEHOLDER_ANIMATION_FILE_ID_PATH.write_text(file_id + "\n", encoding="utf-8")
        print(f"Uploaded animation in message {message.message_id} ({message.animation.width}x{message.animation.height})")
        print(f"Saved {AD_PLACEHOLDER_ANIMATION_FILE_ID_PATH}")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

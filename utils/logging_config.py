import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path


_LOG_PATH = Path("bot.log")


class _DiscardingFileHandler(RotatingFileHandler):
    def doRollover(self) -> None:
        self.stream.seek(0)
        self.stream.truncate()


class PrivacyFilter(logging.Filter):
    """Keep dynamic content, exception text and Telegram updates out of both logs."""
    def filter(self, record):
        if (record.args or record.exc_info or not isinstance(record.msg, str)
                or re.search(r"[/@:=]|\d{5,}", str(record.msg))):
            category = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else record.levelname
            record.msg = f"{record.module}.{record.funcName} ({category})"
            record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        return True


def _private(handler):
    handler.addFilter(PrivacyFilter())
    return handler


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            _private(_DiscardingFileHandler(
                _LOG_PATH,
                maxBytes=45_000_000,
                encoding="utf-8",
            )),
            _private(logging.StreamHandler()),
        ],
    )
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    backup_path = _LOG_PATH.with_suffix(".log.1")
    try:
        backup_path.unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("Не удалось удалить старый журнал %s", backup_path, exc_info=True)

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


_LOG_PATH = Path("bot.log")


class _DiscardingFileHandler(RotatingFileHandler):
    def doRollover(self) -> None:
        self.stream.seek(0)
        self.stream.truncate()


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            _DiscardingFileHandler(
                _LOG_PATH,
                maxBytes=45_000_000,
                encoding="utf-8",
            ),
            logging.StreamHandler(),
        ],
    )
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    backup_path = _LOG_PATH.with_suffix(".log.1")
    try:
        backup_path.unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("Не удалось удалить старый журнал %s", backup_path, exc_info=True)

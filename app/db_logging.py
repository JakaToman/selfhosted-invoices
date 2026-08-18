import logging
import traceback

from .db import connection, now_iso


LOGGER_NAME = "moji_racuni"


class SQLiteLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            details = None
            if record.exc_info:
                details = "".join(traceback.format_exception(*record.exc_info))
            with connection() as db:
                db.execute(
                    "INSERT INTO app_logs(created_at, level, source, message, details) VALUES (?, ?, ?, ?, ?)",
                    (
                        now_iso(), record.levelname,
                        getattr(record, "app_source", record.name),
                        record.getMessage(), details,
                    ),
                )
        except Exception:
            # Napaka zapisovanja dnevnika ne sme povzročiti nove napake aplikacije.
            pass


def configure_db_logging() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not any(isinstance(handler, SQLiteLogHandler) for handler in logger.handlers):
        logger.addHandler(SQLiteLogHandler())
    return logger


def begin_run() -> tuple[int, int]:
    timestamp = now_iso()
    with connection() as db:
        unfinished = db.execute("SELECT count(*) FROM app_runs WHERE ended_at IS NULL").fetchone()[0]
        db.execute(
            "UPDATE app_runs SET ended_at=?, clean_shutdown=0 WHERE ended_at IS NULL",
            (timestamp,),
        )
        cursor = db.execute(
            "INSERT INTO app_runs(started_at, clean_shutdown) VALUES (?, 0)",
            (timestamp,),
        )
        return cursor.lastrowid, unfinished


def finish_run(run_id: int) -> None:
    with connection() as db:
        db.execute(
            "UPDATE app_runs SET ended_at=?, clean_shutdown=1 WHERE id=?",
            (now_iso(), run_id),
        )

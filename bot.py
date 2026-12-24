"""Main entrypoint: exposes Flask WSGI `app` and runs Telegram bot polling in a crash-safe background thread."""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import threading
from typing import Optional

from telegram import BotCommand, Update
from telegram.ext import Application, ApplicationBuilder

from config import Config, load_config
from database import Database
from elevenlabs_service import ElevenLabsService
from handlers import BotHandlers
from web_server import MemoryLogHandler, RuntimeStatus, create_flask_app


def _configure_logging() -> MemoryLogHandler:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        )
    # Reduce noisy third-party polling INFO spam while keeping important warnings/errors
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("werkzeug").setLevel(logging.INFO)

    for h in root.handlers:
        if isinstance(h, MemoryLogHandler):
            return h

    mem_handler = MemoryLogHandler(maxlen=250)
    mem_handler.setLevel(logging.INFO)
    mem_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    root.addHandler(mem_handler)
    return mem_handler


log_handler = _configure_logging()
logger = logging.getLogger(__name__)

config: Config = load_config()
db: Database = Database(config)
elevenlabs: ElevenLabsService = ElevenLabsService(config)
runtime: RuntimeStatus = RuntimeStatus()
runtime.update(bot_username=config.bot_username)
handlers: BotHandlers = BotHandlers(config, db, elevenlabs)

app = create_flask_app(config, db, elevenlabs, runtime, log_handler)

_thread_lock = threading.Lock()
_bot_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()


async def _post_init(application: Application) -> None:
    try:
        await application.bot.delete_webhook(drop_pending_updates=False)
        me = await application.bot.get_me()
        if me and me.username:
            runtime.update(bot_username=me.username)
        await application.bot.set_my_commands(
            [
                BotCommand("start", "القائمة الرئيسية"),
                BotCommand("voices", "اختيار الصوت"),
                BotCommand("models", "اختيار الموديل"),
                BotCommand("settings", "إعدادات الصوت"),
                BotCommand("quota", "رصيد ElevenLabs"),
                BotCommand("history", "سجلي وإحصائياتي"),
                BotCommand("admin", "لوحة تحكم الأدمن"),
                BotCommand("myid", "عرض معرّف Telegram ID"),
                BotCommand("help", "مساعدة"),
            ]
        )
        logger.info("Telegram bot initialized as @%s", me.username if me else config.bot_username)
    except Exception as exc:
        logger.warning("Non-fatal error during bot post_init: %s", exc)
    runtime.update(polling_running=True, last_poll_error="")


def _polling_worker() -> None:
    """Supervise Telegram long polling inside an isolated asyncio event loop."""
    logger.info("Starting Telegram bot polling supervisor thread...")
    while not _stop_event.is_set():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            application = (
                ApplicationBuilder()
                .token(config.telegram_bot_token)
                .post_init(_post_init)
                .build()
            )
            handlers.register(application)
            runtime.update(polling_running=True, last_poll_error="")
            application.run_polling(
                poll_interval=0.0,
                timeout=20,
                bootstrap_retries=-1,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                stop_signals=None,
                close_loop=True,
            )
            # Normal exit from run_polling
            if _stop_event.is_set():
                break
            runtime.update(polling_running=False, increment_restarts=True)
            logger.warning("Polling exited unexpectedly; restarting in 5s...")
        except Exception as exc:
            runtime.update(
                polling_running=False,
                last_poll_error=str(exc),
                increment_restarts=True,
            )
            logger.exception("Telegram polling crashed; restarting in 5s: %s", exc)
        finally:
            try:
                if not loop.is_closed():
                    loop.close()
            except Exception:
                pass

        if _stop_event.wait(5.0):
            break

    runtime.update(polling_running=False)
    logger.info("Telegram polling supervisor thread stopped.")


def start_bot_thread() -> None:
    """Start the background Telegram polling thread once per process."""
    global _bot_thread
    if not config.telegram_bot_token:
        logger.error("TELEGRAM_BOT_TOKEN is missing; polling will not start.")
        return

    with _thread_lock:
        if _bot_thread is not None and _bot_thread.is_alive():
            return
        _stop_event.clear()
        _bot_thread = threading.Thread(
            target=_polling_worker,
            name="telegram-polling",
            daemon=True,
        )
        _bot_thread.start()


def stop_bot_thread() -> None:
    _stop_event.set()


atexit.register(stop_bot_thread)

# Auto-start polling when imported by Gunicorn (unless disabled for testing)
if (
    __name__ != "__main__"
    and os.getenv("DISABLE_BOT_POLLING", "").strip().lower() not in {"1", "true", "yes"}
    and "PYTEST_CURRENT_TEST" not in os.environ
):
    start_bot_thread()


def main() -> None:
    """Run both the Telegram bot polling thread and the Flask HTTP server locally."""
    if os.getenv("DISABLE_BOT_POLLING", "").strip().lower() not in {"1", "true", "yes"}:
        start_bot_thread()
    logger.info("Starting Flask web server on 0.0.0.0:%s", config.port)
    app.run(host="0.0.0.0", port=config.port, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()

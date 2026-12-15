"""Точка входа: python -m bolta"""
from __future__ import annotations

import asyncio
import logging
import signal

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from bolta.bot.base import AccessMiddleware
from bolta.bot.handlers import common, deadline, drafts, flow, settings, stats, tasks, users
from bolta.bot.middlewares import DbMiddleware, DedupMiddleware, SqlStorage, UserLockMiddleware
from bolta.config import get_config
from bolta.db.base import Database
from bolta.i18n import LANGS, _, use_lang
from bolta.scheduler import outbox_loop, scheduler_loop

log = logging.getLogger("bolta")


def build_dispatcher(db: Database) -> Dispatcher:
    dp = Dispatcher(storage=SqlStorage(db))
    dp.update.outer_middleware(DedupMiddleware(db))
    dp.update.outer_middleware(UserLockMiddleware())
    dp.update.outer_middleware(DbMiddleware(db))

    dp.include_router(common.router)
    protected = [drafts.router, deadline.router, tasks.router, users.router, settings.router, stats.router, flow.router]
    for r in protected:
        r.message.middleware(AccessMiddleware())
        r.callback_query.middleware(AccessMiddleware())
        dp.include_router(r)
    return dp


async def main() -> None:
    cfg = get_config()
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not cfg.bot_token:
        raise SystemExit(_("BOT_TOKEN не задан (см. .env.example)"))
    if not cfg.owner_ids:
        log.warning("OWNER_IDS не задан — никто не сможет активировать сотрудников")

    db = Database(cfg.database_url)
    await db.init()
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher(db)
    try:
        for lang in LANGS:
            with use_lang(lang):
                await bot.set_my_commands([
                    BotCommand(command="start", description=_("Начать / запросить доступ")),
                    BotCommand(command="menu", description=_("Главное меню")),
                    BotCommand(command="new", description=_("Создать задачу")),
                    BotCommand(command="cancel", description=_("Отменить текущее действие")),
                    BotCommand(command="lang", description=_("Язык / Til")),
                    BotCommand(command="memo", description=_("Памятка сотрудника")),
                    BotCommand(command="help", description=_("Помощь")),
                ], language_code=None if lang == "ru" else lang)
    except Exception as e:  # noqa: BLE001 — меню команд не критично, polling сам переподключается
        log.warning("set_my_commands failed: %s", e)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    workers = [asyncio.create_task(scheduler_loop(db, stop)), asyncio.create_task(outbox_loop(db, bot, stop))]
    polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False, allowed_updates=dp.resolve_used_update_types()))
    polling.add_done_callback(lambda _: stop.set())
    log.info("Bolta started")
    await stop.wait()
    log.info("stopping…")
    await dp.stop_polling()
    await asyncio.gather(polling, *workers, return_exceptions=True)
    await bot.session.close()
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import fcntl
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import MenuButtonDefault
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from .api import router
from .bot import BotService
from .catalog import seed
from .config import Config
from .db import DB, all_rows, now
from .generation import Generation
from .keys import Keys
from .providers import ProviderRegistry
from .quota import Quotas

STATIC = Path(__file__).with_name("static")
LOG = logging.getLogger(__name__)


class Services:
    def __init__(self, cfg, db, client, bot=None):
        self.cfg, self.db, self.bot = cfg, db, bot
        self.providers = ProviderRegistry(client)
        self.keys = Keys(db, cfg, self.providers)
        self.quotas = Quotas(db, cfg)
        self.generation = Generation(db, cfg, self.keys, self.quotas, self.providers)
        self.upload_slots = asyncio.Semaphore(2)
        self.running = False
        self.polling = None


async def maintenance(svc):
    while True:
        try:
            async with svc.db.connect(True) as conn:
                stamp = now()
                await conn.execute("DELETE FROM sessions WHERE expires<?", (stamp,))
                await conn.execute("DELETE FROM logins WHERE expires<?", (stamp,))
                await conn.execute("DELETE FROM attachments WHERE message_id IS NULL AND created<?", (stamp - 86400,))
                await conn.execute(
                    "DELETE FROM request_events WHERE created<? AND request_id IN "
                    "(SELECT id FROM requests WHERE status<>'running')", (stamp - 7 * 86400,),
                )
                await conn.execute("DELETE FROM usage_records WHERE active=0 AND created<?", (stamp - 400 * 86400,))
                await conn.execute("DELETE FROM quota_windows WHERE start<?", (stamp - 400 * 86400,))
                await conn.execute("DELETE FROM admin_audit WHERE created<?", (stamp - 90 * 86400,))
            await svc.db.backup(svc.cfg.data / "backups")
        except Exception as exc:
            LOG.error("Обслуживание базы (%s)", type(exc).__name__)
        await asyncio.sleep(86400)


async def verify_imported(svc):
    # Limit startup validation to one pass over unchecked keys. Runtime additions validate in Telegram.
    cursor = 0
    while True:
        async with svc.db.connect() as conn:
            rows = await all_rows(
                conn, """SELECT id FROM api_keys WHERE id>? AND status='enabled' AND checked=0
                         ORDER BY id LIMIT 20""", (cursor,),
            )
        if not rows:
            return
        for row in rows:
            cursor = row[0]
            await svc.keys.validate(cursor)
            await asyncio.sleep(.2)


def make_app(config=None, *, telegram=True, transport=None):
    @asynccontextmanager
    async def lifespan(app):
        cfg = config or Config()
        os.umask(0o077)
        cfg.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = DB(cfg.database)
        file_lock = (cfg.data / "app.lock").open("a")
        tasks = []
        bot = None
        try:
            fcntl.flock(file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            await db.migrate()
            if telegram:
                bot = Bot(cfg.token)
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30, connect=8), follow_redirects=False, transport=transport,
                limits=httpx.Limits(max_connections=40, max_keepalive_connections=16),
            ) as client:
                svc = app.state.services = Services(cfg, db, client, bot)
                try:
                    async with db.connect(True) as conn:
                        await seed(conn)
                    await svc.keys.rotate()
                    await svc.keys.import_env()
                    await svc.generation.recover()
                    if bot:
                        try:
                            await bot.delete_webhook(drop_pending_updates=False)
                            await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
                        except TelegramAPIError as exc:
                            raise RuntimeError(f"Ошибка запуска Telegram ({type(exc).__name__})") from None
                        service = BotService(svc)
                        svc.polling = asyncio.create_task(service.dp.start_polling(
                            bot, allowed_updates=["message", "callback_query"], handle_signals=False,
                            close_bot_session=False, handle_as_tasks=False,
                        ))
                        tasks.extend([svc.polling, asyncio.create_task(service.outbox())])
                    tasks.extend([asyncio.create_task(maintenance(svc)), asyncio.create_task(verify_imported(svc))])
                    svc.running = True
                    yield
                finally:
                    svc.running = False
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await svc.generation.stop()
        finally:
            if bot:
                await bot.session.close()
            file_lock.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request, error):
        return JSONResponse({"detail": "Проверьте параметры запроса."}, status_code=422)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        svc = request.app.state.services
        is_api = request.url.path.startswith("/api/")
        if is_api:
            origin = request.headers.get("origin")
            if (origin is not None and origin != svc.cfg.origin) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Источник запроса запрещён."}, status_code=403)
            if request.method in ("POST", "PATCH") and request.url.path != "/api/uploads":
                try:
                    length = int(request.headers.get("content-length", "-1"))
                except ValueError:
                    length = -1
                if length < 0 or length > 160000:
                    return JSONResponse({"detail": "Недопустимый размер запроса."}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if is_api or request.url.path == "/":
            response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; font-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        )
        return response

    app.include_router(router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/healthz")
    async def health(request: Request):
        svc = request.app.state.services
        try:
            async with svc.db.connect() as conn:
                await conn.execute("SELECT 1")
            if svc.running and (svc.polling is None or not svc.polling.done()):
                return {"status": "ok"}
        except Exception:
            pass
        return JSONResponse({"status": "unavailable"}, status_code=503)

    return app


def main():
    # HTTP client request URLs may contain the Telegram bot token.
    for name in ("httpx", "httpcore", "aiogram"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    cfg = Config()
    uvicorn.run(make_app(cfg), host="0.0.0.0", port=cfg.port, access_log=False, workers=1)


if __name__ == "__main__":
    main()

import asyncio
import base64
import json
import sys
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .access import approved, issue, login, session_token
from .catalog import MODELS, ROUTES
from .db import all_rows, dump, now, one
from .generation import MAX_ACTIVE, event
from .uploads import MAX_FILE, safe_name

router = APIRouter(prefix="/api")
TERMINAL = {"completed", "failed", "cancelled"}


def state(request):
    return request.app.state.services


def uid():
    return uuid.uuid4().hex


def missing():
    return HTTPException(404, "Запись не найдена.")


async def auth_row(request, conn):
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer ") or len(header) != 50:
        raise HTTPException(401, "Откройте приложение из Telegram.")
    svc = state(request)
    hashed = session_token(svc.cfg.secret, header[7:])
    row = await one(conn, """SELECT s.* FROM sessions s JOIN users u ON u.id=s.user_id
                            WHERE s.token=? AND s.expires>? AND u.status='approved'""", (hashed, now()))
    if not row:
        raise HTTPException(401, "Доступ завершён. Откройте приложение снова.")
    return row


async def auth(request: Request):
    async with state(request).db.connect() as conn:
        return (await auth_row(request, conn))["user_id"]


async def guard(conn, user):
    if not await approved(conn, user):
        raise HTTPException(403, "Доступ закрыт.")


class AuthBody(BaseModel):
    initData: str = Field(max_length=8192)


@router.post("/auth/telegram")
async def telegram_auth(body: AuthBody, request: Request):
    svc = state(request)
    try:
        return await login(svc.db, svc.cfg, body.initData)
    except PermissionError:
        raise HTTPException(403, "Доступ закрыт. Отправьте /start боту и дождитесь одобрения.") from None
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401, "Откройте приложение заново из Telegram.") from None


@router.post("/auth/refresh")
async def refresh(request: Request):
    svc = state(request)
    async with svc.db.connect(True) as conn:
        row = await auth_row(request, conn)
        result = await issue(conn, svc.cfg, row["user_id"], row["refresh_after"])
        await conn.execute("DELETE FROM sessions WHERE token=?", (row["token"],))
        return result


@router.get("/models")
async def models(request: Request, user=Depends(auth)):
    svc = state(request)
    async with svc.db.connect() as conn:
        rows = await all_rows(
            conn, """SELECT DISTINCT r.id,k.catalog,g.free_only,g.rules,g.remaining FROM model_routes r
                     JOIN providers p ON p.id=r.provider JOIN api_keys k ON k.provider=r.provider JOIN quota_groups g
                     ON g.provider=k.provider AND g.name=k.group_name
                     WHERE r.enabled=1 AND r.paused<=? AND p.cooldown<=? AND k.status='enabled' AND k.checked=1
                       AND g.reviewed=1 AND g.locked=0 AND g.cooldown<=?""", (now(), now(), now()),
        )
    available = set()
    auto = False
    for row in rows:
        route = ROUTES[row["id"]]
        if not route.verified or route.upstream not in json.loads(row["catalog"] or "[]"):
            continue
        if route.provider == "million" and not row["remaining"]:
            continue
        paid = route.pricing == "paid" or (route.pricing == "conditional" and not row["free_only"])
        if paid and not (
            svc.cfg.allow_paid and all(json.loads(row["rules"]).get(field) for field in ("budget", "input_rate", "output_rate"))
        ):
            continue
        available.add(route.model)
        auto = auto or not paid
    return [{"name": model, "available": auto if model == "Auto" else model in available} for model in MODELS]


class ChatIn(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=50)


def checked_model(value):
    if value not in MODELS:
        raise HTTPException(422, "Неизвестная модель.")
    return value


async def owned(conn, chat_id, user):
    row = await one(conn, "SELECT * FROM chats WHERE id=? AND user_id=?", (chat_id, user))
    if not row:
        raise missing()
    return row


@router.get("/chats")
async def chats(request: Request, q: str = "", offset: int = 0, user=Depends(auth)):
    if len(q) > 100 or not 0 <= offset <= 100000:
        raise HTTPException(422, "Некорректный фильтр.")
    q = q.casefold()
    async with state(request).db.connect() as conn:
        if q:
            await conn.create_function("fold", 1, str.casefold, deterministic=True)
        rows = await all_rows(
            conn, """SELECT id,title,model,updated FROM chats WHERE user_id=? """ +
            ("AND instr(fold(title),?)>0 " if q else "") + "ORDER BY updated DESC,rowid DESC LIMIT 51 OFFSET ?",
            (user, q, offset) if q else (user, offset),
        )
    return {"items": [dict(row) for row in rows[:50]], "more": len(rows) > 50}


@router.post("/chats")
async def create_chat(body: ChatIn, request: Request, user=Depends(auth)):
    chat_id = uid()
    title = (body.title or "").strip() or "Новый чат"
    model = checked_model(body.model or "Auto")
    async with state(request).db.connect(True) as conn:
        await guard(conn, user)
        await conn.execute("INSERT INTO chats VALUES(?,?,?,?,?,?)", (chat_id, user, title, model, now(), now()))
    return {"id": chat_id, "title": title, "model": model}


@router.get("/chats/{chat_id}")
async def get_chat(chat_id: str, request: Request, user=Depends(auth)):
    async with state(request).db.connect() as conn:
        row = await owned(conn, chat_id, user)
        active = await one(conn, "SELECT id FROM requests WHERE chat_id=? AND status='running'", (chat_id,))
        return {"id": chat_id, "title": row["title"], "model": row["model"], "active": active[0] if active else None}


@router.patch("/chats/{chat_id}")
async def edit_chat(chat_id: str, body: ChatIn, request: Request, user=Depends(auth)):
    async with state(request).db.connect(True) as conn:
        await guard(conn, user)
        row = await owned(conn, chat_id, user)
        title = body.title.strip() if body.title is not None else row["title"]
        model = checked_model(body.model) if body.model is not None else row["model"]
        if not title:
            raise HTTPException(422, "Название не может быть пустым.")
        await conn.execute("UPDATE chats SET title=?,model=? WHERE id=?", (title, model, chat_id))
    return {"id": chat_id, "title": title, "model": model}


@router.delete("/chats")
@router.delete("/chats/{chat_id}")
async def delete_chat(request: Request, chat_id: str = "", user=Depends(auth)):
    svc = state(request)
    async with svc.db.connect(True) as conn:
        await guard(conn, user)
        if chat_id:
            await owned(conn, chat_id, user)
        query = "user_id=?" + (" AND chat_id=?" if chat_id else "")
        args = (user, chat_id) if chat_id else (user,)
        if await one(conn, f"SELECT 1 FROM requests WHERE {query} AND status='running'", args):
            raise HTTPException(409, "Сначала остановите активную генерацию.")
        await conn.execute("DELETE FROM chats WHERE user_id=?" + (" AND id=?" if chat_id else ""), args)
        if not chat_id:
            await conn.execute("DELETE FROM attachments WHERE user_id=?", (user,))
    return {"ok": True}


@router.get("/chats/{chat_id}/messages")
async def messages(chat_id: str, request: Request, before: int = 2**63 - 1, user=Depends(auth)):
    if not 0 < before <= 2**63 - 1:
        raise HTTPException(422, "Некорректная страница.")
    async with state(request).db.connect() as conn:
        await owned(conn, chat_id, user)
        rows = await all_rows(
            conn, """SELECT m.id,m.role,m.text,m.created,m.status,m.model,
                      (SELECT r.error FROM requests r WHERE r.output=m.id) AS error,
                      (SELECT r.id FROM requests r WHERE r.output=m.id) AS request_id
                     FROM messages m WHERE m.chat_id=? AND m.id<? ORDER BY m.id DESC LIMIT 41""",
            (chat_id, before),
        )
        result = []
        for row in reversed(rows[:40]):
            files = await all_rows(conn, "SELECT id,name,mime,pages FROM attachments WHERE message_id=? ORDER BY rowid",
                                   (row["id"],))
            result.append({**dict(row), "attachments": [dict(file) for file in files]})
    return {"items": result, "before": result[0]["id"] if len(rows) > 40 else None}


@router.post("/uploads")
async def upload(request: Request, user=Depends(auth)):
    svc = state(request)
    name = safe_name(request.query_params.get("name", "")[:240])
    if svc.upload_slots.locked():
        raise HTTPException(429, "Обработка файлов занята. Попробуйте позже.")
    async with svc.upload_slots:
        data = bytearray()
        try:
            async with asyncio.timeout(35):
                async for part in request.stream():
                    data.extend(part)
                    if len(data) > MAX_FILE:
                        raise HTTPException(413, "Файл превышает 8 МБ.")
        except TimeoutError:
            raise HTTPException(408, "Истекло время загрузки.") from None
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.uploads", name, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(data), 12)
            result = json.loads(output)
        except (ValueError, TimeoutError):
            raise HTTPException(422, "Не удалось безопасно обработать файл.") from None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    if "error" in result:
        raise HTTPException(422, result["error"])
    attachment = uid()
    async with svc.db.connect(True) as conn:
        await guard(conn, user)
        count = await one(conn, "SELECT count(*) FROM attachments WHERE user_id=? AND message_id IS NULL", (user,))
        if count[0] >= 12:
            raise HTTPException(429, "До 12 ожидающих файлов. Удалите лишние вложения.")
        await conn.execute("INSERT INTO attachments VALUES(?,?,NULL,?,?,?,?,?)", (
            attachment, user, name, result["mime"], result["pages"], base64.b64decode(result["content"]), now(),
        ))
    return {"id": attachment, "name": name, "mime": result["mime"], "pages": result["pages"]}


@router.delete("/uploads/{attachment}")
async def delete_upload(attachment: str, request: Request, user=Depends(auth)):
    async with state(request).db.connect(True) as conn:
        await guard(conn, user)
        await conn.execute("DELETE FROM attachments WHERE id=? AND user_id=? AND message_id IS NULL", (attachment, user))
    return {"ok": True}


class RequestIn(BaseModel):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    text: str = Field(default="", max_length=24000)
    model: str = Field(max_length=50)
    attachments: list[str] = Field(default_factory=list, max_length=4)
    retry: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


@router.post("/chats/{chat_id}/requests")
async def create_request(chat_id: str, body: RequestIn, request: Request, user=Depends(auth)):
    svc = state(request)
    model, text = checked_model(body.model), body.text.strip()
    async with svc.db.connect(True) as conn:
        await guard(conn, user)
        chat = await owned(conn, chat_id, user)
        existing = await one(conn, "SELECT chat_id,user_id FROM requests WHERE id=?", (body.id,))
        if existing:
            if existing["user_id"] == user and existing["chat_id"] == chat_id:
                return {"id": body.id}
            raise missing()
        if await one(conn, "SELECT 1 FROM requests WHERE user_id=? AND status='running'", (user,)):
            raise HTTPException(409, "У вас уже выполняется запрос.")
        active = await one(conn, "SELECT count(*) FROM requests WHERE status='running'")
        recent = await one(conn, "SELECT count(*) FROM requests WHERE user_id=? AND created>?", (user, now() - 60))
        if active[0] >= MAX_ACTIVE or recent[0] >= 8:
            raise HTTPException(429, "Очередь занята. Попробуйте позже.")
        if body.retry:
            previous = await one(conn, "SELECT input FROM requests WHERE id=? AND chat_id=? AND user_id=?",
                                 (body.retry, chat_id, user))
            latest = await one(conn, "SELECT max(id) FROM messages WHERE chat_id=? AND role='user'", (chat_id,))
            if not previous or previous["input"] != latest[0] or text or body.attachments:
                raise HTTPException(422, "Повторить можно последний запрос диалога.")
            message_id = previous["input"]
        else:
            if not text and not body.attachments:
                raise HTTPException(422, "Введите сообщение или добавьте файл.")
            file_ids = body.attachments
            if len(set(file_ids)) != len(file_ids) or any(len(value) != 32 for value in file_ids):
                raise HTTPException(422, "Некорректные вложения.")
            out = await conn.execute(
                "INSERT INTO messages(chat_id,role,text,created,status,model) VALUES(?,'user',?,?,'completed',?)",
                (chat_id, text, now(), model),
            )
            message_id = out.lastrowid
            file_title = ""
            for file_id in file_ids:
                item = await one(conn, "SELECT name FROM attachments WHERE id=? AND user_id=? AND message_id IS NULL",
                                 (file_id, user))
                if not item:
                    raise HTTPException(422, "Вложение недоступно. Загрузите файл снова.")
                file_title = file_title or item["name"]
                await conn.execute("UPDATE attachments SET message_id=? WHERE id=?", (message_id, file_id))
            if chat["title"] == "Новый чат":
                title = " ".join(text.split())[:72] or file_title[:72]
                await conn.execute("UPDATE chats SET title=? WHERE id=?", (title, chat_id))
        output = await conn.execute(
            "INSERT INTO messages(chat_id,role,text,created,status,model) VALUES(?,'assistant','',?,'running',?)",
            (chat_id, now(), model),
        )
        await conn.execute(
            """INSERT INTO requests(id,chat_id,user_id,input,output,model,status,created)
               VALUES(?,?,?,?,?,?,'running',?)""",
            (body.id, chat_id, user, message_id, output.lastrowid, model, now()),
        )
        await conn.execute("UPDATE chats SET model=?,updated=? WHERE id=?", (model, now(), chat_id))
        await event(conn, body.id, "request.started", {"model": model})
    svc.generation.start(body.id, user)
    return {"id": body.id}


async def request_owned(request, rid, user):
    async with state(request).db.connect() as conn:
        row = await one(conn, "SELECT * FROM requests WHERE id=? AND user_id=?", (rid, user))
        if not row:
            raise missing()
        return row


@router.get("/requests/{rid}")
async def request_status(rid: str, request: Request, user=Depends(auth)):
    row = await request_owned(request, rid, user)
    return {"id": rid, "status": row["status"], "error": row["error"]}


async def events_after(conn, rid, after):
    records = await all_rows(
        conn, """SELECT * FROM request_events WHERE request_id=? AND id>? ORDER BY id LIMIT 100""", (rid, after),
    )
    return [{"sequence": row["id"], "request_id": rid, "type": row["type"],
             "time": datetime.fromtimestamp(row["created"], UTC).isoformat(),
             "payload": json.loads(row["payload"])} for row in records]


@router.get("/requests/{rid}/events")
async def events(rid: str, request: Request, after: int = 0, poll: bool = False, user=Depends(auth)):
    await request_owned(request, rid, user)
    if not 0 <= after <= 2**63 - 1:
        raise HTTPException(422, "Некорректный номер события.")
    svc = state(request)
    if poll:
        async with svc.db.connect() as conn:
            return await events_after(conn, rid, after)

    async def stream():
        sequence = after
        heartbeat = 0
        yield ": connected\n\n"
        while not await request.is_disconnected():
            async with svc.db.connect() as conn:
                try:
                    await auth_row(request, conn)
                except HTTPException:
                    return
                current = await one(conn, "SELECT status FROM requests WHERE id=? AND user_id=?", (rid, user))
                if not current:
                    return
                batch = await events_after(conn, rid, sequence)
            for record in batch:
                sequence = record["sequence"]
                yield f"id: {sequence}\nevent: {record['type']}\ndata: {dump(record)}\n\n"
            if len(batch) == 100:
                continue
            if current[0] in TERMINAL:
                return
            if now() - heartbeat >= 10:
                heartbeat = now()
                yield ": heartbeat\n\n"
            await asyncio.sleep(.35)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache, no-transform"})


@router.post("/requests/{rid}/cancel")
async def cancel(rid: str, request: Request, user=Depends(auth)):
    await request_owned(request, rid, user)
    await state(request).generation.cancel(rid)
    return {"ok": True}


@router.get("/settings")
async def settings(request: Request, user=Depends(auth)):
    async with state(request).db.connect() as conn:
        row = await one(conn, "SELECT model FROM user_settings WHERE user_id=?", (user,))
    return {"model": row[0] if row else "Auto", "language": "ru", "theme": "dark"}


@router.patch("/settings")
async def edit_settings(body: ChatIn, request: Request, user=Depends(auth)):
    model = checked_model(body.model)
    async with state(request).db.connect(True) as conn:
        await guard(conn, user)
        await conn.execute(
            "INSERT INTO user_settings VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET model=excluded.model",
            (user, model),
        )
    return {"model": model}

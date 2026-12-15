import asyncio
import io
import json
import uuid

import httpx
import pytest
from PIL import Image
from pypdf import PdfWriter

from app.access import change_access, decide, start_user
from app.catalog import MODELS, ROUTES
from app.db import all_rows, now, one
from app.uploads import extract

from conftest import ADMIN, USER, approve, authenticate, sender, signed

FORTY = "forty-deepseek"


async def configured(svc, route=FORTY, group="group", rpm=10, parallel=2):
    item = ROUTES[route]
    key = await svc.keys.add(item.provider, "test-key-not-real-" + group, "Test", group)
    await svc.keys.validate(key)
    async with svc.db.connect(True) as conn:
        await conn.execute("UPDATE quota_groups SET reviewed=1,free_only=1,remaining=1000000,rules=? WHERE name=?",
                           (json.dumps({"rpm":rpm,"parallel":parallel}), group))
        await conn.execute("UPDATE model_routes SET enabled=1 WHERE id=?", (route,))
    return key


async def create(client, headers, model="Auto"):
    result = await client.post("/api/chats", json={"model":model}, headers=headers)
    assert result.status_code == 200, result.text
    return result.json()["id"]


async def send(client, headers, chat, model="Auto", files=(), text="Сколько будет 2 + 2?"):
    rid = uuid.uuid4().hex
    payload = {"id":rid,"text":text,"model":model,"attachments":list(files)}
    result = await client.post(f"/api/chats/{chat}/requests", json=payload, headers=headers)
    assert result.status_code == 200, result.text
    # Retrying the POST with the same request ID must not create another generation.
    result = await client.post(f"/api/chats/{chat}/requests", json=payload, headers=headers)
    assert result.status_code == 200 and result.json()["id"] == rid
    return rid


async def get_events(client, headers, rid):
    response = await client.get(f"/api/requests/{rid}/events", headers=headers)
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


async def test_access_and_auth(running):
    svc, client, _ = running
    assert (await client.get("/healthz")).json() == {"status":"ok"}
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/api/models")).status_code == 401
    assert await start_user(svc.db, sender(), {ADMIN}) == ("pending", True)
    assert await start_user(svc.db, sender(username="renamed"), {ADMIN}) == ("pending", False)
    assert await start_user(svc.db, sender(778), {ADMIN}) == ("pending", True)
    async with svc.db.connect() as conn:
        rows = await all_rows(conn, "SELECT * FROM access_requests ORDER BY id")
        assert len(rows) == 2
        users = await all_rows(conn, "SELECT username FROM users ORDER BY id")
        assert [row[0] for row in users] == ["renamed", None]
    assert (await client.post("/api/auth/telegram", json={"initData":signed(svc.cfg)})).status_code == 403
    with pytest.raises(PermissionError):
        await decide(svc.db, svc.cfg, USER, rows[0]["id"], True)
    assert await decide(svc.db, svc.cfg, ADMIN, rows[0]["id"], True)
    assert not await decide(svc.db, svc.cfg, ADMIN, rows[0]["id"], False)
    assert await decide(svc.db, svc.cfg, ADMIN, rows[1]["id"], False)
    assert not await decide(svc.db, svc.cfg, ADMIN, rows[1]["id"], True)
    forged = signed(svc.cfg).replace("query_id=default","query_id=forged")
    assert (await client.post("/api/auth/telegram", json={"initData":forged})).status_code == 401
    assert (await client.post("/api/auth/telegram", json={"initData":signed(svc.cfg, age=700)})).status_code == 401
    headers = await authenticate(client, svc.cfg)
    assert (await client.post("/api/auth/telegram", json={"initData":signed(svc.cfg)})).status_code == 401
    assert (await client.get("/api/models", headers={**headers, "Origin":"https://other.invalid"})).status_code == 403
    response = await client.get("/api/models", headers=headers)
    assert [row["name"] for row in response.json()] == MODELS
    renewed = await client.post("/api/auth/refresh", json={}, headers=headers)
    assert renewed.status_code == 200
    assert (await client.get("/api/models", headers=headers)).status_code == 401
    assert await change_access(svc.db, svc.cfg, ADMIN, USER, "blocked")
    assert (await client.get("/api/models", headers={"Authorization":"Bearer " + renewed.json()["token"]})).status_code == 401


async def test_history_stream_and_isolation(running):
    svc, client, calls = running
    await approve(svc)
    await approve(svc, 778)
    await configured(svc)
    headers = await authenticate(client, svc.cfg)
    foreign = await authenticate(client, svc.cfg, 778)
    chat = await create(client, headers)
    assert (await client.get(f"/api/chats/{chat}", headers=foreign)).status_code == 404
    assert (await client.delete(f"/api/chats/{chat}", headers=foreign)).status_code == 404
    rid = await send(client, headers, chat)
    assert (await client.get(f"/api/requests/{rid}/events", headers=foreign)).status_code == 404
    events = await get_events(client, headers, rid)
    assert events[-1]["type"] == "request.completed"
    assert events[-2]["payload"] == {"input_tokens":35,"output_tokens":12,"estimated":False}
    assert [e["sequence"] for e in events] == sorted(e["sequence"] for e in events)
    assert "secret-reasoning" not in str(events)
    assert len([x for x in calls if x.method == "POST"]) == 1
    page = (await client.get(f"/api/chats/{chat}/messages", headers=headers)).json()
    assert [row["text"] for row in page["items"]] == ["Сколько будет 2 + 2?", "Hi"]
    assert (await client.patch(f"/api/chats/{chat}", json={"title":"Новая тема"}, headers=headers)).status_code == 200
    assert len((await client.get("/api/chats?q=НОВАЯ", headers=headers)).json()["items"]) == 1
    assert (await client.delete("/api/chats", headers=headers)).status_code == 200
    assert (await client.get(f"/api/chats/{chat}", headers=headers)).status_code == 404


async def test_key_import_and_concurrent_group_quota(running):
    svc, _, _ = running
    key = await configured(svc, rpm=1)
    item = ROUTES[FORTY]
    svc.cfg.key_arrays[item.provider] = [{"key":"env-secret-key-123", "label":"Env", "quota_group":"group"}, "other-secret-key"]
    await svc.keys.import_env()
    await svc.keys.import_env()
    async with svc.db.connect(True) as conn:
        rows = await all_rows(conn, "SELECT * FROM api_keys ORDER BY id")
        assert len(rows) == 3 and rows[1]["group_name"] == "group"
        assert "env-secret-key-123" not in str([dict(row) for row in rows])
        await conn.execute("UPDATE api_keys SET status='deleted', secret=NULL WHERE id=?", (rows[2]["id"],))
    await svc.keys.validate(rows[1]["id"])
    reservations = await asyncio.gather(*[
        svc.quotas.reserve(f"request{j}", item.model, [{"role":"user","content":"test"}], False, set())
        for j in range(10)
    ])
    assert sum(reservation is not None for reservation in reservations) == 1
    await svc.quotas.settle(next(r for r in reservations if r), None, 429, 120)
    await svc.keys.import_env()
    async with svc.db.connect() as conn:
        row = await one(conn, "SELECT status,secret FROM api_keys WHERE id=?", (rows[2]["id"],))
        assert tuple(row) == ("deleted", None)
        assert (await one(conn, "SELECT cooldown FROM quota_groups WHERE name='group'"))[0] >= now() + 110
        usage = await one(conn, "SELECT active,estimated,output_tokens FROM usage_records")
        assert tuple(usage) == (0, 1, 4096)


@pytest.mark.parametrize("status", [401, 402, 403, 429, 502])
async def test_provider_errors(running, status):
    svc, _, _ = running
    key = await configured(svc)
    messages = [{"role":"user","content":"test"}]
    res = await svc.quotas.reserve("request", "Auto", messages, False, set())
    await svc.quotas.settle(res, None, status, 1)
    async with svc.db.connect() as conn:
        group = await one(conn, "SELECT locked,cooldown FROM quota_groups WHERE name='group'")
        credential = await one(conn, "SELECT status FROM api_keys WHERE id=?", (key,))
    assert group["locked"] == (status in (402,403))
    assert credential[0] == ("disabled" if status == 401 else "enabled")
    assert bool(group["cooldown"]) == (status == 429)


async def test_images_paid_and_routing(running):
    svc, client, calls = running
    await approve(svc)
    await configured(svc)
    await configured(svc, "infer-qwen-u", "infer-account")
    await configured(svc, "hub-kimi", "funded-account")
    headers = await authenticate(client, svc.cfg)
    image = io.BytesIO()
    Image.new("RGB", (32, 32)).save(image, format="PNG")
    file = await client.post("/api/uploads?name=figure.png", content=image.getvalue(), headers=headers)
    assert file.status_code == 200, file.text
    assert (await client.post("/api/uploads?name=bad.png", content=b"bad", headers=headers)).status_code == 422
    chat = await create(client, headers)
    rid = await send(client, headers, chat, MODELS[7], [file.json()["id"]])
    assert (await get_events(client, headers, rid))[-1]["type"] == "request.failed"
    assert not [call for call in calls if call.method == "POST"]
    retry = uuid.uuid4().hex
    response = await client.post(f"/api/chats/{chat}/requests", headers=headers,
                                 json={"id":retry, "model":"Auto", "retry":rid})
    assert response.status_code == 200
    assert (await get_events(client, headers, retry))[-1]["type"] == "request.completed"
    upstream = json.loads(next(x for x in calls if x.method == "POST").content)
    assert upstream["model"] == ROUTES[FORTY].upstream
    assert upstream["messages"][-1]["content"][-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    rid = await send(client, headers, chat, MODELS[2])
    assert (await get_events(client, headers, rid))[-1]["type"] == "request.failed"
    assert len([call for call in calls if call.method == "POST"]) == 1


async def test_cancel_keeps_partial_usage(running, monkeypatch):
    from app.providers import Chunk
    from app.api import events_after

    svc, client, _ = running
    await approve(svc)
    await configured(svc)
    got_chunk = asyncio.Event()

    async def slow(*args):
        yield Chunk(text="a" * 550)
        got_chunk.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(svc.providers["forty"], "stream_chat", slow)
    headers = await authenticate(client, svc.cfg)
    chat = await create(client, headers)
    rid = await send(client, headers, chat)
    await asyncio.wait_for(got_chunk.wait(), 3)
    response = await client.post(f"/api/requests/{rid}/cancel", json={}, headers=headers)
    assert response.status_code == 200
    async with svc.db.connect() as conn:
        log = await events_after(conn, rid, 0)
        usage = await one(conn, "SELECT active,estimated FROM usage_records WHERE request_id=?", (rid,))
    assert log[-1]["type"] == "request.cancelled"
    assert log[-3]["payload"]["text"] == "a" * 550
    assert tuple(usage) == (0, 1)


def test_file_formats():
    assert extract("note.txt", "Пример".encode())[2].decode() == "Пример"
    from zipfile import ZipFile
    body = io.BytesIO()
    with ZipFile(body, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>Word</w:t></w:r></w:p></w:document>')
    assert extract("note.docx", body.getvalue())[2] == b"Word"
    pdf = PdfWriter()
    pdf.add_blank_page(width=200, height=100)
    output = io.BytesIO()
    pdf.write(output)
    with pytest.raises(ValueError, match="OCR"):
        extract("scanned.pdf", output.getvalue())


async def test_quota_and_backup_survive_reopen(running):
    from app.db import DB

    svc, _, _ = running
    route = ROUTES[FORTY]
    await configured(svc, rpm=1)
    args = ("recoverable-test", route.model, [{"role":"user","content":"test"}], False, set())
    reservation = await svc.quotas.reserve(*args)
    assert reservation
    await svc.quotas.settle(reservation, None)
    reopened = DB(svc.db.path)
    await reopened.migrate()
    async with reopened.connect() as conn:
        assert (await one(conn, "SELECT count(*) FROM usage_records"))[0] == 1
        assert (await one(conn, "PRAGMA journal_mode"))[0] == "wal"
    await reopened.backup(svc.cfg.data / "checked_backups")
    archive, = list((svc.cfg.data / "checked_backups").glob("*.sqlite3"))
    async with DB(archive).connect() as conn:
        assert (await one(conn, "PRAGMA integrity_check"))[0] == "ok"
        assert (await one(conn, "SELECT count(*) FROM api_keys"))[0] == 1


async def test_ip_limit_excludes_provider(running):
    svc, _, _ = running
    await configured(svc, group="one")
    await configured(svc, group="two")
    args = ("ip-test", ROUTES[FORTY].model, [{"role":"user","content":"test"}], False, set())
    selected = await svc.quotas.reserve(*args)
    await svc.quotas.settle(selected, None, 429, 60, scope="ip")
    assert await svc.quotas.reserve(*args) is None

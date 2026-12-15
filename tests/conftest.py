import hashlib
import hmac
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from cryptography.fernet import Fernet

from app.access import start_user
from app.db import now
from app.main import make_app

USER = 777
ADMIN = 999


def settings(path):
    return SimpleNamespace(
        token="12345:testbot", admins={ADMIN}, url="https://test.invalid/", origin="https://test.invalid",
        data=path, database=path / "test.sqlite3", master=Fernet(Fernet.generate_key()), old_masters=[],
        secret=b"s" * 40, fingerprint_secret=b"f" * 40, allow_paid=False, key_arrays={},
    )


def signed(cfg, user=USER, nonce="default", age=0):
    fields = {
        "auth_date": str(now() - age), "user": json.dumps({"id": user, "first_name": "Test"}),
        "query_id": nonce,
    }
    message = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", cfg.token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def sender(user=USER, username=None):
    return SimpleNamespace(id=user, first_name="Тест", last_name=None, username=username)


async def approve(svc, user=USER):
    from app.access import decide
    from app.db import one

    await start_user(svc.db, sender(user), svc.cfg.admins)
    async with svc.db.connect() as conn:
        row = await one(conn, "SELECT id FROM access_requests WHERE user_id=?", (user,))
    return await decide(svc.db, svc.cfg, ADMIN, row[0], True)


async def authenticate(client, cfg, user=USER, nonce="default"):
    response = await client.post("/api/auth/telegram", json={"initData": signed(cfg, user, nonce)})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


@pytest.fixture
async def running(tmp_path):
    cfg = settings(tmp_path)
    requests = []

    async def upstream(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            from app.catalog import ROUTES
            return httpx.Response(200, json={"data":[{"id": r.upstream} for r in ROUTES.values()]})
        payload = b'\n'.join([
            b'data: {"choices":[{"delta":{"reasoning_content":"secret-reasoning","content":"Hi"}}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":35,"completion_tokens":12}}\n',
            b'data: [DONE]\n',
        ])
        return httpx.Response(200, content=payload + b'\n', headers={"content-type":"text/event-stream"})

    app = make_app(cfg, telegram=False, transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.origin) as client:
            yield app.state.services, client, requests

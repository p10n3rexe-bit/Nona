import hashlib
import hmac
import json
import secrets
from urllib.parse import parse_qsl

from .db import all_rows, audit, dump, now, one

SESSION_TTL = 900
SESSION_MAX = 43200
AUTH_TTL = 600


def init_data(raw, token):
    if not isinstance(raw, str) or not 1 <= len(raw) <= 8192:
        raise ValueError
    pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=24, errors="strict")
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    actual = fields.pop("hash", "")
    if len(actual) != 64 or not actual.isascii():
        raise ValueError
    material = "\n".join(f"{key}={value}" for key, value in sorted(fields.items())).encode()
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, material, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError
    timestamp = int(fields["auth_date"])
    if not -30 <= now() - timestamp <= AUTH_TTL:
        raise ValueError
    user = json.loads(fields["user"])
    if not isinstance(user, dict) or type(user.get("id")) is not int or not 0 < user["id"] < 2**52:
        raise ValueError
    return user["id"], actual


def session_token(secret, token):
    return hmac.new(secret, token.encode(), hashlib.sha256).hexdigest()


async def approved(conn, user):
    row = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
    return bool(row and row[0] == "approved")


async def login(db, cfg, raw):
    user, fingerprint = init_data(raw, cfg.token)
    async with db.connect(True) as conn:
        if not await approved(conn, user):
            raise PermissionError
        consumed = await conn.execute(
            "INSERT OR IGNORE INTO logins VALUES(?,?)", (fingerprint, now() + AUTH_TTL + 30),
        )
        if consumed.rowcount != 1:
            raise ValueError
        return await issue(conn, cfg, user, now() + SESSION_MAX)


async def issue(conn, cfg, user, maximum):
    token = secrets.token_urlsafe(32)
    expiry = min(maximum, now() + SESSION_TTL)
    await conn.execute("INSERT INTO sessions VALUES(?,?,?,?)", (
        session_token(cfg.secret, token), user, expiry, maximum,
    ))
    return {"token": token, "expires": expiry}


async def outbox(conn, kind, user, data):
    await conn.execute(
        "INSERT INTO bot_outbox(kind,user_id,data,due) VALUES(?,?,?,?)", (kind, user, dump(data), now()),
    )


async def start_user(db, sender, admins):
    async with db.connect(True) as conn:
        user = sender.id
        is_admin = user in admins
        row = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
        status = "approved" if is_admin else (row[0] if row else "pending")
        await conn.execute(
            """INSERT INTO users VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
               first=excluded.first,last=excluded.last,username=excluded.username,status=excluded.status""",
            (user, sender.first_name, sender.last_name or "", sender.username, status, now()),
        )
        if is_admin:
            await conn.execute(
                """UPDATE access_requests SET status='approved',decided=?,admin=?
                   WHERE user_id=? AND status='pending'""", (now(), user, user),
            )
        if row or is_admin:
            return status, False
        await request_access(conn, user, admins)
        return status, True


async def request_access(conn, user, admins):
    cursor = await conn.execute(
        "INSERT INTO access_requests(user_id,status,created) VALUES(?,'pending',?)", (user, now()),
    )
    for admin in admins:
        await outbox(conn, "request", admin, {"id": cursor.lastrowid})


async def decide(db, cfg, admin, request_id, accept):
    if admin not in cfg.admins:
        raise PermissionError
    async with db.connect(True) as conn:
        row = await one(conn, "SELECT * FROM access_requests WHERE id=? AND status='pending'", (request_id,))
        if not row:
            return False
        user = row["user_id"]
        target = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
        if not target or target[0] != "pending":
            return False
        status = "approved" if accept else "rejected"
        await conn.execute("UPDATE users SET status=? WHERE id=?", (status, user))
        await conn.execute("UPDATE access_requests SET status=?,decided=?,admin=? WHERE id=?",
                           (status, now(), admin, request_id))
        await audit(conn, admin, f"access.{status}", user)
        await outbox(conn, status, user, {})
        return True


async def change_access(db, cfg, admin, user, status):
    if admin not in cfg.admins or user in cfg.admins:
        raise PermissionError
    async with db.connect(True) as conn:
        current = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
        if not current or current[0] == status:
            return False
        if status == "pending" and current[0] not in ("revoked", "rejected", "blocked"):
            return False
        await conn.execute("UPDATE users SET status=? WHERE id=?", (status, user))
        await conn.execute("DELETE FROM sessions WHERE user_id=?", (user,))
        await conn.execute(
            "UPDATE access_requests SET status=?,decided=?,admin=? WHERE user_id=? AND status='pending'",
            (status, now(), admin, user),
        )
        await audit(conn, admin, f"access.{status}", user)
        await outbox(conn, status, user, {})
        if status == "pending":
            await request_access(conn, user, cfg.admins)
        return True

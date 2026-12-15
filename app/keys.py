import hashlib
import hmac
import json
import re

import httpx
from cryptography.fernet import InvalidToken

from .catalog import PROVIDERS
from .db import audit, dump, now, one
from .providers import UpstreamError

LABEL = re.compile(r"[\w .-]{1,48}", re.UNICODE)


class Keys:
    def __init__(self, db, cfg, providers):
        self.db = db
        self.cfg = cfg
        self.providers = providers

    def fingerprint(self, key):
        return hmac.new(self.cfg.fingerprint_secret, key.encode(), hashlib.sha256).hexdigest()

    def decrypt(self, ciphertext):
        for master in [self.cfg.master, *self.cfg.old_masters]:
            try:
                return master.decrypt(ciphertext.encode()).decode()
            except InvalidToken:
                continue
        raise InvalidToken

    async def add(self, provider, key, label="Ключ", group="default", admin=None):
        if provider not in PROVIDERS:
            raise ValueError("Провайдер недоступен")
        if (not isinstance(key, str) or not 8 <= len(key) <= 4096
                or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key)
                or not isinstance(label, str) or not LABEL.fullmatch(label)
                or not isinstance(group, str) or not LABEL.fullmatch(group)):
            raise ValueError("Некорректный ключ, метка или группа")
        fingerprint = self.fingerprint(key)
        async with self.db.connect(True) as conn:
            if await one(conn, "SELECT id FROM api_keys WHERE fingerprint=?", (fingerprint,)):
                return None
            await conn.execute("INSERT OR IGNORE INTO quota_groups(provider,name) VALUES(?,?)", (provider, group))
            cur = await conn.execute(
                """INSERT INTO api_keys(provider,group_name,label,mask,fingerprint,secret,status)
                   VALUES(?,?,?,?,?,?,'enabled')""",
                (provider, group, label, "••••" + key[-4:], fingerprint, self.cfg.master.encrypt(key.encode()).decode()),
            )
            if admin:
                await audit(conn, admin, "key.add", cur.lastrowid)
            return cur.lastrowid

    async def import_env(self):
        for provider, entries in self.cfg.key_arrays.items():
            for value in entries:
                try:
                    if isinstance(value, str):
                        await self.add(provider, value)
                    elif isinstance(value, dict) and not (set(value) - {"key", "label", "quota_group"}):
                        await self.add(provider, value.get("key"), value.get("label", "Ключ"),
                                       value.get("quota_group", "default"))
                    else:
                        raise ValueError
                except ValueError:
                    raise ValueError(f"Некорректная запись ключа провайдера {provider}") from None

    async def validate(self, identifier, admin=None):
        async with self.db.connect() as conn:
            row = await one(conn, "SELECT * FROM api_keys WHERE id=? AND secret IS NOT NULL", (identifier,))
        if not row or row["provider"] not in PROVIDERS:
            return "Ключ недоступен."
        try:
            catalog = await self.providers[row["provider"]].validate_key(self.decrypt(row["secret"]))
            checked, error = (1, None) if catalog else (0, "В каталоге нет утверждённых ID")
        except UpstreamError as exc:
            catalog, checked, error = [], 0, f"Каталог: HTTP {exc.status}"
        except (ValueError, httpx.HTTPError, InvalidToken):
            catalog, checked, error = [], 0, "Каталог недоступен или ключ не расшифрован"
        async with self.db.connect(True) as conn:
            await conn.execute(
                """UPDATE api_keys SET checked=?,catalog=?,error=? WHERE id=? AND secret IS NOT NULL""",
                (checked, dump(catalog), error, identifier),
            )
            if admin:
                await audit(conn, admin, "key.verify", identifier)
        return f"{row['mask']} — {error or f'каталог подтверждает {len(catalog)} маршрута(ов)'}"

    async def rotate(self):
        if not self.cfg.old_masters:
            return
        from .db import all_rows
        cursor = 0
        while True:
            async with self.db.connect(True) as conn:
                rows = await all_rows(
                    conn, "SELECT id,secret FROM api_keys WHERE id>? AND secret IS NOT NULL ORDER BY id LIMIT 100",
                    (cursor,),
                )
                if not rows:
                    return
                for row in rows:
                    cursor = row["id"]
                    try:
                        self.cfg.master.decrypt(row["secret"].encode())
                    except InvalidToken:
                        value = self.cfg.master.encrypt(self.decrypt(row["secret"]).encode()).decode()
                        await conn.execute("UPDATE api_keys SET secret=? WHERE id=?", (value, cursor))


def catalog_has(row, route):
    return route.upstream in json.loads(row["catalog"] or "[]")

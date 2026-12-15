import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from dotenv import load_dotenv

KEY_VARIABLES = {
    "nara": "NARA_ROUTER_API_KEYS", "hub": "AIHUBMIX_API_KEYS",
    "aether": "AETHERCOMPUTEE_API_KEYS", "million": "MILLIONSEEK_API_KEYS",
    "silvr": "SILVR_AI_API_KEYS", "infer": "INFERWAY_API_KEYS",
    "kit": "KITANI_API_KEYS", "forty": "FORTYTWO_API_KEYS",
}


class Config:
    def __init__(self):
        load_dotenv()
        self.token = os.environ["BOT_TOKEN"].strip()
        self.admins = {int(value) for value in os.environ["ADMIN_IDS"].replace(",", " ").split()}
        self.url = os.environ["WEBAPP_URL"].strip()
        url = urlsplit(self.url)
        if (not self.token or not self.admins or min(self.admins) <= 0 or url.scheme != "https"
                or not url.netloc or url.username or url.password or url.path not in ("", "/")
                or url.fragment or url.query):
            raise ValueError("Проверьте BOT_TOKEN, ADMIN_IDS и корневой HTTPS WEBAPP_URL")
        self.origin = f"{url.scheme}://{url.netloc}"
        self.port = int(os.getenv("PORT", "8000"))
        self.data = Path(os.getenv("DATA_DIR", "/app/data")).resolve()
        value = os.getenv("DATABASE_URL", "")
        if value and not value.startswith("sqlite+aiosqlite:///"):
            raise ValueError("DATABASE_URL должен указывать на SQLite")
        self.database = Path(value.removeprefix("sqlite+aiosqlite:///") or self.data / "ai_assistant.db").resolve()
        if not self.database.is_relative_to(self.data):
            raise ValueError("DATABASE_URL должен находиться в DATA_DIR")
        self.master = Fernet(os.environ["API_KEYS_MASTER_KEY"])
        self.old_masters = [Fernet(v) for v in json.loads(os.getenv("API_KEYS_OLD_MASTER_KEYS", "[]"))]
        self.secret = os.environ["SESSION_SECRET"].encode()
        if len(self.secret) < 32:
            raise ValueError("SESSION_SECRET должен содержать минимум 32 байта")
        self.fingerprint_secret = os.getenv("KEY_FINGERPRINT_SECRET", "").encode() or self.secret
        if len(self.fingerprint_secret) < 32:
            raise ValueError("KEY_FINGERPRINT_SECRET должен содержать минимум 32 байта")
        self.allow_paid = os.getenv("ALLOW_PAID_REQUESTS", "false").lower() == "true"
        self.key_arrays = {}
        for provider, name in KEY_VARIABLES.items():
            try:
                keys = json.loads(os.getenv(name, "[]"))
                if not isinstance(keys, list):
                    raise ValueError
            except ValueError:
                raise ValueError(f"{name} должен содержать JSON-массив") from None
            self.key_arrays[provider] = keys

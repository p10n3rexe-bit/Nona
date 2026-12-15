import json

import pytest
from cryptography.fernet import Fernet

from app.config import KEY_VARIABLES, OLD_MASTER_KEYS, Config


@pytest.fixture
def config_env(monkeypatch, tmp_path):
    monkeypatch.setattr("app.config.load_dotenv", lambda: None)
    for name in (*KEY_VARIABLES.values(), OLD_MASTER_KEYS, "DATABASE_URL", "KEY_FINGERPRINT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "BOT_TOKEN": "12345:testbot",
        "ADMIN_IDS": "999",
        "WEBAPP_URL": "https://test.invalid/",
        "DATA_DIR": str(tmp_path),
        "API_KEYS_MASTER_KEY": Fernet.generate_key().decode(),
        "SESSION_SECRET": "s" * 40,
    }.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("value", [None, "", "  ", "[]"])
def test_optional_key_arrays(config_env, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(OLD_MASTER_KEYS, value)
        monkeypatch.setenv("NARA_ROUTER_API_KEYS", value)
    cfg = Config()
    assert cfg.old_masters == []
    assert cfg.key_arrays["nara"] == []


@pytest.mark.parametrize("value", ["[unquoted-secret]", "{}", "[null]", '["bad-secret"]'])
def test_invalid_rotation_value_is_reported_without_secrets(config_env, monkeypatch, value):
    monkeypatch.setenv(OLD_MASTER_KEYS, value)
    with pytest.raises(ValueError, match=OLD_MASTER_KEYS) as exc:
        Config()
    assert value not in str(exc.value)
    assert exc.value.__suppress_context__ or exc.value.__context__ is None


def test_rotation_preserves_valid_old_keys(config_env, monkeypatch):
    old_key = Fernet.generate_key()
    monkeypatch.setenv(OLD_MASTER_KEYS, json.dumps([old_key.decode()]))
    encoded = Fernet(old_key).encrypt(b"test-provider-key")
    assert Config().old_masters[0].decrypt(encoded) == b"test-provider-key"

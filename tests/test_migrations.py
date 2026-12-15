from pathlib import Path

from app.db import DB, one


async def test_retiring_kitani_preserves_history(tmp_path):
    db = DB(tmp_path / "existing.sqlite3")
    migrations = Path(__file__).resolve().parents[1] / "app" / "migrations"
    async with db.connect() as conn:
        for path in sorted(migrations.glob("00[1-3]_*.sql")):
            await conn.executescript(path.read_text())
        await conn.executescript("""
            PRAGMA user_version=3;
            INSERT INTO providers(id,name) VALUES ('kit','Kitani'), ('infer','Inferway');
            INSERT INTO models VALUES ('Auto'), ('Qwen4 35B-A3B'), ('Qwen4 35B-A3B Uncensored');
            INSERT INTO model_routes(id,model,provider,spec,enabled,priority) VALUES
                ('kit-qwen','Qwen4 35B-A3B','kit','{}',1,10),
                ('kit-qwen-u','Qwen4 35B-A3B Uncensored','kit','{}',1,20),
                ('infer-qwen-u','Qwen4 35B-A3B Uncensored','infer','{}',1,10);
            INSERT INTO quota_groups(provider,name) VALUES ('kit','default');
            INSERT INTO api_keys(provider,group_name,label,mask,fingerprint,secret,status)
                VALUES ('kit','default','Key','masked','fingerprint','encrypted','enabled');
            INSERT INTO users VALUES (1,'User','',NULL,'approved',1);
            INSERT INTO chats VALUES ('chat',1,'History','Qwen4 35B-A3B',1,1);
            INSERT INTO user_settings VALUES (1,'Qwen4 35B-A3B');
            INSERT INTO messages(chat_id,role,text,created,status,model,route)
                VALUES ('chat','assistant','Previous answer',1,'completed','Qwen4 35B-A3B','kit-qwen');
        """)

    await db.migrate()
    await db.migrate()
    async with db.connect() as conn:
        assert not await one(conn, "SELECT 1 FROM model_routes WHERE provider='kit'")
        assert (await one(conn, "SELECT enabled FROM model_routes WHERE id='infer-qwen-u'"))[0] == 1
        assert tuple(await one(conn, "SELECT status,secret FROM api_keys")) == ("disabled", "encrypted")
        assert (await one(conn, "SELECT model FROM chats WHERE id='chat'"))[0] == "Auto"
        assert (await one(conn, "SELECT model FROM user_settings WHERE user_id=1"))[0] == "Auto"
        assert tuple(await one(conn, "SELECT text,route FROM messages")) == ("Previous answer", "kit-qwen")
        assert not await one(conn, "PRAGMA foreign_key_check")

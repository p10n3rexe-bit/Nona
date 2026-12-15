CREATE TABLE users (
 id INTEGER PRIMARY KEY, first TEXT NOT NULL, last TEXT NOT NULL, username TEXT,
 status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','revoked','blocked')),
 created INTEGER NOT NULL
);
CREATE TABLE access_requests (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 status TEXT NOT NULL, created INTEGER NOT NULL, decided INTEGER, admin INTEGER
);
CREATE INDEX access_status ON access_requests(status,id);
CREATE UNIQUE INDEX one_pending ON access_requests(user_id) WHERE status='pending';
CREATE TABLE sessions (
 token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 expires INTEGER NOT NULL, refresh_after INTEGER NOT NULL, UNIQUE(user_id,token)
);
CREATE INDEX session_user ON sessions(user_id);
CREATE TABLE logins (hash TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, rules TEXT NOT NULL DEFAULT '{}');
CREATE TABLE models (id TEXT PRIMARY KEY);
CREATE TABLE model_routes (
 id TEXT PRIMARY KEY, model TEXT NOT NULL REFERENCES models(id), provider TEXT NOT NULL REFERENCES providers(id),
 spec TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL, rules TEXT NOT NULL DEFAULT '{}',
 paused INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE quota_groups (
 provider TEXT NOT NULL REFERENCES providers(id), name TEXT NOT NULL, rules TEXT NOT NULL DEFAULT '{}',
 reviewed INTEGER NOT NULL DEFAULT 0, free_only INTEGER NOT NULL DEFAULT 0, cooldown INTEGER NOT NULL DEFAULT 0,
 locked INTEGER NOT NULL DEFAULT 0, remaining INTEGER, PRIMARY KEY(provider,name)
);
CREATE TABLE api_keys (
 id INTEGER PRIMARY KEY, provider TEXT NOT NULL REFERENCES providers(id), group_name TEXT NOT NULL,
 label TEXT NOT NULL, mask TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE, secret TEXT,
 status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 10, checked INTEGER NOT NULL DEFAULT 0, catalog TEXT,
 error TEXT, used INTEGER NOT NULL DEFAULT 0, rules TEXT NOT NULL DEFAULT '{}',
 FOREIGN KEY(provider,group_name) REFERENCES quota_groups(provider,name)
);
CREATE INDEX key_pool ON api_keys(provider,status,checked,priority,used,id);
CREATE TABLE chats (
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), title TEXT NOT NULL,
 model TEXT NOT NULL REFERENCES models(id), created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE INDEX chat_owner ON chats(user_id,updated DESC);
CREATE TABLE messages (
 id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE, role TEXT NOT NULL,
 text TEXT NOT NULL, created INTEGER NOT NULL, status TEXT NOT NULL, model TEXT, route TEXT, retry_of INTEGER
);
CREATE INDEX message_chat ON messages(chat_id,id);
CREATE TABLE requests (
 id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
 user_id INTEGER NOT NULL REFERENCES users(id), input INTEGER NOT NULL REFERENCES messages(id),
 output INTEGER REFERENCES messages(id), model TEXT NOT NULL, route TEXT, status TEXT NOT NULL,
 created INTEGER NOT NULL, finished INTEGER, error TEXT, usage TEXT
);
CREATE UNIQUE INDEX active_user ON requests(user_id) WHERE status='running';
CREATE INDEX request_chat ON requests(chat_id,created);
CREATE TABLE attachments (
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
 name TEXT NOT NULL, mime TEXT NOT NULL, pages INTEGER NOT NULL, content BLOB NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX attachment_user ON attachments(user_id,created);
CREATE INDEX attachment_message ON attachments(message_id);
CREATE TABLE request_events (
 id INTEGER PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
 type TEXT NOT NULL, created INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX events_request ON request_events(request_id,id);
CREATE TABLE usage_records (
 id INTEGER PRIMARY KEY, request_id TEXT NOT NULL, route TEXT NOT NULL, provider TEXT NOT NULL,
 group_name TEXT NOT NULL, key_id INTEGER NOT NULL, created INTEGER NOT NULL, active INTEGER NOT NULL,
 input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, credits INTEGER NOT NULL DEFAULT 0,
 estimated INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX usage_request ON usage_records(request_id);
CREATE INDEX usage_group ON usage_records(provider,group_name,created);
CREATE TABLE quota_windows (
 scope TEXT NOT NULL, window TEXT NOT NULL, start INTEGER NOT NULL, requests INTEGER NOT NULL,
 input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, credits INTEGER NOT NULL,
 PRIMARY KEY(scope,window,start)
);
CREATE TABLE admin_audit (
 id INTEGER PRIMARY KEY, actor INTEGER NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE user_settings (
 user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, model TEXT NOT NULL REFERENCES models(id)
);
CREATE TABLE bot_outbox (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, user_id INTEGER NOT NULL, data TEXT NOT NULL,
 due INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0
);

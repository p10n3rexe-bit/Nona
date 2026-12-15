import asyncio
import json
import logging
from datetime import UTC, datetime

from aiogram import Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from .access import change_access, decide, start_user
from .catalog import PROVIDERS, ROUTES
from .db import all_rows, audit, dump, now, one
from .keys import LABEL
from .quota import RULE_FIELDS

LOG = logging.getLogger(__name__)
PAGE = 8
STATUSES = {
    "pending": "Заявка на доступ отправлена. Ожидайте одобрения администратора.",
    "approved": "Доступ одобрен",
    "rejected": "Заявка отклонена. Повторная заявка доступна по решению администратора.",
    "revoked": "Доступ отозван.",
    "blocked": "Доступ заблокирован.",
}
NOTICE = ("Запросы и вложения передаются внешним AI-провайдерам. Они могут хранить их "
          "по своим условиям. Избегайте передачи чувствительных данных.")


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
    ])


def pages(prefix, page, more):
    buttons = []
    if page > 0:
        buttons.append(("‹", f"{prefix}:{page - 1}"))
    if more:
        buttons.append(("›", f"{prefix}:{page + 1}"))
    return buttons


def time_label(value):
    return datetime.fromtimestamp(value, UTC).strftime("%d.%m %H:%M UTC") if value else "—"


def access_button(request_id):
    return keyboard([("Одобрить", f"grant:{request_id}"), ("Отклонить", f"reject:{request_id}")])


def launch(url):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть AI", web_app=WebAppInfo(url=url))
    ]])


def rules_from(raw):
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) - (RULE_FIELDS | {"free_only", "remaining"}):
        raise ValueError
    for name, count in value.items():
        if type(count) is not int or count < (0 if name in ("free_only", "remaining", "rolling_day") else 1):
            if name != "day_offset" or type(count) is not int:
                raise ValueError
        if name in ("free_only", "rolling_day") and count not in (0, 1):
            raise ValueError
        if name == "day_offset" and not -840 <= count <= 840:
            raise ValueError
        if count > 10**12:
            raise ValueError
    return value


class BotService:
    def __init__(self, svc):
        self.svc = svc
        self.bot = svc.bot
        self.cfg = svc.cfg
        self.db = svc.db
        self.pending = {}
        self.user_locks = {}
        self.dp = Dispatcher(disable_fsm=True)
        self.router = Router()
        self.router.message.filter(F.chat.type == "private")
        self.router.callback_query.filter(F.message.chat.type == "private")
        self.dp.include_router(self.router)
        self.router.message.register(self.cancel_input, Command("cancel"))
        self.router.message.register(self.secret_input, lambda message: self.has_secret(message.from_user.id))
        self.router.message.register(self.on_start, CommandStart())
        self.router.message.register(self.on_admin, Command("admin"))
        self.router.message.register(self.on_admin, F.text == "Настройки")
        self.router.message.register(self.input, F.text)
        self.router.callback_query.register(self.button)
        self.dp.errors.register(self.error)

    async def error(self, event):
        LOG.error("Ошибка обработки Telegram (%s)", type(event.exception).__name__)
        return True

    def lock(self, user):
        # A fixed number of locks also serializes menu edits and approval notifications per user.
        return self.user_locks.setdefault(user % 64, asyncio.Lock())

    async def send_access(self, user, text):
        async with self.lock(user):
            async with self.db.connect() as conn:
                row = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
                if not row or row[0] != "approved":
                    return
            await self.bot.set_chat_menu_button(
                chat_id=user, menu_button=MenuButtonWebApp(text="Открыть AI", web_app=WebAppInfo(url=self.cfg.url))
            )
            message = await self.bot.send_message(user, f"{text}\n\n{NOTICE}", reply_markup=launch(self.cfg.url))
            async with self.db.connect(True) as conn:
                await conn.execute("INSERT OR IGNORE INTO launch_buttons VALUES(?,?)", (user, message.message_id))

    async def remove_access(self, user, status):
        async with self.lock(user):
            async with self.db.connect() as conn:
                current = await one(conn, "SELECT status FROM users WHERE id=?", (user,))
                buttons = await all_rows(conn, "SELECT message_id FROM launch_buttons WHERE user_id=?", (user,))
            if not current or current[0] != status:
                return
            await self.bot.set_chat_menu_button(chat_id=user, menu_button=MenuButtonDefault())
            for row in buttons:
                try:
                    await self.bot.edit_message_reply_markup(chat_id=user, message_id=row[0], reply_markup=None)
                except TelegramBadRequest:
                    pass
                async with self.db.connect(True) as conn:
                    await conn.execute("DELETE FROM launch_buttons WHERE user_id=? AND message_id=?", (user, row[0]))
            await self.bot.send_message(user, STATUSES[status])

    async def on_start(self, message):
        sender = message.from_user
        if not sender or sender.id != message.chat.id:
            return
        status, _ = await start_user(self.db, sender, self.cfg.admins)
        if status == "approved":
            await self.send_access(sender.id, STATUSES[status])
        else:
            await message.answer(STATUSES[status])

    async def on_admin(self, message):
        if message.from_user.id not in self.cfg.admins or message.chat.id != message.from_user.id:
            await message.answer("Команда доступна администратору.")
            return
        await message.answer("Настройки", reply_markup=self.home())

    @staticmethod
    def home():
        return keyboard(
            [("Заявки", "requests:0"), ("Пользователи", "users:0")],
            [("Провайдеры и API-ключи", "providers")], [("Модели", "routes:0"), ("Лимиты", "limits")],
            [("Статистика", "stats"), ("Состояние сервисов", "health")],
        )

    async def deliver(self, item):
        data = json.loads(item["data"])
        user = item["user_id"]
        kind = item["kind"]
        if kind == "request":
            async with self.db.connect() as conn:
                row = await one(
                    conn, """SELECT r.id,r.created,u.id AS uid,u.first,u.last,u.username
                             FROM access_requests r JOIN users u ON u.id=r.user_id
                             WHERE r.id=? AND r.status='pending'""", (data["id"],),
                )
            if row:
                text = (f"Заявка №{row['id']}\nИмя: {row['first']} {row['last']}\n"
                        f"Username: {('@' + row['username']) if row['username'] else 'не указан'}\n"
                        f"Telegram ID: {row['uid']}\nВремя: {time_label(row['created'])}")
                await self.bot.send_message(user, text, reply_markup=access_button(row["id"]))
        elif kind == "approved":
            await self.send_access(user, STATUSES[kind])
        elif kind == "alert":
            await self.bot.send_message(user, data["text"])
        else:
            await self.remove_access(user, kind)

    async def outbox(self):
        while True:
            try:
                async with self.db.connect() as conn:
                    items = await all_rows(conn, "SELECT * FROM bot_outbox WHERE due<=? ORDER BY id LIMIT 12", (now(),))
                for item in items:
                    delay = 0
                    try:
                        await self.deliver(item)
                    except (TelegramForbiddenError, TelegramBadRequest):
                        LOG.warning("Telegram не доставил уведомление %s", item["kind"])
                    except TelegramRetryAfter as exc:
                        delay = exc.retry_after + 1
                    except TelegramAPIError:
                        delay = min(3600, 10 * 2 ** min(item["tries"], 8))
                    async with self.db.connect(True) as conn:
                        if delay:
                            await conn.execute("UPDATE bot_outbox SET tries=tries+1,due=? WHERE id=?",
                                               (now() + delay, item["id"]))
                        else:
                            await conn.execute("DELETE FROM bot_outbox WHERE id=?", (item["id"],))
            except Exception as exc:
                LOG.error("Очередь Telegram (%s)", type(exc).__name__)
            await asyncio.sleep(1)

    async def show(self, callback, text, markup):
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                await callback.message.answer(text, reply_markup=markup)

    async def button(self, callback):
        actor = callback.from_user.id
        if actor not in self.cfg.admins or callback.message.chat.id != actor:
            await callback.answer("Недостаточно прав.", show_alert=True)
            return
        await callback.answer()
        data = (callback.data or "").split(":")
        action, args = data[0], data[1:]
        try:
            await self.action(callback, actor, action, args)
        except (IndexError, ValueError, PermissionError, KeyError):
            await callback.message.answer("Команда недоступна или устарела. Откройте /admin.")

    async def action(self, cb, actor, action, args):
        if action in ("grant", "reject"):
            done = await decide(self.db, self.cfg, actor, int(args[0]), action == "grant")
            await self.show(cb, "Заявка обработана." if done else "Заявка уже закрыта.", self.home())
        elif action == "home":
            await self.show(cb, "Настройки", self.home())
        elif action in ("users", "requests", "routes"):
            await self.list_view(cb, action, int(args[0]))
        elif action == "request":
            identifier = int(args[0])
            async with self.db.connect() as conn:
                row = await one(conn, """SELECT r.created,u.* FROM access_requests r JOIN users u ON u.id=r.user_id
                                         WHERE r.id=? AND r.status='pending'""", (identifier,))
            if not row:
                await self.list_view(cb, "requests", 0)
                return
            username = '@' + row['username'] if row['username'] else 'не указан'
            await self.show(cb, f"{row['first']} {row['last']}\n{username}\nID: {row['id']}\n{time_label(row['created'])}",
                            access_button(identifier))
        elif action == "user":
            await self.user_view(cb, int(args[0]))
        elif action == "access":
            user, status = int(args[0]), args[1]
            if status not in ("revoked", "blocked", "pending"):
                raise ValueError
            if len(args) == 2:
                await self.show(cb, f"Подтвердите изменение доступа для {user}.",
                                keyboard([("Подтвердить", f"access:{user}:{status}:yes"), ("Назад", f"user:{user}")]))
            elif args[2] == "yes":
                changed = await change_access(self.db, self.cfg, actor, user, status)
                if changed:
                    await self.svc.generation.cancel_user(user)
                await self.user_view(cb, user)
        elif action == "providers":
            await self.show(cb, "Провайдеры и API-ключи", keyboard(
                *[[(label, f"keys:{pid}:0")] for pid, (label, _) in PROVIDERS.items()],
                [("Назад", "home")],
            ))
        elif action == "keys":
            await self.key_list(cb, args[0], int(args[1]))
        elif action == "key":
            await self.key_view(cb, int(args[0]))
        elif action == "newkey":
            provider = args[0]
            if provider not in PROVIDERS:
                raise ValueError
            await self.prompt(cb, actor, "label", provider, "Введите метку и группу квоты через |. Пример: Основной | account1")
        elif action in ("verify", "enable", "disable", "delete"):
            await self.key_action(cb, actor, action, int(args[0]), args[1:] == ["yes"])
        elif action == "route":
            await self.route_view(cb, args[0])
        elif action == "rtoggle":
            identifier = args[0]
            if not ROUTES[identifier].verified:
                raise ValueError
            async with self.db.connect(True) as conn:
                await conn.execute("UPDATE model_routes SET enabled=1-enabled,paused=0,failures=0 WHERE id=?", (identifier,))
                await audit(conn, actor, "route.toggle", identifier)
            await self.route_view(cb, identifier)
        elif action in ("priority", "rules", "group"):
            scope, identifier = args[:2]
            if action == "priority":
                instructions = "Введите приоритет от 0 до 1000. Меньшее число обслуживается раньше."
            elif action == "group":
                instructions = (
                    'Лимиты группы ключей. Обязательные поля: rpm, parallel и free_only.\n'
                    'Если проверены условия использования и аккаунт не может списать платный баланс, '
                    'пример ввода: {"rpm":10,"tpd":50000,"parallel":1,"free_only":1}.\n'
                    'При free_only:0 укажите budget в микродолларах USD за месяц, а input_rate и output_rate '
                    'в микродолларах USD за 1 млн токенов. Для 100milionseek добавьте remaining из кабинета. '
                    'Для разблокировки после 402/403 отправьте актуальные настройки снова.\n'
                    'Дополнительные поля: ' + ", ".join(sorted(RULE_FIELDS - {
                        "rpm", "parallel", "budget", "input_rate", "output_rate",
                    })) + "."
                )
            else:
                level = {"p": "провайдера/IP", "k": "одного ключа", "r": "маршрута"}[scope]
                fields = RULE_FIELDS - {"budget", "input_rate", "output_rate"}
                instructions = (
                    f'Лимиты {level}. Отправьте JSON, например '
                    '{"rpm":10,"tpd":50000,"parallel":1}.\n'
                    'Поля: ' + ", ".join(sorted(fields)) + ".\n"
                    'Поле free_only задаётся в карточке ключа через «Настроить лимиты группы».'
                )
            await self.prompt(cb, actor, action, (scope, identifier), instructions)
        elif action in ("limits", "stats", "health"):
            await self.overview(cb, action)

    async def list_view(self, cb, action, page):
        if not 0 <= page <= 100000:
            raise ValueError
        sql, fmt = {
            "users": ("SELECT * FROM users ORDER BY id", lambda r: (f"{r['first']} · {r['id']} · {r['status']}", f"user:{r['id']}")),
            "routes": ("SELECT * FROM model_routes ORDER BY model,priority", lambda r: (
                f"{'●' if r['enabled'] else '○'} {r['model']} · {r['provider']}", f"route:{r['id']}")),
            "requests": ("""SELECT r.id,u.first,u.id AS uid FROM access_requests r JOIN users u ON u.id=r.user_id
                            WHERE r.status='pending' ORDER BY r.id""", lambda r: (
                                f"№{r['id']} · {r['first']} · {r['uid']}", f"request:{r['id']}")),
        }[action]
        async with self.db.connect() as conn:
            rows = await all_rows(conn, sql + " LIMIT ? OFFSET ?", (PAGE + 1, page * PAGE))
        buttons = [[fmt(row)] for row in rows[:PAGE]]
        nav = pages(action, page, len(rows) > PAGE)
        await self.show(cb, {"users": "Пользователи", "routes": "Модели", "requests": "Ожидающие заявки"}[action],
                        keyboard(*buttons, nav, [("Назад", "home")]) if nav else keyboard(*buttons, [("Назад", "home")]))

    async def user_view(self, cb, user):
        async with self.db.connect() as conn:
            row = await one(conn, "SELECT * FROM users WHERE id=?", (user,))
        if not row:
            raise ValueError
        text = f"{row['first']} {row['last']}\nTelegram ID: {user}\nСтатус: {row['status']}"
        await self.show(cb, text, keyboard(
            [("Отозвать", f"access:{user}:revoked"), ("Блокировать", f"access:{user}:blocked")],
            [("Открыть повторную заявку", f"access:{user}:pending")], [("Назад", "users:0")],
        ))

    async def key_list(self, cb, provider, page):
        if not 0 <= page <= 100000:
            raise ValueError
        async with self.db.connect() as conn:
            rows = await all_rows(conn, "SELECT * FROM api_keys WHERE provider=? AND status<>'deleted' ORDER BY id LIMIT ? OFFSET ?",
                                  (provider, PAGE + 1, page * PAGE))
        buttons = [[(f"{row['label']} {row['mask']} · {row['status']}", f"key:{row['id']}")] for row in rows[:PAGE]]
        nav = pages(f"keys:{provider}", page, len(rows) > PAGE)
        if nav:
            buttons.append(nav)
        await self.show(cb, PROVIDERS[provider][0], keyboard(
            *buttons, [("Добавить", f"newkey:{provider}"), ("Лимит провайдера/IP", f"rules:p:{provider}")],
            [("Назад", "providers")],
        ))

    async def key_view(self, cb, identifier):
        async with self.db.connect() as conn:
            item = await one(conn, """SELECT k.*,g.cooldown,g.locked,g.remaining,g.reviewed,g.rules AS gr
                FROM api_keys k JOIN quota_groups g ON g.provider=k.provider AND g.name=k.group_name
                WHERE k.id=? AND k.status<>'deleted'""", (identifier,))
            if not item or item["provider"] not in PROVIDERS:
                raise ValueError
            count = await one(conn, """SELECT count(*),coalesce(sum(input_tokens+output_tokens),0),coalesce(sum(credits),0)
                FROM usage_records WHERE provider=? AND group_name=? AND created>=?""",
                (item["provider"], item["group_name"], now() // 86400 * 86400))
        text = (f"{item['label']} {item['mask']}\nСтатус: {item['status']}\nГруппа: {item['group_name']}\n"
                f"Проверка каталога: {'да' if item['checked'] else 'нет'}\n"
                f"Группа подтверждена: {'да' if item['reviewed'] else 'нет'}\n"
                f"Блокировка группы: {'да' if item['locked'] else 'нет'}\n"
                f"Лимиты группы: {item['gr']}\nПриоритет: {item['priority']}\n"
                f"Сегодня UTC: {count[0]} запросов, {count[1]} токенов, {count[2]} мкUSD\n"
                f"Известный остаток: {item['remaining'] if item['remaining'] is not None else 'нет данных'}\n"
                f"Следующая доступность: {time_label(item['cooldown'])}\nОшибка: {item['error'] or '—'}")
        await self.show(cb, text, keyboard(
            [("Проверить", f"verify:{identifier}"), ("Приоритет", f"priority:k:{identifier}")],
            [("Включить", f"enable:{identifier}"), ("Отключить", f"disable:{identifier}")],
            [("Лимиты ключа", f"rules:k:{identifier}"), ("Настроить лимиты группы", f"group:g:{identifier}")],
            [("Удалить", f"delete:{identifier}"), ("Назад", f"keys:{item['provider']}:0")],
        ))

    async def key_action(self, cb, actor, action, identifier, yes):
        if action == "verify":
            await cb.message.answer(await self.svc.keys.validate(identifier, actor))
            await self.key_view(cb, identifier)
            return
        if action == "delete" and not yes:
            await self.show(cb, "Удалить ключ? Этот ключ нельзя будет импортировать снова.",
                            keyboard([("Удалить", f"delete:{identifier}:yes"), ("Назад", f"key:{identifier}")]))
            return
        status = {"enable": "enabled", "disable": "disabled", "delete": "deleted"}[action]
        async with self.db.connect(True) as conn:
            item = await one(conn, "SELECT provider FROM api_keys WHERE id=? AND status<>'deleted'", (identifier,))
            if not item or item["provider"] not in PROVIDERS:
                raise ValueError
            await conn.execute("""UPDATE api_keys SET status=?,secret=CASE WHEN ?='deleted' THEN NULL ELSE secret END
                                  WHERE id=?""", (status, status, identifier))
            await audit(conn, actor, f"key.{action}", identifier)
        if action == "delete":
            await self.key_list(cb, item[0], 0)
        else:
            await self.key_view(cb, identifier)

    async def route_view(self, cb, identifier):
        route = ROUTES[identifier]
        async with self.db.connect() as conn:
            row = await one(conn, "SELECT * FROM model_routes WHERE id=?", (identifier,))
        text = (f"{route.model} · {PROVIDERS[route.provider][0]}\nID: {route.upstream}\n"
                f"Контекст: {route.context or 'не подтверждён'}\nДокументация: {'проверена' if route.verified else 'ограничена'}\n"
                f"Статус: {'включён' if row['enabled'] else 'отключён'}\nПриоритет: {row['priority']}\n"
                f"Тариф: {route.pricing}\nПауза: {time_label(row['paused'])}\nЛимиты: {row['rules']}")
        buttons = [[("Приоритет", f"priority:r:{identifier}"), ("Лимиты", f"rules:r:{identifier}")]]
        if route.verified:
            buttons.insert(0, [("Переключить", f"rtoggle:{identifier}")])
        await self.show(cb, text, keyboard(*buttons, [("Назад", "routes:0")]))

    async def overview(self, cb, action):
        async with self.db.connect() as conn:
            if action == "stats":
                rows = await all_rows(conn, """SELECT provider,count(*) n,sum(input_tokens+output_tokens) t,
                     sum(estimated) e,sum(credits) c FROM usage_records WHERE created>? GROUP BY provider""", (now() - 86400,))
                text = "За 24 часа\n" + ("\n".join(
                    f"{r['provider']}: {r['n']} попыток · {r['t']} токенов · {r['e']} оценок · {r['c']} мкUSD" for r in rows
                ) or "Запросов пока нет.")
            elif action == "health":
                targets = await all_rows(conn, "SELECT id,failures,paused FROM model_routes WHERE enabled=1")
                text = "SQLite: доступна\nTelegram: polling\n" + ("\n".join(
                    f"{r['id']}: ошибок {r['failures']}, пауза до {time_label(r['paused'])}" for r in targets
                ) or "Нет включённых маршрутов.")
            else:
                text = "Лимиты доступны в карточках провайдеров, групп ключей и маршрутов."
        await self.show(cb, text, keyboard([("Провайдеры", "providers"), ("Модели", "routes:0")], [("Назад", "home")]))

    async def prompt(self, cb, actor, stage, data, text):
        self.pending[actor] = (stage, data, now() + 300)
        await cb.message.answer(text + "\nОтмена: /cancel")

    def has_secret(self, actor):
        item = self.pending.get(actor)
        return bool(actor in self.cfg.admins and item and item[0] == "secret")

    async def cancel_input(self, message):
        if self.pending.pop(message.from_user.id, None):
            await message.answer("Ввод отменён.")

    async def secret_input(self, message):
        actor = message.from_user.id
        if message.chat.id != actor or actor not in self.cfg.admins:
            return
        item = self.pending.pop(actor, None)
        if not item:
            return
        try:
            await message.delete()
        except TelegramAPIError:
            await message.answer("Telegram не удалил сообщение. Удалите его вручную. Этот чат без сквозного шифрования.")
        if item[2] < now():
            await message.answer("Время ввода истекло. Начните заново через /admin.")
            return
        try:
            provider, label, group = item[1]
            identifier = await self.svc.keys.add(provider, (message.text or "").strip(), label, group, actor)
        except ValueError:
            await message.answer("Формат ключа некорректен. Начните заново через /admin.")
            return
        if not identifier:
            await message.answer("Этот ключ уже есть в реестре или ранее был удалён.")
            return
        await message.answer(await self.svc.keys.validate(identifier, actor),
                             reply_markup=keyboard([("Карточка ключа", f"key:{identifier}")]))

    async def input(self, message):
        actor = message.from_user.id
        if actor not in self.cfg.admins or message.chat.id != actor:
            return
        item = self.pending.pop(actor, None)
        if not item:
            return
        stage, value, expires = item
        if expires < now():
            await message.answer("Время ввода истекло.")
            return
        text = message.text.strip()
        try:
            if stage == "label":
                label, group = map(str.strip, text.split("|", 1))
                if not LABEL.fullmatch(label) or not LABEL.fullmatch(group):
                    raise ValueError
                self.pending[actor] = ("secret", (value, label, group), now() + 300)
                await message.answer("Пришлите ключ одним сообщением. Личный чат бота без сквозного шифрования. /cancel — отмена.")
                return
            scope, identifier = value
            table = {"k": "api_keys", "p": "providers", "r": "model_routes", "g": "quota_groups"}[scope]
            if stage != "priority":
                settings = rules_from(text)
                if stage == "rules" and "free_only" in settings:
                    self.pending[actor] = item
                    await message.answer(
                        'Отправьте этот JSON без free_only. Для free_only откройте карточку ключа '
                        'и нажмите «Настроить лимиты группы». Можно повторить ввод или отправить /cancel.'
                    )
                    return
            async with self.db.connect(True) as conn:
                if stage == "priority":
                    number = int(text)
                    if scope not in ("k", "r") or not 0 <= number <= 1000:
                        raise ValueError
                    await conn.execute(f"UPDATE {table} SET priority=? WHERE id=?", (number, identifier))
                else:
                    if stage == "group":
                        free = settings.pop("free_only", None)
                        remaining = settings.pop("remaining", None)
                        if not settings.get("rpm") or not settings.get("parallel") or free is None:
                            raise ValueError
                        if not free and not all(settings.get(name) for name in ("budget", "input_rate", "output_rate")):
                            raise ValueError
                        key = await one(conn, "SELECT provider,group_name FROM api_keys WHERE id=? AND status<>'deleted'", (identifier,))
                        if not key:
                            raise ValueError
                        await conn.execute("""UPDATE quota_groups SET rules=?,reviewed=1,free_only=?,
                            remaining=coalesce(?,remaining),locked=0 WHERE provider=? AND name=?""",
                            (dump(settings), free, remaining, key["provider"], key["group_name"]))
                    else:
                        if set(settings) - RULE_FIELDS or set(settings) & {"budget", "input_rate", "output_rate"}:
                            raise ValueError
                        await conn.execute(f"UPDATE {table} SET rules=? WHERE id=?", (dump(settings), identifier))
                await audit(conn, actor, f"{scope}.{stage}", identifier)
            await message.answer("Настройки сохранены.", reply_markup=self.home())
        except (ValueError, KeyError):
            await message.answer("Проверьте значения и повторите ввод через /admin.")

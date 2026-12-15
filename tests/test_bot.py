from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.bot import BotService
from app.db import all_rows, now, one
from conftest import ADMIN, USER, sender


async def test_bot_approval_and_key_management(running):
    svc, _, _ = running
    svc.bot = SimpleNamespace(
        set_chat_menu_button=AsyncMock(), send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)),
        edit_message_reply_markup=AsyncMock(),
    )
    bot = BotService(svc)
    message = SimpleNamespace(from_user=sender(USER), chat=SimpleNamespace(id=USER), answer=AsyncMock())
    await bot.on_start(message)
    assert message.answer.call_args.args[0].startswith("Заявка на доступ")
    assert not svc.bot.send_message.called
    async with svc.db.connect() as conn:
        item = await one(conn, "SELECT * FROM bot_outbox")
    await bot.deliver(item)
    assert "не указан" in svc.bot.send_message.call_args.args[1]
    callback = SimpleNamespace(
        from_user=sender(USER), message=SimpleNamespace(chat=SimpleNamespace(id=USER), edit_text=AsyncMock()),
        data="grant:1", answer=AsyncMock(),
    )
    await bot.button(callback)
    assert callback.answer.call_args.kwargs["show_alert"]
    callback.from_user = sender(ADMIN)
    callback.message.chat.id = ADMIN
    await bot.button(callback)
    async with svc.db.connect() as conn:
        item = await one(conn, "SELECT * FROM bot_outbox WHERE kind='approved'")
    await bot.deliver(item)
    markup = svc.bot.send_message.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == svc.cfg.url
    assert svc.bot.set_chat_menu_button.call_args.kwargs["chat_id"] == USER

    callback.data = f"access:{USER}:revoked:yes"
    await bot.button(callback)
    async with svc.db.connect() as conn:
        item = await one(conn, "SELECT * FROM bot_outbox WHERE kind='revoked'")
    await bot.deliver(item)
    assert svc.bot.edit_message_reply_markup.called
    assert svc.bot.set_chat_menu_button.call_args.kwargs["menu_button"].type == "default"

    bot.pending[ADMIN] = ("secret", ("infer", "Main", "account"), now() + 10)
    incoming = SimpleNamespace(from_user=sender(ADMIN), chat=SimpleNamespace(id=ADMIN), answer=AsyncMock(),
                               delete=AsyncMock(), text="private-key-for-testing")
    await bot.secret_input(incoming)
    assert incoming.delete.await_count == 1
    assert incoming.text not in str(incoming.answer.call_args)
    async with svc.db.connect() as conn:
        identifier = (await one(conn, "SELECT id FROM api_keys"))[0]
    await bot.key_action(callback, ADMIN, "disable", identifier, False)
    await bot.key_action(callback, ADMIN, "delete", identifier, True)
    async with svc.db.connect() as conn:
        row = await one(conn, "SELECT status,secret FROM api_keys WHERE id=?", (identifier,))
        audit = await all_rows(conn, "SELECT action FROM admin_audit ORDER BY id")
    assert tuple(row) == ("deleted", None)
    assert {"access.approved","access.revoked","key.add","key.disable","key.delete"} <= {r[0] for r in audit}


async def test_free_only_requires_group_form(running):
    svc, _, _ = running
    bot = BotService(svc)
    identifier = await svc.keys.add("nara", "test-nara-key")
    message = SimpleNamespace(
        from_user=sender(ADMIN), chat=SimpleNamespace(id=ADMIN), answer=AsyncMock(),
        text='{"rpm":1,"tpd":20000,"parallel":1,"free_only":1}',
    )
    callback = SimpleNamespace(message=message)
    await bot.action(callback, ADMIN, "rules", ["p", "nara"])
    assert "Лимиты провайдера/IP" in message.answer.call_args.args[0]
    await bot.input(message)
    assert "Настроить лимиты группы" in message.answer.call_args.args[0]
    assert ADMIN in bot.pending

    message.text = '{"rpm":1,"tpd":20000,"parallel":1}'
    await bot.input(message)
    assert message.answer.call_args.args[0] == "Настройки сохранены."
    async with svc.db.connect() as conn:
        group = await one(conn, "SELECT reviewed FROM quota_groups WHERE provider='nara'")
    assert group[0] == 0

    await bot.action(callback, ADMIN, "group", ["g", str(identifier)])
    assert '"free_only":1' in message.answer.call_args.args[0]
    message.text = '{"rpm":1,"tpd":20000,"parallel":1,"free_only":1}'
    await bot.input(message)
    assert message.answer.call_args.args[0] == "Настройки сохранены."
    async with svc.db.connect() as conn:
        group = await one(conn, "SELECT reviewed,free_only FROM quota_groups WHERE provider='nara'")
    assert tuple(group) == (1, 1)

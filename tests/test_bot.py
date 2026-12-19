"""Тесты бота с моками: без токена и без обращений к Telegram."""

import asyncio
import csv
import sys
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendDocument, SendMessage
from aiogram.types import (
    Chat,
    ChatInviteLink,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Message,
    Update,
    User,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot as bot_module  # noqa: E402

OWNER_ID = 111
CHANNEL_ID = -1001234567890
EVENT_DATE = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
ADMIN = User(id=999, is_bot=False, first_name="Администратор")


def make_user(uid: int = 555, username: str | None = "ivan") -> User:
    return User(id=uid, is_bot=False, first_name="Иван", last_name="Петров", username=username)


def make_link(name: str | None = "Акция", url: str = "https://t.me/+akciya") -> ChatInviteLink:
    return ChatInviteLink(
        invite_link=url,
        creator=User(id=1, is_bot=True, first_name="Бот"),
        creates_join_request=False,
        is_primary=False,
        is_revoked=False,
        name=name,
    )


def make_event(
    user: User,
    joined: bool,
    chat_id: int = CHANNEL_ID,
    invite_link: ChatInviteLink | None = None,
    date: datetime = EVENT_DATE,
) -> ChatMemberUpdated:
    return ChatMemberUpdated(
        chat=Chat(id=chat_id, type="channel", title="Тестовый канал"),
        from_user=ADMIN,
        date=date,
        old_chat_member=ChatMemberLeft(user=user) if joined else ChatMemberMember(user=user),
        new_chat_member=ChatMemberMember(user=user) if joined else ChatMemberLeft(user=user),
        invite_link=invite_link,
    )


def make_message(uid: int, text: str = "/start", chat_type: str = "private") -> Message:
    return Message(
        message_id=1,
        date=EVENT_DATE,
        chat=Chat(id=uid, type=chat_type),
        from_user=User(id=uid, is_bot=False, first_name="Пользователь"),
        text=text,
    )


def sent_methods(bot: Bot) -> list:
    return [call.args[1] for call in bot.session.await_args_list]


def sent_messages(bot: Bot) -> list[tuple[int, str]]:
    return [
        (method.chat_id, method.text)
        for method in sent_methods(bot)
        if isinstance(method, SendMessage)
    ]


def read_csv(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "нет BOM в начале файла"
    assert raw.count(b"\xef\xbb\xbf") == 1, "BOM должен быть только один раз"
    return list(csv.reader(raw.decode("utf-8-sig").splitlines(), delimiter=";"))


async def _feed_and_deliver(dp, mock_bot, notifier, updates):
    for i, payload in enumerate(updates, 1):
        await dp.feed_update(mock_bot, Update(update_id=i, **payload))
    task = asyncio.create_task(notifier.worker(mock_bot))
    try:
        await notifier.queue.join()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def run_flow(dp, mock_bot, notifier, updates):
    asyncio.run(_feed_and_deliver(dp, mock_bot, notifier, updates))


@pytest.fixture
def mock_bot() -> Bot:
    return Bot("42:TEST", session=AsyncMock())


@pytest.fixture
def notifier(tmp_path: Path) -> bot_module.NotificationQueue:
    return bot_module.NotificationQueue(tmp_path / "outbox.jsonl")


@pytest.fixture
def dp(tmp_path: Path, notifier):
    return bot_module.create_dispatcher(OWNER_ID, CHANNEL_ID, tmp_path / "log.csv", notifier)


def test_used_update_types_include_chat_member(dp):
    assert set(dp.resolve_used_update_types()) == {"chat_member", "message"}


def test_subscribe_without_link(mock_bot, dp, notifier, tmp_path):
    event = make_event(make_user(), joined=True)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    chat_id, text = messages[0]
    assert chat_id == OWNER_ID
    assert "Иван Петров" in text
    assert "@ivan" in text
    assert "555" in text
    assert "16.12.2026 15:00:00" in text
    assert "подписался" in text
    assert "Администратор" not in text
    assert "Ссылка: не определена" in text
    assert "URL ссылки: не определена" in text

    assert read_csv(tmp_path / "log.csv") == [
        [
            "datetime",
            "status",
            "user_id",
            "full_name",
            "username",
            "link_name",
            "link_url",
            "duration",
            "channel_id",
        ],
        [
            "16.12.2026 15:00:00",
            "подписался",
            "555",
            "Иван Петров",
            "'@ivan",
            "не определена",
            "не определена",
            "",
            str(CHANNEL_ID),
        ],
    ]


def test_subscribe_with_link(mock_bot, dp, notifier, tmp_path):
    link = make_link("Акция", "https://t.me/+akciya")
    event = make_event(make_user(), joined=True, invite_link=link)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    _, text = sent_messages(mock_bot)[0]
    assert "Ссылка: Акция" in text
    assert "URL ссылки: https://t.me/+akciya" in text

    rows = read_csv(tmp_path / "log.csv")
    assert rows[1][5:7] == ["Акция", "https://t.me/+akciya"]
    assert rows[1][7] == ""


def test_unsubscribe_without_join(mock_bot, dp, notifier, tmp_path):
    user = make_user(uid=777, username="maria")
    event = make_event(user, joined=False)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    chat_id, text = sent_messages(mock_bot)[0]
    assert chat_id == OWNER_ID
    assert "отписался" in text
    assert "Иван Петров" in text
    assert "@maria" in text
    assert "777" in text
    assert "Администратор" not in text
    assert "Всего отписок: 1" in text
    assert "Ссылка: не определена" in text
    assert "В канале: нет данных" in text

    rows = read_csv(tmp_path / "log.csv")
    assert rows[1] == [
        "16.12.2026 15:00:00",
        "отписался",
        "777",
        "Иван Петров",
        "'@maria",
        "не определена",
        "не определена",
        "нет данных",
        str(CHANNEL_ID),
    ]


def test_unsubscribe_shows_time_in_channel(mock_bot, dp, notifier, tmp_path):
    user = make_user(uid=555, username="ivan")
    joined_at = EVENT_DATE
    left_at = EVENT_DATE + timedelta(days=2, hours=5, minutes=17)
    events = [
        make_event(user, True, date=joined_at),
        make_event(user, False, date=left_at),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    texts = [text for _, text in sent_messages(mock_bot)]
    assert len(texts) == 2
    assert "В канале:" not in texts[0]
    assert "В канале: 2 дня 5 часов 17 минут" in texts[1]

    rows = read_csv(tmp_path / "log.csv")
    assert rows[1][7] == ""
    assert rows[2][7] == "2 дня 5 часов 17 минут"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0 дней 0 часов 0 минут"),
        (60, "0 дней 0 часов 1 минута"),
        (61 * 60, "0 дней 1 час 1 минута"),
        (2 * 86400 + 5 * 3600 + 17 * 60, "2 дня 5 часов 17 минут"),
        (11 * 3600, "0 дней 11 часов 0 минут"),
        (21 * 3600, "0 дней 21 час 0 минут"),
    ],
)
def test_format_duration(seconds, expected):
    assert bot_module.format_duration(seconds) == expected


def test_unsubscribe_uses_last_join_for_duration(mock_bot, dp, notifier):
    user = make_user(uid=556, username="ivan2")
    events = [
        make_event(user, True, date=EVENT_DATE),
        make_event(user, False, date=EVENT_DATE + timedelta(hours=1)),
        make_event(user, True, date=EVENT_DATE + timedelta(days=1)),
        make_event(user, False, date=EVENT_DATE + timedelta(days=3, hours=2, minutes=30)),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    texts = [text for _, text in sent_messages(mock_bot)]
    assert "В канале: 2 дня 2 часа 30 минут" in texts[3]


def test_unsubscribe_uses_link_from_last_join(mock_bot, dp, notifier, tmp_path):
    user = make_user(uid=700, username="user700")
    link_a = make_link("Акция", "https://t.me/+a")
    link_b = make_link("Розыгрыш", "https://t.me/+b")
    events = [
        make_event(user, True, invite_link=link_a),
        make_event(user, False),
        make_event(user, True, invite_link=link_b),
        make_event(user, False),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    rows = read_csv(tmp_path / "log.csv")
    assert len(rows) == 5
    assert [r[1] for r in rows[1:]] == ["подписался", "отписался", "подписался", "отписался"]
    assert [r[5] for r in rows[1:]] == ["Акция", "Акция", "Розыгрыш", "Розыгрыш"]
    assert [r[6] for r in rows[1:]] == [
        "https://t.me/+a",
        "https://t.me/+a",
        "https://t.me/+b",
        "https://t.me/+b",
    ]

    texts = [text for _, text in sent_messages(mock_bot)]
    assert len(texts) == 4
    assert "Ссылка: Акция" in texts[1]
    assert "Ссылка: Розыгрыш" in texts[3]
    assert "URL ссылки: https://t.me/+b" in texts[3]


def test_no_username(mock_bot, dp, notifier, tmp_path):
    event = make_event(make_user(uid=888, username=None), joined=True)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    _, text = sent_messages(mock_bot)[0]
    assert "Username: нет" in text
    rows = read_csv(tmp_path / "log.csv")
    assert rows[1][4] == "нет"


def test_foreign_channel_ignored(mock_bot, dp, notifier, tmp_path):
    event = make_event(make_user(), joined=True, chat_id=-1009999999999)
    asyncio.run(dp.feed_update(mock_bot, Update(update_id=1, chat_member=event)))

    assert sent_methods(mock_bot) == []
    assert not (tmp_path / "log.csv").exists()
    assert not notifier.path.exists()


def test_two_events_in_row_appended_to_csv(mock_bot, dp, notifier, tmp_path):
    first = make_event(make_user(uid=501, username="first"), joined=True)
    second = make_event(make_user(uid=502, username="second"), joined=False)
    run_flow(dp, mock_bot, notifier, [{"chat_member": first}, {"chat_member": second}])

    rows = read_csv(tmp_path / "log.csv")
    assert rows[0] == bot_module.CSV_HEADER
    assert len(rows) == 3
    assert [r[1] for r in rows[1:]] == ["подписался", "отписался"]
    assert [r[2] for r in rows[1:]] == ["501", "502"]
    assert len(sent_messages(mock_bot)) == 2


def test_locked_csv_saved_to_pending_and_flushed(mock_bot, dp, notifier, tmp_path, monkeypatch):
    csv_path = tmp_path / "log.csv"
    pending = tmp_path / "pending.csv"
    real_write_rows = bot_module.write_rows
    locked = True

    def write_rows(path, rows):
        if locked and path == csv_path:
            raise PermissionError("файл открыт в Excel")
        real_write_rows(path, rows)

    monkeypatch.setattr(bot_module, "write_rows", write_rows)

    first = make_event(make_user(uid=501, username="first"), joined=True)
    second = make_event(make_user(uid=502, username="second"), joined=False)

    async def scenario():
        nonlocal locked
        await dp.feed_update(mock_bot, Update(update_id=1, chat_member=first))
        task = asyncio.create_task(notifier.worker(mock_bot))
        try:
            await notifier.queue.join()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        assert len(sent_messages(mock_bot)) == 1
        assert not csv_path.exists()
        pending_rows = read_csv(pending)
        assert pending_rows[0] == bot_module.CSV_HEADER
        assert len(pending_rows) == 2

        locked = False
        await dp.feed_update(mock_bot, Update(update_id=2, chat_member=second))
        task = asyncio.create_task(notifier.worker(mock_bot))
        try:
            await notifier.queue.join()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    rows = read_csv(csv_path)
    assert rows[0] == bot_module.CSV_HEADER
    assert [r[2] for r in rows[1:]] == ["501", "502"]
    assert [r[1] for r in rows[1:]] == ["подписался", "отписался"]
    assert not pending.exists()


def test_send_error_keeps_notification_in_outbox(mock_bot, dp, notifier, tmp_path):
    csv_path = tmp_path / "log.csv"

    async def failing_send(bot_obj, method, **kwargs):
        # К моменту отправки строка уже должна быть в CSV
        rows = read_csv(csv_path)
        assert len(rows) == 2
        assert rows[1][3] == "Иван Петров"
        raise RuntimeError("Telegram недоступен")

    mock_bot.session = AsyncMock(side_effect=failing_send)
    event = make_event(make_user(), joined=True)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    assert mock_bot.session.await_count == 1
    assert len(read_csv(csv_path)) == 2
    assert len(notifier.pending) == 1
    assert len(notifier.path.read_text(encoding="utf-8").splitlines()) == 1


def test_retry_after_waits_and_retries(mock_bot, notifier, monkeypatch):
    notifier.put(OWNER_ID, "важное уведомление")
    error = TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=7)
    mock_bot.session = AsyncMock(side_effect=[error, None])
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)

    async def run():
        task = asyncio.create_task(notifier.worker(mock_bot))
        try:
            await notifier.queue.join()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(run())
    assert delays == [7]
    assert mock_bot.session.await_count == 2
    assert notifier.pending == []
    methods = [call.args[1] for call in mock_bot.session.await_args_list]
    assert all(isinstance(m, SendMessage) for m in methods)
    assert methods[1].text == "важное уведомление"
    assert notifier.path.read_text(encoding="utf-8") == ""


def test_unsent_notifications_survive_restart(mock_bot, tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    first = bot_module.NotificationQueue(outbox)
    first.put(OWNER_ID, "не потерять")
    mock_bot.session = AsyncMock(side_effect=RuntimeError("сеть недоступна"))

    async def fail_run():
        task = asyncio.create_task(first.worker(mock_bot))
        try:
            await first.queue.join()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(fail_run())
    assert len(first.pending) == 1 and outbox.exists()

    mock_bot.session = AsyncMock()
    second = bot_module.NotificationQueue(outbox)
    second.load()
    assert len(second.pending) == 1 and second.queue.qsize() == 1

    async def ok_run():
        task = asyncio.create_task(second.worker(mock_bot))
        try:
            await second.queue.join()
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(ok_run())
    assert second.pending == []
    assert sent_messages(mock_bot) == [(OWNER_ID, "не потерять")]
    assert outbox.read_text(encoding="utf-8") == ""


def test_stats_by_links(mock_bot, dp, notifier):
    user1 = make_user(uid=801, username="u1")
    user2 = make_user(uid=802, username="u2")
    user3 = make_user(uid=803, username="u3")
    user4 = make_user(uid=804, username="u4")
    link_a = make_link("Акция", "https://t.me/+a")
    link_b = make_link("Розыгрыш", "https://t.me/+b")
    events = [
        make_event(user1, True, invite_link=link_a),
        make_event(user2, True, invite_link=link_a),
        make_event(user1, False),
        make_event(user3, True, invite_link=link_b),
        make_event(user4, True),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/stats")}])
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert messages[0][1] == (
        "Статистика по каналам:\n"
        f"{CHANNEL_ID}:\n"
        "  Акция (https://t.me/+a): подписалось 2, отписалось 1, осталось 1\n"
        "  Розыгрыш (https://t.me/+b): подписалось 1, отписалось 0, осталось 1\n"
        "  не определена: подписалось 1, отписалось 0, осталось 1\n"
        "  Отписок всего: 1"
    )

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "/stats")}])
    assert sent_methods(mock_bot) == []


def test_export_csv(mock_bot, dp, notifier, tmp_path):
    csv_path = tmp_path / "log.csv"

    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/export")}])
    assert sent_messages(mock_bot) == [(OWNER_ID, "Данных пока нет.")]

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"chat_member": make_event(make_user(), True, invite_link=make_link())}],
    )
    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/export")}])

    methods = sent_methods(mock_bot)
    assert len(methods) == 1
    doc = methods[0]
    assert isinstance(doc, SendDocument)
    assert doc.chat_id == OWNER_ID
    assert Path(doc.document.path) == csv_path
    assert doc.document.filename == "log.csv"
    assert len(read_csv(csv_path)) == 2

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "/export")}])
    assert sent_methods(mock_bot) == []


def test_newlink_owner(mock_bot, dp, notifier, tmp_path):
    created = make_link("Акция", "https://t.me/+newlink")
    mock_bot.create_chat_invite_link = AsyncMock(return_value=created)
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/newlink Акция")}]
    )

    mock_bot.create_chat_invite_link.assert_awaited_once_with(
        chat_id=CHANNEL_ID, name="Акция"
    )
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert "https://t.me/+newlink" in messages[0][1]
    assert bot_module.load_links(tmp_path / "log.csv") == [
        {
            "name": "Акция",
            "url": "https://t.me/+newlink",
            "channel_id": CHANNEL_ID,
            "deleted": False,
        }
    ]


def test_deletelink_stops_tracking(mock_bot, dp, notifier, tmp_path):
    link = make_link("Акция", "https://t.me/+del")
    mock_bot.create_chat_invite_link = AsyncMock(return_value=link)
    mock_bot.revoke_chat_invite_link = AsyncMock(return_value=link)
    user1 = make_user(uid=901, username="u901")
    user2 = make_user(uid=902, username="u902")
    user3 = make_user(uid=903, username="u903")
    other = make_link("Другая", "https://t.me/+other")

    async def scenario():
        async def drain():
            task = asyncio.create_task(notifier.worker(mock_bot))
            try:
                await notifier.queue.join()
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        await dp.feed_update(
            mock_bot, Update(update_id=1, message=make_message(OWNER_ID, "/newlink Акция"))
        )
        mock_bot.session.reset_mock()

        await dp.feed_update(
            mock_bot, Update(update_id=2, chat_member=make_event(user1, True, invite_link=link))
        )
        await drain()
        assert len(sent_messages(mock_bot)) == 1
        rows = read_csv(tmp_path / "log.csv")
        assert rows[1][5:7] == ["Акция", "https://t.me/+del"]
        mock_bot.session.reset_mock()

        await dp.feed_update(
            mock_bot,
            Update(update_id=3, message=make_message(OWNER_ID, "/deletelink Акция")),
        )
        mock_bot.revoke_chat_invite_link.assert_awaited_once_with(
            chat_id=CHANNEL_ID, invite_link="https://t.me/+del"
        )
        assert "удалена" in sent_messages(mock_bot)[0][1]
        assert bot_module.load_links(tmp_path / "log.csv")[0]["deleted"] is True
        mock_bot.session.reset_mock()

        # Новая подписка по удалённой ссылке игнорируется
        await dp.feed_update(
            mock_bot, Update(update_id=4, chat_member=make_event(user2, True, invite_link=link))
        )
        await drain()
        assert sent_methods(mock_bot) == []
        assert len(read_csv(tmp_path / "log.csv")) == 2

        # Отписка ранее подписавшегося по этой ссылке тоже игнорируется
        await dp.feed_update(
            mock_bot, Update(update_id=5, chat_member=make_event(user1, False))
        )
        await drain()
        assert sent_methods(mock_bot) == []
        assert len(read_csv(tmp_path / "log.csv")) == 2

        # Другие ссылки продолжают работать
        await dp.feed_update(
            mock_bot, Update(update_id=6, chat_member=make_event(user3, True, invite_link=other))
        )
        await drain()
        assert len(sent_messages(mock_bot)) == 1
        assert len(read_csv(tmp_path / "log.csv")) == 3

    asyncio.run(scenario())


def test_deletelink_validation(mock_bot, dp, notifier):
    mock_bot.revoke_chat_invite_link = AsyncMock()

    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(999, "/deletelink Акция")}]
    )
    assert mock_bot.revoke_chat_invite_link.await_count == 0
    assert sent_methods(mock_bot) == []

    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/deletelink")}]
    )
    assert "Использование" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "/deletelink Нет такой")}],
    )
    assert "не найдена" in sent_messages(mock_bot)[0][1]
    assert mock_bot.revoke_chat_invite_link.await_count == 0


def test_deletelink_by_url_from_csv_history(mock_bot, dp, notifier, tmp_path):
    link = make_link("Legacy", "https://t.me/+legacy")
    user = make_user(uid=910, username="u910")
    run_flow(
        dp, mock_bot, notifier, [{"chat_member": make_event(user, True, invite_link=link)}]
    )
    mock_bot.revoke_chat_invite_link = AsyncMock(return_value=link)
    mock_bot.session.reset_mock()

    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "/deletelink https://t.me/+legacy")}],
    )
    mock_bot.revoke_chat_invite_link.assert_awaited_once_with(
        chat_id=CHANNEL_ID, invite_link="https://t.me/+legacy"
    )
    assert "удалена" in sent_messages(mock_bot)[0][1]
    assert bot_module.is_deleted_link(tmp_path / "log.csv", "https://t.me/+legacy")

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "/deletelink https://t.me/+legacy")}],
    )
    assert "уже удалена" in sent_messages(mock_bot)[0][1]
    assert mock_bot.revoke_chat_invite_link.await_count == 1


def test_deletelink_unknown_url_calls_revoke(mock_bot, dp, notifier, tmp_path):
    link = make_link("x", "https://t.me/+unknown")
    mock_bot.revoke_chat_invite_link = AsyncMock(return_value=link)
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "/deletelink https://t.me/+unknown")}],
    )
    mock_bot.revoke_chat_invite_link.assert_awaited_once_with(
        chat_id=CHANNEL_ID, invite_link="https://t.me/+unknown"
    )
    assert "удалена" in sent_messages(mock_bot)[0][1]
    assert bot_module.is_deleted_link(tmp_path / "log.csv", "https://t.me/+unknown")


def test_deletelink_revoke_error_keeps_link_active(mock_bot, dp, notifier, tmp_path):
    link = make_link("Акция", "https://t.me/+err")
    mock_bot.create_chat_invite_link = AsyncMock(return_value=link)
    mock_bot.revoke_chat_invite_link = AsyncMock(side_effect=RuntimeError("нет прав"))
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/newlink Акция")}])
    mock_bot.session.reset_mock()

    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/deletelink Акция")}]
    )
    assert "Не удалось удалить ссылку" in sent_messages(mock_bot)[0][1]
    assert bot_module.load_links(tmp_path / "log.csv")[0]["deleted"] is False


def test_newlink_validation_and_access(mock_bot, dp, notifier):
    mock_bot.create_chat_invite_link = AsyncMock()

    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "/newlink Акция")}])
    assert mock_bot.create_chat_invite_link.await_count == 0
    assert sent_methods(mock_bot) == []

    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/newlink")}])
    assert "Использование" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    long_name = "а" * 33
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, f"/newlink {long_name}")}],
    )
    assert "32" in sent_messages(mock_bot)[0][1]
    assert mock_bot.create_chat_invite_link.await_count == 0


def test_migrates_old_csv_with_backup(mock_bot, dp, notifier, tmp_path):
    csv_path = tmp_path / "log.csv"
    old_header = ["datetime", "status", "user_id", "full_name", "username"]
    old_rows = [
        old_header,
        ["15.12.2026 10:00:00", "подписался", "555", "Иван Петров", "'@ivan"],
        ["15.12.2026 10:05:00", "отписался", "555", "Иван Петров", "'@ivan"],
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f, delimiter=";").writerows(old_rows)
    old_bytes = csv_path.read_bytes()

    event = make_event(make_user(uid=777, username="new"), joined=True, invite_link=make_link())
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    backups = list(tmp_path.glob("log_backup_*.csv"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes

    rows = read_csv(csv_path)
    assert rows[0] == bot_module.CSV_HEADER
    assert rows[1] == old_rows[1] + ["не определена", "не определена", "", str(CHANNEL_ID)]
    assert rows[2] == old_rows[2] + [
        "не определена",
        "не определена",
        "нет данных",
        str(CHANNEL_ID),
    ]
    assert rows[3][2] == "777" and rows[3][5] == "Акция"
    assert rows[3][7] == ""
    assert rows[3][8] == str(CHANNEL_ID)

    bot_module.migrate_csv(csv_path)
    assert len(list(tmp_path.glob("log_backup_*.csv"))) == 1


def test_migrates_7col_csv_with_backup(mock_bot, dp, notifier, tmp_path):
    csv_path = tmp_path / "log.csv"
    old_header = bot_module.CSV_HEADER_7
    old_rows = [
        old_header,
        [
            "15.12.2026 10:00:00",
            "подписался",
            "555",
            "Иван Петров",
            "'@ivan",
            "Акция",
            "https://t.me/+a",
        ],
        [
            "15.12.2026 10:05:00",
            "отписался",
            "555",
            "Иван Петров",
            "'@ivan",
            "Акция",
            "https://t.me/+a",
        ],
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f, delimiter=";").writerows(old_rows)
    old_bytes = csv_path.read_bytes()

    event = make_event(make_user(uid=778, username="new2"), joined=True)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    backups = list(tmp_path.glob("log_backup_*.csv"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes

    rows = read_csv(csv_path)
    assert rows[0] == bot_module.CSV_HEADER
    assert rows[1] == old_rows[1] + ["", str(CHANNEL_ID)]
    assert rows[2] == old_rows[2] + ["нет данных", str(CHANNEL_ID)]
    assert rows[3][2] == "778" and rows[3][7] == ""
    assert rows[3][8] == str(CHANNEL_ID)


def test_migrates_8col_csv_with_backup(mock_bot, dp, notifier, tmp_path):
    csv_path = tmp_path / "log.csv"
    old_header = bot_module.CSV_HEADER_8
    old_rows = [
        old_header,
        [
            "15.12.2026 10:00:00",
            "подписался",
            "555",
            "Иван Петров",
            "'@ivan",
            "Акция",
            "https://t.me/+a",
            "",
        ],
        [
            "15.12.2026 10:05:00",
            "отписался",
            "555",
            "Иван Петров",
            "'@ivan",
            "Акция",
            "https://t.me/+a",
            "0 дней 0 часов 5 минут",
        ],
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f, delimiter=";").writerows(old_rows)
    old_bytes = csv_path.read_bytes()

    event = make_event(make_user(uid=779, username="new3"), joined=True)
    run_flow(dp, mock_bot, notifier, [{"chat_member": event}])

    backups = list(tmp_path.glob("log_backup_*.csv"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes

    rows = read_csv(csv_path)
    assert rows[0] == bot_module.CSV_HEADER
    assert rows[1] == old_rows[1] + [str(CHANNEL_ID)]
    assert rows[2] == old_rows[2] + [str(CHANNEL_ID)]
    assert rows[3][2] == "779" and rows[3][7] == ""
    assert rows[3][8] == str(CHANNEL_ID)


def test_addchannel_and_channels_list(mock_bot, dp, notifier, tmp_path):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.get_chat.assert_awaited_once_with(second_id)
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert "Второй канал" in messages[0][1] and "добавлен" in messages[0][1]
    assert bot_module.load_channels(tmp_path / "log.csv") == [
        {"id": CHANNEL_ID, "title": ""},
        {"id": second_id, "title": "Второй канал"},
    ]

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/channels")}])
    text = sent_messages(mock_bot)[0][1]
    assert str(CHANNEL_ID) in text
    assert str(second_id) in text and "Второй канал" in text


def test_addchannel_validation(mock_bot, dp, notifier, tmp_path):
    mock_bot.get_chat = AsyncMock()

    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(999, "/addchannel -1002222222222")}],
    )
    assert mock_bot.get_chat.await_count == 0
    assert sent_methods(mock_bot) == []

    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/addchannel")}])
    assert "Использование" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/addchannel abc")}]
    )
    assert "целое число" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/addchannel 12345")}]
    )
    assert "-100" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, f"/addchannel {CHANNEL_ID}")}],
    )
    assert "уже добавлен" in sent_messages(mock_bot)[0][1]

    mock_bot.session.reset_mock()
    mock_bot.get_chat = AsyncMock(side_effect=RuntimeError("chat not found"))
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "/addchannel -1003333333333")}],
    )
    assert "Не удалось добавить канал" in sent_messages(mock_bot)[0][1]
    assert [c["id"] for c in bot_module.load_channels(tmp_path / "log.csv")] == [CHANNEL_ID]


def test_multi_channel_events_and_stats(mock_bot, dp, notifier, tmp_path):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.session.reset_mock()

    user1 = make_user(uid=811, username="u811")
    user2 = make_user(uid=812, username="u812")
    link_a = make_link("Акция", "https://t.me/+a")
    link_b = make_link("Розыгрыш", "https://t.me/+b")
    events = [
        make_event(user1, True, chat_id=CHANNEL_ID, invite_link=link_a),
        make_event(user2, True, chat_id=second_id, invite_link=link_b),
        make_event(user1, False, chat_id=CHANNEL_ID, date=EVENT_DATE + timedelta(hours=2)),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    texts = [text for _, text in sent_messages(mock_bot)]
    assert len(texts) == 3
    assert "Ссылка: Акция" in texts[2]
    assert "В канале: 0 дней 2 часа 0 минут" in texts[2]
    assert "Всего отписок: 1" in texts[2]

    rows = read_csv(tmp_path / "log.csv")
    assert [r[8] for r in rows[1:]] == [str(CHANNEL_ID), str(second_id), str(CHANNEL_ID)]

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/stats")}])
    text = sent_messages(mock_bot)[0][1]
    assert text == (
        "Статистика по каналам:\n"
        f"{CHANNEL_ID}:\n"
        "  Акция (https://t.me/+a): подписалось 1, отписалось 1, осталось 0\n"
        "  Отписок всего: 1\n"
        f"{second_id} (Второй канал):\n"
        "  Розыгрыш (https://t.me/+b): подписалось 1, отписалось 0, осталось 1\n"
        "  Отписок всего: 0"
    )

    mock_bot.session.reset_mock()
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/stats {second_id}")}]
    )
    text = sent_messages(mock_bot)[0][1]
    assert text == (
        "Статистика по каналам:\n"
        f"{second_id} (Второй канал):\n"
        "  Розыгрыш (https://t.me/+b): подписалось 1, отписалось 0, осталось 1\n"
        "  Отписок всего: 0"
    )


def test_leave_uses_join_from_same_channel(mock_bot, dp, notifier):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.session.reset_mock()

    user = make_user(uid=820, username="u820")
    link_a = make_link("Первый", "https://t.me/+first")
    link_b = make_link("Второй", "https://t.me/+second")
    events = [
        make_event(user, True, chat_id=CHANNEL_ID, invite_link=link_a),
        make_event(
            user,
            True,
            chat_id=second_id,
            invite_link=link_b,
            date=EVENT_DATE + timedelta(hours=1),
        ),
        make_event(
            user,
            False,
            chat_id=CHANNEL_ID,
            date=EVENT_DATE + timedelta(hours=3),
        ),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])

    texts = [text for _, text in sent_messages(mock_bot)]
    assert len(texts) == 3
    assert "Ссылка: Первый" in texts[2]
    assert "В канале: 0 дней 3 часа 0 минут" in texts[2]


def test_newlink_and_deletelink_for_second_channel(mock_bot, dp, notifier, tmp_path):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.session.reset_mock()

    link = make_link("Промо", "https://t.me/+promo")
    mock_bot.create_chat_invite_link = AsyncMock(return_value=link)
    mock_bot.revoke_chat_invite_link = AsyncMock(return_value=link)
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, f"/newlink {second_id} Промо")}],
    )
    mock_bot.create_chat_invite_link.assert_awaited_once_with(chat_id=second_id, name="Промо")
    assert "в канале " + str(second_id) in sent_messages(mock_bot)[0][1]
    assert bot_module.load_links(tmp_path / "log.csv")[0]["channel_id"] == second_id

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, f"/deletelink {second_id} Промо")}],
    )
    mock_bot.revoke_chat_invite_link.assert_awaited_once_with(
        chat_id=second_id, invite_link="https://t.me/+promo"
    )
    assert "удалена" in sent_messages(mock_bot)[0][1]


def test_deletelink_duplicate_name_requires_channel(mock_bot, dp, notifier, tmp_path):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.session.reset_mock()

    primary_link = make_link("Промо", "https://t.me/+promo1")
    second_link = make_link("Промо", "https://t.me/+promo2")
    mock_bot.create_chat_invite_link = AsyncMock(side_effect=[primary_link, second_link])
    mock_bot.revoke_chat_invite_link = AsyncMock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [
            {"message": make_message(OWNER_ID, "/newlink Промо")},
            {"message": make_message(OWNER_ID, f"/newlink {second_id} Промо")},
        ],
    )
    mock_bot.session.reset_mock()
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/deletelink Промо")}]
    )
    assert "Найдено несколько ссылок" in sent_messages(mock_bot)[0][1]
    assert mock_bot.revoke_chat_invite_link.await_count == 0

    mock_bot.session.reset_mock()
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, f"/deletelink {second_id} Промо")}],
    )
    mock_bot.revoke_chat_invite_link.assert_awaited_once_with(
        chat_id=second_id, invite_link="https://t.me/+promo2"
    )


def test_user_lookup_by_username_and_id(mock_bot, dp, notifier):
    second_id = -1002222222222
    mock_bot.get_chat = AsyncMock(
        return_value=Chat(id=second_id, type="channel", title="Второй канал")
    )
    run_flow(
        dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, f"/addchannel {second_id}")}]
    )
    mock_bot.session.reset_mock()

    user = make_user(uid=950, username="LookupUser")
    link_a = make_link("Акция", "https://t.me/+a")
    link_b = make_link("Промо", "https://t.me/+b")
    events = [
        make_event(user, True, chat_id=CHANNEL_ID, invite_link=link_a),
        make_event(
            user,
            True,
            chat_id=second_id,
            invite_link=link_b,
            date=EVENT_DATE + timedelta(hours=1),
        ),
        make_event(
            user,
            False,
            chat_id=CHANNEL_ID,
            date=EVENT_DATE + timedelta(hours=2),
        ),
    ]
    run_flow(dp, mock_bot, notifier, [{"chat_member": e} for e in events])
    mock_bot.session.reset_mock()

    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "@lookupuser")}])
    expected = (
        "Пользователь: Иван Петров, @LookupUser, ID 950.\n"
        "События:\n"
        f"- 16.12.2026 15:00:00 — подписался, канал {CHANNEL_ID}, ссылка: Акция\n"
        f"- 16.12.2026 16:00:00 — подписался, канал {second_id} (Второй канал), ссылка: Промо\n"
        f"- 16.12.2026 17:00:00 — отписался, канал {CHANNEL_ID}, ссылка: Акция, "
        "в канале: 0 дней 2 часа 0 минут"
    )
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert messages[0][1] == expected

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "LOOKUPUSER")}])
    assert sent_messages(mock_bot)[0][1] == expected

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "950")}])
    assert sent_messages(mock_bot)[0][1] == expected

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "@nobodyhere")}])
    assert "не найдено" in sent_messages(mock_bot)[0][1]


def test_user_lookup_access_and_filters(mock_bot, dp, notifier):
    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "@ivan")}])
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "привет")}])
    run_flow(
        dp,
        mock_bot,
        notifier,
        [{"message": make_message(OWNER_ID, "@ivan", chat_type="channel")}],
    )
    assert sent_methods(mock_bot) == []


def test_start_only_for_owner(mock_bot, dp, notifier):
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/start")}])
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert "работает" in messages[0][1]
    for command in ("/help", "/channels", "/addchannel", "/stats", "/newlink", "/deletelink", "/export"):
        assert command in messages[0][1]

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "/start")}])
    assert sent_methods(mock_bot) == []

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(OWNER_ID, "/help")}])
    messages = sent_messages(mock_bot)
    assert len(messages) == 1
    assert "/newlink" in messages[0][1] and "/export" in messages[0][1]

    mock_bot.session.reset_mock()
    run_flow(dp, mock_bot, notifier, [{"message": make_message(999, "/help")}])
    assert sent_methods(mock_bot) == []


def test_count_status_reads_log_and_pending(tmp_path):
    csv_path = tmp_path / "log.csv"
    bot_module.write_rows(
        csv_path,
        [
            [
                "16.12.2026 15:00:00",
                "подписался",
                "1",
                "А",
                "@a",
                "Акция",
                "https://t.me/+a",
                "",
            ],
            [
                "16.12.2026 15:01:00",
                "отписался",
                "1",
                "А",
                "'@a",
                "Акция",
                "https://t.me/+a",
                "0 дней 0 часов 1 минута",
            ],
        ],
    )
    bot_module.write_rows(
        bot_module.pending_path(csv_path),
        [
            [
                "16.12.2026 15:02:00",
                "отписался",
                "2",
                "Б",
                "@b",
                "не определена",
                "не определена",
                "нет данных",
            ]
        ],
    )

    assert bot_module.count_status(csv_path, bot_module.LEFT) == 2
    assert bot_module.count_status(csv_path, bot_module.JOINED) == 1


def test_csv_path_uses_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert bot_module.get_csv_path() == tmp_path / "log.csv"

    monkeypatch.delenv("DATA_DIR")
    assert bot_module.get_csv_path() == Path(bot_module.__file__).resolve().with_name("log.csv")


@pytest.mark.parametrize("value", ["=1+1", "+7", "-5", "@name"])
def test_csv_safe_escapes_formula_prefixes(value):
    assert bot_module.csv_safe(value) == "'" + value


def test_csv_safe_keeps_plain_values():
    assert bot_module.csv_safe("Иван") == "Иван"
    assert bot_module.csv_safe("") == ""

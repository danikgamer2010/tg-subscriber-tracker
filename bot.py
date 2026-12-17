"""Телеграм-бот: отслеживает подписки и отписки в канале."""

import asyncio
import csv
import json
import logging
import os
import shutil
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import (
    JOIN_TRANSITION,
    LEAVE_TRANSITION,
    Command,
    CommandStart,
    ChatMemberUpdatedFilter,
)
from aiogram.types import ChatMemberUpdated, FSInputFile, Message
from dotenv import load_dotenv

MSK = ZoneInfo("Europe/Moscow")
CSV_HEADER = [
    "datetime",
    "status",
    "user_id",
    "full_name",
    "username",
    "link_name",
    "link_url",
    "duration",
]
CSV_HEADER_7 = CSV_HEADER[:7]
OLD_CSV_HEADER = CSV_HEADER[:5]
JOINED = "подписался"
LEFT = "отписался"
NO_LINK = "не определена"
UNNAMED_LINK = "без названия"
NO_DURATION = "нет данных"


def load_config() -> tuple[str, int, int, str | None]:
    """Читает настройки из .env. При ошибке печатает понятное сообщение и завершает работу."""
    load_dotenv()
    errors: list[str] = []

    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        errors.append("BOT_TOKEN не заполнен")

    def read_int(raw: str, name: str) -> int | None:
        try:
            return int(raw)
        except ValueError:
            errors.append(f"{name} не заполнен или не является целым числом")
            return None

    owner_id = read_int(os.getenv("OWNER_ID", "").strip(), "OWNER_ID")
    channel_id = read_int(os.getenv("CHANNEL_ID", "").strip(), "CHANNEL_ID")
    if owner_id is not None and owner_id <= 0:
        errors.append("OWNER_ID должен быть положительным числом")
    if channel_id is not None and not str(channel_id).startswith("-100"):
        errors.append("CHANNEL_ID должен начинаться с -100")

    if errors:
        print("Ошибка настроек в .env:\n - " + "\n - ".join(errors))
        raise SystemExit(1)

    proxy = os.getenv("PROXY_URL", "").strip() or None
    return token, owner_id, channel_id, proxy


def get_csv_path() -> Path:
    """log.csv рядом с bot.py, либо в DATA_DIR (на хостинге — постоянный диск)."""
    base = os.getenv("DATA_DIR", "").strip()
    return (Path(base) if base else Path(__file__).resolve().parent) / "log.csv"


def format_time(dt: datetime) -> str:
    return dt.astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S")


def plural(number: int, one: str, few: str, many: str) -> str:
    if number % 10 == 1 and number % 100 != 11:
        return one
    if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        return few
    return many


def format_duration(seconds: int) -> str:
    minutes = max(0, seconds) // 60
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    return (
        f"{days} {plural(days, 'день', 'дня', 'дней')} "
        f"{hours} {plural(hours, 'час', 'часа', 'часов')} "
        f"{mins} {plural(mins, 'минута', 'минуты', 'минут')}"
    )


def csv_safe(value: str) -> str:
    # Excel воспринимает такие значения как формулы
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def migrate_csv(path: Path) -> None:
    """Старый CSV без новых колонок: делает резервную копию и дополняет строки."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f, delimiter=";")
        header = next(reader, None)
        if header == CSV_HEADER:
            return
        rows = list(reader)
    if header not in (CSV_HEADER_7, OLD_CSV_HEADER):
        logging.warning("Неизвестный формат CSV в %s, оставляю без изменений", path.name)
        return
    backup = path.with_name(f"{path.stem}_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(CSV_HEADER)
        for row in rows:
            if header == OLD_CSV_HEADER:
                row = row[:5] + [NO_LINK, NO_LINK]
            status = row[1] if len(row) > 1 else ""
            duration = NO_DURATION if status == LEFT else ""
            writer.writerow((row[:7] + [duration])[: len(CSV_HEADER)])
    os.replace(tmp, path)
    logging.info("CSV %s перенесён в новый формат, резервная копия: %s", path.name, backup.name)


def read_data_rows(path: Path) -> list[list[str]]:
    """Строки данных без заголовка; старый формат переносится автоматически."""
    migrate_csv(path)
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f, delimiter=";"))
    return rows[1:]


def all_data_rows(path: Path) -> list[list[str]]:
    """Строки из log.csv, затем из pending.csv (отложенные события новее)."""
    result: list[list[str]] = []
    for file in (path, pending_path(path)):
        try:
            result.extend(read_data_rows(file))
        except OSError as e:
            logging.warning("Не удалось прочитать %s: %s", file.name, e)
    return result


def write_rows(path: Path, rows: list[list[str]]) -> None:
    migrate_csv(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists() or path.stat().st_size == 0
    # BOM только в начале файла, иначе он попадёт перед каждой дописанной строкой
    encoding = "utf-8-sig" if new_file else "utf-8"
    with path.open("a", newline="", encoding=encoding) as f:
        writer = csv.writer(f, delimiter=";")
        if new_file:
            writer.writerow(CSV_HEADER)
        writer.writerows(rows)


def pending_path(path: Path) -> Path:
    return path.with_name("pending.csv")


def flush_pending(path: Path) -> None:
    """Переносит отложенные события из pending.csv в log.csv."""
    pending = pending_path(path)
    if not pending.exists():
        return
    rows = read_data_rows(pending)
    if rows:
        write_rows(path, rows)
    pending.unlink()


def save_row(path: Path, row: list[str]) -> bool:
    """True — строка записана в log.csv, False — отложена в pending.csv."""
    try:
        flush_pending(path)
        write_rows(path, [row])
        return True
    except OSError as e:
        logging.warning("log.csv недоступен (%s), сохраняю событие в pending.csv", e)
        write_rows(pending_path(path), [row])
        return False


def count_status(path: Path, status: str) -> int:
    """Считает строки со статусом в log.csv и pending.csv."""
    return sum(1 for row in all_data_rows(path) if len(row) > 1 and row[1] == status)


def find_last_join_row(path: Path, user_id: int) -> list[str] | None:
    """Последняя запись о подписке пользователя."""
    uid = str(user_id)
    for row in reversed(all_data_rows(path)):
        if len(row) > 2 and row[1] == JOINED and row[2] == uid:
            return row
    return None


def link_from_row(row: list[str] | None) -> tuple[str, str]:
    if row is None:
        return NO_LINK, NO_LINK
    link_name = row[5] if len(row) > 5 and row[5] else NO_LINK
    link_url = row[6] if len(row) > 6 and row[6] else NO_LINK
    return link_name, link_url


def format_time_in_channel(join_row: list[str] | None, leave_dt: datetime) -> str:
    """Сколько времени пользователь пробыл в канале: дни, часы, минуты."""
    if join_row is None:
        return "нет данных"
    try:
        joined_at = datetime.strptime(join_row[0], "%d.%m.%Y %H:%M:%S").replace(tzinfo=MSK)
    except (ValueError, IndexError):
        return "нет данных"
    seconds = int((leave_dt.astimezone(MSK) - joined_at).total_seconds())
    return format_duration(seconds)


def join_link(event: ChatMemberUpdated) -> tuple[str, str]:
    link = event.invite_link
    if link is None:
        return NO_LINK, NO_LINK
    return link.name or UNNAMED_LINK, link.invite_link or NO_LINK


def links_path(csv_path: Path) -> Path:
    return csv_path.with_name("links.json")


def load_links(csv_path: Path) -> list[dict]:
    path = links_path(csv_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logging.warning("Не удалось прочитать %s", path.name)
        return []
    if not isinstance(data, list):
        return []
    links: list[dict] = []
    for item in data:
        if isinstance(item, dict) and item.get("url"):
            links.append(
                {
                    "name": str(item.get("name") or UNNAMED_LINK),
                    "url": str(item["url"]),
                    "deleted": bool(item.get("deleted", False)),
                }
            )
    return links


def save_links(csv_path: Path, links: list[dict]) -> None:
    path = links_path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(links, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def register_link(csv_path: Path, name: str, url: str) -> None:
    links = load_links(csv_path)
    links.append({"name": name, "url": url, "deleted": False})
    save_links(csv_path, links)


def find_link(csv_path: Path, query: str) -> dict | None:
    # Сначала реестр ссылок, затем история из CSV (для ссылок, созданных до /newlink)
    for item in reversed(load_links(csv_path)):
        if item["url"] == query or item["name"] == query:
            return item
    history: list[tuple[str, str]] = []
    for row in all_data_rows(csv_path):
        if len(row) > 6 and row[6] and row[6] != NO_LINK:
            pair = (row[5] if len(row) > 5 and row[5] else UNNAMED_LINK, row[6])
            if pair not in history:
                history.append(pair)
    for name, url in reversed(history):
        if url == query or name == query:
            return {"name": name, "url": url, "deleted": False}
    if query.startswith(("https://t.me/", "http://t.me/", "https://telegram.me/")):
        # Ссылка создана до появления реестра и ещё не попадала в CSV
        return {"name": query, "url": query, "deleted": False}
    return None


def mark_link_deleted(csv_path: Path, name: str, url: str) -> None:
    links = load_links(csv_path)
    for item in links:
        if item["url"] == url:
            item["deleted"] = True
            break
    else:
        links.append({"name": name, "url": url, "deleted": True})
    save_links(csv_path, links)


def is_deleted_link(csv_path: Path, link_url: str) -> bool:
    if not link_url or link_url == NO_LINK:
        return False
    return any(item["deleted"] and item["url"] == link_url for item in load_links(csv_path))


def build_row(
    event: ChatMemberUpdated,
    status: str,
    link_name: str,
    link_url: str,
    duration: str,
) -> list[str]:
    # Данные о человеке берём из new_chat_member: from_user может быть администратором
    user = event.new_chat_member.user
    row = [
        format_time(event.date),
        status,
        str(user.id),
        user.full_name,
        f"@{user.username}" if user.username else "нет",
        link_name,
        link_url,
        duration,
    ]
    return [csv_safe(value) for value in row]


def build_notification(
    event: ChatMemberUpdated, status: str, link_name: str, link_url: str
) -> str:
    user = event.new_chat_member.user
    username = f"@{user.username}" if user.username else "нет"
    return (
        f"Событие в канале: {status}\n"
        f"Имя: {user.full_name}\n"
        f"Username: {username}\n"
        f"ID: {user.id}\n"
        f"Время (МСК): {format_time(event.date)}\n"
        f"Ссылка: {link_name}\n"
        f"URL ссылки: {link_url}"
    )


def build_stats(path: Path) -> str:
    groups: dict[tuple[str, str], dict] = {}
    all_left: set[str] = set()
    for row in all_data_rows(path):
        if len(row) < 3 or row[1] not in (JOINED, LEFT):
            continue
        uid = row[2]
        link_name = row[5] if len(row) > 5 and row[5] else NO_LINK
        link_url = row[6] if len(row) > 6 and row[6] else NO_LINK
        group = groups.setdefault(
            (link_name, link_url), {"joined": set(), "left": set(), "last": {}}
        )
        if row[1] == JOINED:
            group["joined"].add(uid)
        else:
            group["left"].add(uid)
            all_left.add(uid)
        group["last"][uid] = row[1]

    if not groups:
        return "Данных пока нет."

    lines = ["Статистика по ссылкам:"]
    for (link_name, link_url), group in groups.items():
        label = link_name
        if link_url != NO_LINK and link_url != link_name:
            label = f"{link_name} ({link_url})"
        remained = sum(1 for status in group["last"].values() if status == JOINED)
        lines.append(
            f"{label}: подписалось {len(group['joined'])}, "
            f"отписалось {len(group['left'])}, осталось {remained}"
        )
    lines.append(f"Отписок всего: {len(all_left)}")
    return "\n".join(lines)


class NotificationQueue:
    """Очередь уведомлений; неотправленные хранятся в outbox.jsonl и переживают перезапуск."""

    def __init__(self, path: Path):
        self.path = path
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.pending: list[dict] = []

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for item in self.pending:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)

    def load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    item = {
                        "id": str(data["id"]),
                        "chat_id": int(data["chat_id"]),
                        "text": str(data["text"]),
                    }
                except (ValueError, KeyError, TypeError):
                    logging.warning("Пропущена повреждённая строка в %s", self.path.name)
                    continue
                self.pending.append(item)
                self.queue.put_nowait(item)

    def put(self, chat_id: int, text: str) -> None:
        item = {"id": uuid4().hex, "chat_id": chat_id, "text": text}
        self.pending.append(item)
        try:
            self._flush()
        except OSError:
            self.pending.remove(item)
            raise
        self.queue.put_nowait(item)

    async def worker(self, bot: Bot) -> None:
        while True:
            item = await self.queue.get()
            try:
                sent = False
                while not sent:
                    try:
                        await bot.send_message(item["chat_id"], item["text"])
                        sent = True
                    except TelegramRetryAfter as e:
                        logging.warning(
                            "Telegram просит подождать %s с, повторяю отправку", e.retry_after
                        )
                        await asyncio.sleep(e.retry_after)
                    except Exception as e:
                        # сообщение остаётся в outbox.jsonl до следующего запуска
                        logging.error("Не удалось отправить уведомление: %s", e)
                        break
                if sent:
                    self.pending = [p for p in self.pending if p["id"] != item["id"]]
                    try:
                        self._flush()
                    except OSError as e:
                        logging.error("Не удалось обновить %s: %s", self.path.name, e)
            finally:
                self.queue.task_done()


async def process_member_event(
    event: ChatMemberUpdated,
    status: str,
    owner_id: int,
    csv_path: Path,
    notifier: NotificationQueue,
) -> None:
    if status == JOINED:
        join_row = None
        link_name, link_url = join_link(event)
        duration = ""
    else:
        join_row = find_last_join_row(csv_path, event.new_chat_member.user.id)
        link_name, link_url = link_from_row(join_row)
        duration = format_time_in_channel(join_row, event.date)

    # По удалённой ссылке события больше не фиксируем
    if is_deleted_link(csv_path, link_url):
        return

    # Сначала CSV, потом уведомление
    csv_error = False
    try:
        save_row(csv_path, build_row(event, status, link_name, link_url, duration))
    except OSError as e:
        csv_error = True
        logging.error("Не удалось сохранить событие в CSV: %s", e)

    text = build_notification(event, status, link_name, link_url)
    if status == LEFT:
        text += f"\nВ канале: {duration}"
    if csv_error:
        text += "\n\nВнимание: не удалось записать событие в CSV."
    elif status == LEFT:
        text += f"\nВсего отписок: {count_status(csv_path, LEFT)}"
    try:
        notifier.put(owner_id, text)
    except Exception as e:
        logging.error("Не удалось поставить уведомление в очередь: %s", e)


HELP_TEXT = (
    "Команды:\n"
    "/start - проверка бота\n"
    "/help - список команд\n"
    "/stats - статистика по ссылкам\n"
    "/newlink <название> - создать пригласительную ссылку (до 32 символов)\n"
    "/deletelink <название или URL> - удалить пригласительную ссылку\n"
    "/export - прислать log.csv"
)


def create_dispatcher(
    owner_id: int, channel_id: int, csv_path: Path, notifier: NotificationQueue
) -> Dispatcher:
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def on_start(message: Message) -> None:
        if message.from_user and message.from_user.id == owner_id:
            await message.answer("Бот работает и следит за каналом.\n\n" + HELP_TEXT)

    @dp.message(Command("help"))
    async def on_help(message: Message) -> None:
        if message.from_user and message.from_user.id == owner_id:
            await message.answer(HELP_TEXT)

    @dp.message(Command("stats"))
    async def on_stats(message: Message) -> None:
        if message.from_user and message.from_user.id == owner_id:
            await message.answer(build_stats(csv_path))

    @dp.message(Command("export"))
    async def on_export(message: Message) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        try:
            flush_pending(csv_path)
        except OSError as e:
            logging.warning("Не удалось перенести pending.csv перед экспортом: %s", e)
        if not csv_path.exists() or csv_path.stat().st_size == 0:
            await message.answer("Данных пока нет.")
            return
        await message.answer_document(
            FSInputFile(csv_path, filename="log.csv"), caption="Экспорт log.csv"
        )

    @dp.message(Command("newlink"))
    async def on_newlink(message: Message, bot: Bot) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        name = parts[1].strip() if len(parts) > 1 else ""
        if not name:
            await message.answer("Использование: /newlink <название>")
            return
        if len(name) > 32:
            await message.answer("Название ссылки не должно быть длиннее 32 символов.")
            return
        try:
            link = await bot.create_chat_invite_link(chat_id=channel_id, name=name)
        except Exception as e:
            logging.error("Не удалось создать пригласительную ссылку: %s", e)
            await message.answer(f"Не удалось создать ссылку: {e}")
            return
        try:
            register_link(csv_path, name, link.invite_link)
        except OSError as e:
            logging.error("Не удалось сохранить ссылку в links.json: %s", e)
        await message.answer(f'Ссылка "{name}" создана: {link.invite_link}')

    @dp.message(Command("deletelink"))
    async def on_deletelink(message: Message, bot: Bot) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if not query:
            await message.answer("Использование: /deletelink <название или URL>")
            return
        entry = find_link(csv_path, query)
        if entry is None:
            await message.answer("Ссылка не найдена.")
            return
        if entry["deleted"]:
            await message.answer(f'Ссылка "{entry["name"]}" уже удалена.')
            return
        try:
            await bot.revoke_chat_invite_link(chat_id=channel_id, invite_link=entry["url"])
        except Exception as e:
            logging.error("Не удалось удалить пригласительную ссылку: %s", e)
            await message.answer(f"Не удалось удалить ссылку: {e}")
            return
        try:
            mark_link_deleted(csv_path, entry["name"], entry["url"])
        except OSError as e:
            logging.error("Не удалось сохранить links.json: %s", e)
            await message.answer("Ссылка отозвана в Telegram, но отметка об удалении не сохранилась.")
            return
        await message.answer(
            f'Ссылка "{entry["name"]}" удалена, подписки и отписки по ней больше не фиксируются.'
        )

    @dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION), F.chat.id == channel_id)
    async def on_join(event: ChatMemberUpdated) -> None:
        await process_member_event(event, JOINED, owner_id, csv_path, notifier)

    @dp.chat_member(ChatMemberUpdatedFilter(LEAVE_TRANSITION), F.chat.id == channel_id)
    async def on_leave(event: ChatMemberUpdated) -> None:
        await process_member_event(event, LEFT, owner_id, csv_path, notifier)

    return dp


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token, owner_id, channel_id, proxy = load_config()
    csv_path = get_csv_path()
    try:
        migrate_csv(csv_path)
        flush_pending(csv_path)
    except OSError as e:
        logging.warning("Не удалось подготовить CSV: %s", e)

    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(token=token, session=session)
    notifier = NotificationQueue(csv_path.with_name("outbox.jsonl"))
    try:
        notifier.load()
    except OSError as e:
        logging.warning("Не удалось прочитать очередь уведомлений: %s", e)
    worker = asyncio.create_task(notifier.worker(bot))
    dp = create_dispatcher(owner_id, channel_id, csv_path, notifier)
    logging.info("Бот запущен, канал %s, владелец %s", channel_id, owner_id)
    try:
        # chat_member приходит только если явно запрошен в allowed_updates
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

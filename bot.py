"""Телеграм-бот: отслеживает подписки и отписки в канале."""

import asyncio
import csv
import json
import logging
import os
import re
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
    "channel_id",
]
CSV_HEADER_8 = CSV_HEADER[:8]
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


def channels_path(csv_path: Path) -> Path:
    return csv_path.with_name("channels.json")


def load_channels(csv_path: Path) -> list[dict]:
    path = channels_path(csv_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logging.warning("Не удалось прочитать %s", path.name)
        return []
    if not isinstance(data, list):
        return []
    channels: list[dict] = []
    for item in data:
        raw_id = item.get("id") if isinstance(item, dict) else item
        try:
            channel_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if channel_id in {ch["id"] for ch in channels}:
            continue
        title = str(item.get("title") or "") if isinstance(item, dict) else ""
        channels.append({"id": channel_id, "title": title})
    return channels


def save_channels(csv_path: Path, channels: list[dict]) -> None:
    path = channels_path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(channels, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def ensure_channel(csv_path: Path, channel_id: int, title: str = "") -> None:
    channels = load_channels(csv_path)
    for item in channels:
        if item["id"] == channel_id:
            if title and not item["title"]:
                item["title"] = title
                save_channels(csv_path, channels)
            return
    channels.append({"id": channel_id, "title": title})
    save_channels(csv_path, channels)


def primary_channel_id(csv_path: Path) -> int | None:
    channels = load_channels(csv_path)
    return channels[0]["id"] if channels else None


def tracked_channel_ids(csv_path: Path) -> set[int]:
    return {item["id"] for item in load_channels(csv_path)}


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
    if header not in (CSV_HEADER_8, CSV_HEADER_7, OLD_CSV_HEADER):
        logging.warning("Неизвестный формат CSV в %s, оставляю без изменений", path.name)
        return
    default_channel = primary_channel_id(path)
    default_channel_str = str(default_channel) if default_channel is not None else ""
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
            if header in (OLD_CSV_HEADER, CSV_HEADER_7):
                row = (row[:7] + [NO_DURATION if status == LEFT else ""])[:8]
            else:
                row = row[:8]
            writer.writerow(row + [default_channel_str])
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


def count_status(path: Path, status: str, channel_id: int | None = None) -> int:
    """Считает строки со статусом в log.csv и pending.csv (можно по одному каналу)."""
    total = 0
    for row in all_data_rows(path):
        if len(row) > 1 and row[1] == status:
            if channel_id is not None and not (len(row) > 8 and row[8] == str(channel_id)):
                continue
            total += 1
    return total


def find_last_join_row(
    path: Path, user_id: int, channel_id: int | None = None
) -> list[str] | None:
    """Последняя запись о подписке пользователя (можно по одному каналу)."""
    uid = str(user_id)
    for row in reversed(all_data_rows(path)):
        if len(row) > 2 and row[1] == JOINED and row[2] == uid:
            if channel_id is not None and not (len(row) > 8 and row[8] == str(channel_id)):
                continue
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
    default_channel = primary_channel_id(csv_path) or 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logging.warning("Не удалось прочитать %s", path.name)
        return []
    if not isinstance(data, list):
        return []
    links: list[dict] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        try:
            channel_id = int(item.get("channel_id", default_channel))
        except (TypeError, ValueError):
            channel_id = default_channel
        links.append(
            {
                "name": str(item.get("name") or UNNAMED_LINK),
                "url": str(item["url"]),
                "channel_id": channel_id,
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


def register_link(csv_path: Path, name: str, url: str, channel_id: int) -> None:
    links = load_links(csv_path)
    links.append({"name": name, "url": url, "channel_id": channel_id, "deleted": False})
    save_links(csv_path, links)


def find_links(csv_path: Path, query: str, channel_id: int | None = None) -> list[dict]:
    """Подходящие ссылки из реестра и истории CSV (новые раньше)."""
    matches: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for item in reversed(load_links(csv_path)):
        if channel_id is not None and item["channel_id"] != channel_id:
            continue
        if item["url"] == query or item["name"] == query:
            key = (item["channel_id"], item["url"])
            if key not in seen:
                seen.add(key)
                matches.append(item)
    default_channel = primary_channel_id(csv_path) or 0
    for row in reversed(all_data_rows(csv_path)):
        if len(row) > 6 and row[6] and row[6] != NO_LINK:
            try:
                row_channel = int(row[8]) if len(row) > 8 and row[8] else default_channel
            except ValueError:
                row_channel = default_channel
            if channel_id is not None and row_channel != channel_id:
                continue
            name = row[5] if len(row) > 5 and row[5] else UNNAMED_LINK
            url = row[6]
            if url == query or name == query:
                key = (row_channel, url)
                if key not in seen:
                    seen.add(key)
                    matches.append(
                        {
                            "name": name,
                            "url": url,
                            "channel_id": row_channel,
                            "deleted": False,
                        }
                    )
    if not matches and query.startswith(
        ("https://t.me/", "http://t.me/", "https://telegram.me/")
    ):
        # Ссылка создана до появления реестра и ещё не попадала в CSV
        cid = channel_id if channel_id is not None else default_channel
        matches.append({"name": query, "url": query, "channel_id": cid, "deleted": False})
    return matches


def mark_link_deleted(csv_path: Path, entry: dict) -> None:
    links = load_links(csv_path)
    for item in links:
        if item["url"] == entry["url"] and item["channel_id"] == entry["channel_id"]:
            item["deleted"] = True
            break
    else:
        links.append(
            {
                "name": entry["name"],
                "url": entry["url"],
                "channel_id": entry["channel_id"],
                "deleted": True,
            }
        )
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
        str(event.chat.id),
    ]
    # channel_id не экранируем: это всегда отрицательное число, апостроф сломал бы сравнение
    return [csv_safe(value) for value in row[:-1]] + [row[-1]]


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


def build_stats(
    path: Path, channels: list[dict] | None = None, only_channel: int | None = None
) -> str:
    groups: dict[tuple[int, str, str], dict] = {}
    channel_left: dict[int, set[str]] = {}
    default_channel = primary_channel_id(path) or 0
    for row in all_data_rows(path):
        if len(row) < 3 or row[1] not in (JOINED, LEFT):
            continue
        try:
            cid = int(row[8]) if len(row) > 8 and row[8] else default_channel
        except ValueError:
            cid = default_channel
        if only_channel is not None and cid != only_channel:
            continue
        uid = row[2]
        link_name = row[5] if len(row) > 5 and row[5] else NO_LINK
        link_url = row[6] if len(row) > 6 and row[6] else NO_LINK
        group = groups.setdefault(
            (cid, link_name, link_url), {"joined": set(), "left": set(), "last": {}}
        )
        if row[1] == JOINED:
            group["joined"].add(uid)
        else:
            group["left"].add(uid)
            channel_left.setdefault(cid, set()).add(uid)
        group["last"][uid] = row[1]

    ordered: list[dict] = []
    for item in channels if channels is not None else load_channels(path):
        if only_channel is not None and item["id"] != only_channel:
            continue
        if item["id"] not in {c["id"] for c in ordered}:
            ordered.append(item)
    for cid in dict.fromkeys(key[0] for key in groups):
        if cid not in {c["id"] for c in ordered}:
            ordered.append({"id": cid, "title": ""})
    if only_channel is not None and only_channel not in {c["id"] for c in ordered}:
        ordered.append({"id": only_channel, "title": ""})

    if not ordered and not groups:
        return "Данных пока нет."

    lines = ["Статистика по каналам:"]
    for channel in ordered:
        cid = channel["id"]
        title = channel.get("title") or ""
        lines.append(f"{cid} ({title}):" if title else f"{cid}:")
        channel_groups = [(key, value) for key, value in groups.items() if key[0] == cid]
        if not channel_groups:
            lines.append("  нет событий")
            continue
        for (_, link_name, link_url), group in channel_groups:
            label = link_name
            if link_url != NO_LINK and link_url != link_name:
                label = f"{link_name} ({link_url})"
            remained = sum(1 for status in group["last"].values() if status == JOINED)
            lines.append(
                f"  {label}: подписалось {len(group['joined'])}, "
                f"отписалось {len(group['left'])}, осталось {remained}"
            )
        lines.append(f"  Отписок всего: {len(channel_left.get(cid, set()))}")
    return "\n".join(lines)


USERNAME_RE = re.compile(r"@?[A-Za-z0-9_]{3,32}")


def build_user_history(csv_path: Path, query: str) -> str:
    """История подписок и отписок пользователя по юзернейму или ID."""
    q = query.strip()
    by_id = q.isdigit()
    username = q.lstrip("@").lower()
    rows: list[list[str]] = []
    for row in all_data_rows(csv_path):
        if len(row) < 5 or row[1] not in (JOINED, LEFT):
            continue
        stored_username = row[4].lstrip("'").lower()
        matched = row[2] == q if by_id else stored_username == "@" + username
        if matched:
            rows.append(row)

    if not rows:
        return f"Записей о {q} не найдено."

    titles = {item["id"]: item.get("title") or "" for item in load_channels(csv_path)}
    latest = rows[-1]
    username_cell = latest[4].lstrip("'")
    lines = [
        f"Пользователь: {latest[3]}, {username_cell}, ID {latest[2]}.",
        "События:",
    ]
    for row in rows:
        try:
            cid = int(row[8]) if len(row) > 8 and row[8] else None
        except ValueError:
            cid = None
        channel = str(cid) if cid is not None else "неизвестен"
        title = titles.get(cid, "") if cid is not None else ""
        if title:
            channel += f" ({title})"
        line = f"- {row[0]} — {row[1]}, канал {channel}"
        link_name = row[5].lstrip("'") if len(row) > 5 else ""
        if link_name and link_name != NO_LINK:
            line += f", ссылка: {link_name}"
        duration = row[7] if len(row) > 7 else ""
        if row[1] == LEFT and duration:
            line += f", в канале: {duration}"
        lines.append(line)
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
        join_row = find_last_join_row(
            csv_path, event.new_chat_member.user.id, event.chat.id
        )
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
        text += f"\nВсего отписок: {count_status(csv_path, LEFT, event.chat.id)}"
    try:
        notifier.put(owner_id, text)
    except Exception as e:
        logging.error("Не удалось поставить уведомление в очередь: %s", e)


HELP_TEXT = (
    "Команды:\n"
    "/start - проверка бота\n"
    "/help - список команд\n"
    "/channels - список отслеживаемых каналов\n"
    "/addchannel <ID канала> - добавить канал\n"
    "/stats [ID канала] - статистика по каналам и ссылкам\n"
    "/newlink [ID канала] <название> - создать пригласительную ссылку (до 32 символов)\n"
    "/deletelink [ID канала] <название или URL> - удалить пригласительную ссылку\n"
    "/export - прислать log.csv\n"
    "Отправьте @username или ID пользователя - история подписок и отписок по каналам"
)


def parse_channel_arg(csv_path: Path, arg: str) -> tuple[int | None, str]:
    """Если первый токен — известный ID канала, возвращает его и остаток строки."""
    first, _, rest = arg.partition(" ")
    if first.lstrip("-").isdigit() and int(first) in tracked_channel_ids(csv_path):
        return int(first), rest.strip()
    return None, arg


def create_dispatcher(
    owner_id: int, channel_id: int, csv_path: Path, notifier: NotificationQueue
) -> Dispatcher:
    dp = Dispatcher()
    try:
        ensure_channel(csv_path, channel_id)
    except OSError as e:
        logging.error("Не удалось сохранить channels.json: %s", e)

    @dp.message(CommandStart())
    async def on_start(message: Message) -> None:
        if message.from_user and message.from_user.id == owner_id:
            await message.answer("Бот работает и следит за каналами.\n\n" + HELP_TEXT)

    @dp.message(Command("help"))
    async def on_help(message: Message) -> None:
        if message.from_user and message.from_user.id == owner_id:
            await message.answer(HELP_TEXT)

    @dp.message(Command("channels"))
    async def on_channels(message: Message) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        lines = ["Каналы:"]
        for item in load_channels(csv_path):
            title = f" - {item['title']}" if item.get("title") else ""
            lines.append(f"{item['id']}{title}")
        await message.answer("\n".join(lines))

    @dp.message(Command("addchannel"))
    async def on_addchannel(message: Message, bot: Bot) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            await message.answer("Использование: /addchannel <ID канала>")
            return
        try:
            new_id = int(arg)
        except ValueError:
            await message.answer("ID канала — целое число, начинается с -100.")
            return
        if not str(new_id).startswith("-100"):
            await message.answer("ID канала должен начинаться с -100.")
            return
        if new_id in tracked_channel_ids(csv_path):
            await message.answer("Этот канал уже добавлен.")
            return
        try:
            chat = await bot.get_chat(new_id)
        except Exception as e:
            logging.error("Не удалось получить канал %s: %s", new_id, e)
            await message.answer(f"Не удалось добавить канал: {e}")
            return
        title = chat.title or ""
        try:
            ensure_channel(csv_path, new_id, title)
        except OSError as e:
            logging.error("Не удалось сохранить channels.json: %s", e)
            await message.answer("Не удалось сохранить список каналов.")
            return
        await message.answer(
            f'Канал "{title or new_id}" ({new_id}) добавлен. '
            'Убедитесь, что бот — администратор канала с правом "Пригласительные ссылки".'
        )

    @dp.message(Command("stats"))
    async def on_stats(message: Message) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        only_channel: int | None = None
        if arg:
            try:
                only_channel = int(arg)
            except ValueError:
                await message.answer("Использование: /stats или /stats <ID канала>")
                return
            if only_channel not in tracked_channel_ids(csv_path):
                await message.answer("Канал не найден. Список каналов: /channels")
                return
        await message.answer(build_stats(csv_path, load_channels(csv_path), only_channel))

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
        arg = parts[1].strip() if len(parts) > 1 else ""
        target, name = parse_channel_arg(csv_path, arg)
        if target is None:
            target = channel_id
        if not name:
            await message.answer("Использование: /newlink [ID канала] <название>")
            return
        if len(name) > 32:
            await message.answer("Название ссылки не должно быть длиннее 32 символов.")
            return
        try:
            link = await bot.create_chat_invite_link(chat_id=target, name=name)
        except Exception as e:
            logging.error("Не удалось создать пригласительную ссылку: %s", e)
            await message.answer(f"Не удалось создать ссылку: {e}")
            return
        try:
            register_link(csv_path, name, link.invite_link, target)
        except OSError as e:
            logging.error("Не удалось сохранить ссылку в links.json: %s", e)
        await message.answer(f'Ссылка "{name}" создана в канале {target}: {link.invite_link}')

    @dp.message(Command("deletelink"))
    async def on_deletelink(message: Message, bot: Bot) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            await message.answer("Использование: /deletelink [ID канала] <название или URL>")
            return
        target, query = parse_channel_arg(csv_path, arg)
        if not query:
            await message.answer("Использование: /deletelink [ID канала] <название или URL>")
            return
        matches = find_links(csv_path, query, target)
        if not matches:
            await message.answer("Ссылка не найдена.")
            return
        if len(matches) > 1:
            await message.answer(
                "Найдено несколько ссылок. Укажите канал: "
                "/deletelink <ID канала> <название или URL>."
            )
            return
        entry = matches[0]
        if entry["deleted"]:
            await message.answer(f'Ссылка "{entry["name"]}" уже удалена.')
            return
        try:
            await bot.revoke_chat_invite_link(
                chat_id=entry["channel_id"], invite_link=entry["url"]
            )
        except Exception as e:
            logging.error("Не удалось удалить пригласительную ссылку: %s", e)
            await message.answer(f"Не удалось удалить ссылку: {e}")
            return
        try:
            mark_link_deleted(csv_path, entry)
        except OSError as e:
            logging.error("Не удалось сохранить links.json: %s", e)
            await message.answer("Ссылка отозвана в Telegram, но отметка об удалении не сохранилась.")
            return
        await message.answer(
            f'Ссылка "{entry["name"]}" удалена, подписки и отписки по ней больше не фиксируются.'
        )

    @dp.message(F.text)
    async def on_user_lookup(message: Message) -> None:
        if not (message.from_user and message.from_user.id == owner_id):
            return
        if message.chat.type != "private":
            return
        text = (message.text or "").strip()
        if not USERNAME_RE.fullmatch(text):
            return
        await message.answer(build_user_history(csv_path, text))

    @dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
    async def on_join(event: ChatMemberUpdated) -> None:
        if event.chat.id not in tracked_channel_ids(csv_path):
            return
        await process_member_event(event, JOINED, owner_id, csv_path, notifier)

    @dp.chat_member(ChatMemberUpdatedFilter(LEAVE_TRANSITION))
    async def on_leave(event: ChatMemberUpdated) -> None:
        if event.chat.id not in tracked_channel_ids(csv_path):
            return
        await process_member_event(event, LEFT, owner_id, csv_path, notifier)

    return dp


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token, owner_id, channel_id, proxy = load_config()
    csv_path = get_csv_path()
    try:
        ensure_channel(csv_path, channel_id)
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

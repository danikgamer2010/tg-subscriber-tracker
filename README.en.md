# Channel Subscriber Tracker Bot

Telegram bot on aiogram 3 that tracks subscriptions and unsubscriptions in one or
several channels, sends notifications to the owner, keeps a CSV log, attributes joins
to invite links, and answers owner-only commands.

[Русская версия](README.md)

[![tests](https://github.com/danikgamer2010/tg-subscriber-tracker/actions/workflows/tests.yml/badge.svg)](https://github.com/danikgamer2010/tg-subscriber-tracker/actions/workflows/tests.yml)

## Features

- `chat_member` updates via long polling: join and leave events for the configured channels.
- Multi-channel support: add channels with `/addchannel`, list them with `/channels`, get per-channel stats with `/stats` or `/stats <channel_id>`.
- Owner notifications with name, username, user ID, Moscow time, and invite link.
- `log.csv` with UTF-8 BOM and `;` separator (opens correctly in Excel).
- Invite link attribution: joins use `event.invite_link`, leaves reuse the last join record of the user.
- Unsubscribe counter in leave notifications and per-link stats in `/stats`.
- Unsubscribe notifications show how long the user stayed in the channel in days, hours,
  and minutes (calculated from the last join record; `нет данных` if there is no join record).
  The value is saved in the `duration` column of `log.csv` (empty for join rows).
- `/newlink <name>` creates an invite link via `create_chat_invite_link`.
- `/export` sends `log.csv` as a Telegram document.
- Persistent notification queue (`outbox.jsonl`) with `TelegramRetryAfter` handling.
- Automatic backup and migration of old 5-column `log.csv` files.
- Busy-file fallback: if `log.csv` is locked, events go to `pending.csv` and are merged later.
- Excel formula injection protection for values starting with `=`, `+`, `-`, `@`.

## Files

- `bot.py` — bot code
- `requirements.txt` — dependencies
- `.env.example` — settings template
- `run.bat` — double-click launcher for Windows
- `render.yaml` — Render Blueprint (paid background worker)
- `tests/test_bot.py` — tests with mocks (no real Telegram token or network)
- `README.md` / `README.en.md` — Russian and English docs

## Quick start

### 1. Create a bot in @BotFather

Send `/newbot`, choose a name and a username ending with `bot`, and copy the token.
Never share the token or commit it to git.

### 2. Add the bot to the channel as an administrator

Open your channel: Channel settings → Administrators → Add administrator → select the bot.

Enable at least the **Invite users via link** permission (in Bot API: `can_invite_users`).
Without it `/newlink` cannot create links. Without administrator status Telegram does not
send `chat_member` updates.

### 3. Get your `user_id`

Message `@userinfobot` and copy your numeric ID. That is `OWNER_ID`.

### 4. Get the channel ID

The channel ID starts with `-100`.

- Forward any post from the channel to `@getidsbot` or `@userinfobot`.
- Or open the channel in Telegram Web and copy a post link like
  `https://t.me/c/1234567890/15`; the channel ID is `-1001234567890`.

### 5. Press `/start` in the bot chat

The bot can only message you first after you press Start. Only the owner gets a reply.
The bot also replies to `/help` with the command list.

### 6. Fill in `.env`

Copy `.env.example` to `.env` and set:

```
BOT_TOKEN=your token from BotFather
OWNER_ID=your numeric ID
CHANNEL_ID=-100...
PROXY_URL=
```

`PROXY_URL` is optional; it supports `http://host:port` and `socks5://user:pass@host:port`.
`DATA_DIR` is optional; if set, `log.csv`, `pending.csv`, and `outbox.jsonl` are stored there.

`.env` is ignored by git.

### 7. Run the bot

On Windows double-click `run.bat`. On Linux/macOS with a virtual environment:

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python bot.py
```

Stop the bot with `Ctrl+C`.

## Commands (owner only)

- `/start` — checks that the bot is running and shows the command list.
- `/help` — command list.
- `/channels` — list of tracked channels.
- `/addchannel <channel_id>` — add another channel (ID starts with `-100`). The bot verifies it via Telegram and saves it to `channels.json`. Add the bot as an administrator of the new channel with the Invite users via link permission.
- `/stats [channel_id]` — per-channel and per-link stats: unique users joined, left, and remained, plus total unsubscribes per channel.
- `/newlink [channel_id] <name>` — creates an invite link in the primary channel (without ID) or in the specified channel (name up to 32 characters).
- `/deletelink [channel_id] <name or URL>` — revokes an invite link in Telegram and marks it deleted in `links.json`. After that, joins and leaves via this link are no longer recorded: no CSV rows and no notifications. Existing `log.csv` rows and `/stats` history remain. If the same name exists in several channels, specify the channel ID.
- `/export` — sends `log.csv` as a document.
- Send `@username` (or a numeric user ID) to the bot in a private chat — it replies with the user's history: when they joined and left, in which channel, via which link, and how long they stayed. Username matching is case-insensitive.

### How to add a second channel

1. Get the new channel ID (starts with `-100`) as described in step 4.
2. Add the bot as an administrator of that channel with the Invite users via link permission.
3. Send `/addchannel -100...` to the bot.
4. Check the list with `/channels` and stats with `/stats`.
5. Create links for the new channel with `/newlink -100... Name`. Without an ID links are created in the primary `CHANNEL_ID` channel.

## Data and storage

- Notifications are sent through a persistent queue. If Telegram returns `TelegramRetryAfter`,
  the bot waits the requested time and retries. Failed notifications stay in `outbox.jsonl`
  and are sent after restart.
- `log.csv` columns: `datetime;status;user_id;full_name;username;link_name;link_url;duration;channel_id`.
- On first start after upgrading from an older version, the bot backs up `log.csv` to
  `log_backup_YYYYMMDD_HHMMSS.csv` and pads old rows without losing data: missing link columns
  get `не определена`, old unsubscribe rows get `нет данных` in `duration`, join rows get an
  empty `duration`, and `channel_id` gets the primary channel ID from `CHANNEL_ID`.
- Values starting with `=`, `+`, `-`, `@` get a leading apostrophe so Excel treats them as text.
- If `log.csv` is locked by Excel, new rows go to `pending.csv` and are merged on the next write
  or after restart.
- Links created via `/newlink` are stored in `links.json` next to `log.csv` with their channel ID. If a link is missing from the registry, `/deletelink` searches for it by name or URL in `log.csv`.
- Tracked channels are stored in `channels.json` next to `log.csv`. The primary channel from `CHANNEL_ID` is added automatically on startup.

## Tests

```
python -m pytest -q
```

Tests use mocks and never contact Telegram.

## Free deployment: FadeHost

FadeHost offers a free plan without a card: one bot 24/7, 256 MB RAM, 0.25 vCPU, 3 GB disk,
1 GB traffic per day. Polling bots stay online; data in `/data` survives deploys and restarts
(`log.csv`, `pending.csv`, `outbox.jsonl`, `links.json`, `channels.json`).
The free plan has no webhook support, which polling does not need.

1. Push the repository to GitHub (public or private) or upload the code in the FadeHost panel.
2. Sign up at fadehost.com and verify your email.
3. In the panel: **Apps → Host an app → Telegram bot** → select the repository or uploaded code.
   Python is detected from `requirements.txt`; the start command defaults to `python bot.py`.
4. Add environment variables:
   `BOT_TOKEN=...`, `OWNER_ID=...`, `CHANNEL_ID=...`, `DATA_DIR=/data`.
5. Click **Deploy** and check the live console for `Бот запущен, канал ..., владелец ...`.
6. Send `/start` and `/stats` to the bot in Telegram.

Limitations of the free plan: one bot per account, 256 MB RAM, 3 GB disk, 1 GB traffic per day,
region chosen by the host, English panel, no backups.

## Paid alternative: Render

Polling needs a Render **Background Worker**; free Render web services sleep after 15 minutes
without HTTP traffic and have no persistent disk. Minimum setup: Starter worker ($9/month) plus
a 1 GB disk ($0.25/month). The included `render.yaml` creates a worker and sets
`DATA_DIR=/var/data`. Set `BOT_TOKEN`, `OWNER_ID`, and `CHANNEL_ID` in the Render dashboard.

## Known limitation

Telegram may omit `invite_link` in a public channel when a user who was already a member leaves
and rejoins via a new link. In that case the bot records `не определена`; there is no link
information in the update to recover. First-time joins and private channels are attributed
correctly.

## Contributing

Issues and pull requests are welcome. Please run `python -m pytest -q` before submitting,
keep the code minimal, and never commit `.env`, tokens, or personal data. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).

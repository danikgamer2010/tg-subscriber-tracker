# Contributing

Thanks for your interest in improving the Channel Subscriber Tracker Bot.

## Issues

- Describe what you expected and what actually happened.
- Include your Python and aiogram versions, deployment platform, and relevant log lines.
- Never paste bot tokens, `.env` contents, or personal data from `log.csv`.

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Make the smallest complete change; keep the code simple and avoid new abstractions.
3. Add or update tests in `tests/test_bot.py` for non-trivial logic.
4. Run the test suite before submitting:

```
python -m pytest -q
```

5. Ensure no secrets, `.env`, `log.csv`, `pending.csv`, or `outbox.jsonl` are committed.
6. Describe the change and how you tested it.

## Style

- Comments, user-facing messages, and README changes: Russian is fine, keep existing style.
- Use straight double quotes only.
- Prefer standard library and existing dependencies over adding new ones.

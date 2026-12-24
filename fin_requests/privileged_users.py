"""Hard-coded privileged users (admin, cfo, fin_worker).

Single source of truth for privileged accounts — NOT configured in .env and
cannot be added, edited, blocked, or removed from the Telegram bot UI.

Each entry is a dict with:
    - "name": display full name (required)
    - "tg_id": Telegram numeric user_id string (or None / "" if none)
    - "slack_id": Slack user_id string like "U01234ABCDE" (or None / "" if none)

Role precedence if the same tg_id or slack_id appears in more than one list:
    admin > cfo > fin_worker

After editing this file, restart the service (`systemctl restart fin-requests`).
"""
from __future__ import annotations

PRIVILEGED_USERS: dict[str, list[dict[str, str | None]]] = {
    "admin": [
        {"name": "Саша LLM", "tg_id": "995863310", "slack_id": "U0B8N88TW1J"},
        {"name": "Аня HRD", "tg_id": "357435244", "slack_id": "D0BHCH7KQBF"},
        {"name": "Вика CFO", "tg_id": "859830142", "slack_id": "U0CUB1VNVPH"},
    ],
    "cfo": [
        {"name": "Вика CFO", "tg_id": "859830142", "slack_id": "U0CUB1VNVPH"},
    ],
    "fin_worker": [
        {"name": "Данил", "tg_id": "8177947022", "slack_id": "U09TJEUVDJ4"},
        {"name": "Альбина", "tg_id": "7060658610", "slack_id": "U0ALBNB79PF"},
    ],
}

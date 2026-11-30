"""Load per-channel chat automations for timers and Twitch follow events."""
from __future__ import annotations

from paths import TWITCH_CHAT_COMMANDS_DIR, ADMIN_DATA_DIR
from web.auth import load_users
import json
import logging

logger = logging.getLogger("twitch_chat_automations")
GLOBAL_FILE = TWITCH_CHAT_COMMANDS_DIR / "global_automations.json"
USERS_FILE = ADMIN_DATA_DIR / "user_chat_automations.json"


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.error("AUTOMATIONS LOAD ERROR %s: %s", path.name, exc)
        return {}


def get_automations(channel: str) -> list[dict]:
    channel = str(channel).strip().lower()
    users_data = _read(USERS_FILE)
    result = []
    for user in load_users():
        if user.get("role") == "admin" or not user.get("enabled", True):
            continue
        assigned = user.get("streamers", [])
        if not isinstance(assigned, list) or channel not in {str(x).strip().lower() for x in assigned}:
            continue
        items = users_data.get(str(user.get("username", "")), [])
        if isinstance(items, list):
            result.extend(dict(item, owner=str(user.get("username", "")), scope="user")
                          for item in items if isinstance(item, dict) and item.get("enabled", True))
    globals_ = _read(GLOBAL_FILE).get("items", [])
    if isinstance(globals_, list):
        result.extend(dict(item, owner="admin", scope="global")
                      for item in globals_ if isinstance(item, dict) and item.get("enabled", True))
    return result

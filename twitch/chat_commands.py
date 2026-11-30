# Twitch chat command loader: legacy channel commands + per-user commands + admin globals.
import json
import logging
from paths import TWITCH_CHAT_COMMANDS_DIR, ADMIN_DATA_DIR
from web.auth import load_users

logger = logging.getLogger("twitch_chat")
_cache = {}
_mtimes = {}

def _load_json(path):
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.error("COMMAND LOAD ERROR %s: %s", path.name, exc)
        return {}

def _mtime(path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None

def _user_commands_file():
    return ADMIN_DATA_DIR / "user_chat_commands.json"

def load_commands(streamer):
    streamer = str(streamer).strip().lower()
    global_file = TWITCH_CHAT_COMMANDS_DIR / "global_commands.json"
    local_file = TWITCH_CHAT_COMMANDS_DIR / f"{streamer}_commands.json"
    user_file = _user_commands_file()
    users = load_users()
    # Personal commands are available only in chats assigned to their owner.
    owners = sorted(
        (
            str(user.get("username", "")).strip(),
            tuple(sorted(
                str(channel).strip().lower()
                for channel in user.get("streamers", [])
                if str(channel).strip()
            )) if isinstance(user.get("streamers", []), list) else (),
        )
        for user in users
        if user.get("enabled", True) and user.get("role") != "admin"
        and str(user.get("username", "")).strip()
    )
    signature = tuple((str(path), _mtime(path)) for path in (global_file, local_file, user_file)) + (tuple(owners),)
    cached = _cache.get(streamer)
    if cached and cached[0] == signature:
        return cached[1].copy()

    commands = {}
    # Legacy per-channel commands remain supported.
    commands.update(_load_json(local_file))
    user_data = _load_json(user_file)
    for username, assigned_channels in owners:
        if streamer not in assigned_channels:
            continue
        user_commands = user_data.get(username, {})
        if isinstance(user_commands, dict):
            commands.update(user_commands)
    # Global administrator commands always win name collisions.
    commands.update(_load_json(global_file))
    _cache[streamer] = (signature, commands.copy())
    logger.info("COMMANDS LOADED %s: %s", streamer, list(commands))
    return commands

def get_command(streamer, command):
    return load_commands(streamer).get(str(command).lower())

def get_all_commands(streamer):
    return load_commands(streamer)

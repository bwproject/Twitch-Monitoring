"""Secure Twitch bot-account OAuth authorization and token storage."""
from __future__ import annotations

import secrets
import time
from urllib.parse import urlencode

import requests

from paths import DATA_DIR
from runtime_config import read_integration_settings, save_integration_settings

_PENDING: dict[str, dict] = {}
REDIRECT_URI = "https://twitch.projectbw.ru/admin/api/twitch/oauth/callback"
SCOPES = ["user:read:chat", "user:write:chat", "moderator:read:followers"]


def _credentials() -> tuple[str, str]:
    settings = read_integration_settings()
    client_id = str(settings.get("twitch_client_id") or __import__("os").getenv("TWITCH_CLIENT_ID", "")).strip()
    client_secret = str(settings.get("twitch_client_secret") or __import__("os").getenv("TWITCH_CLIENT_SECRET", "")).strip()
    if not client_id or not client_secret:
        raise ValueError("Сначала укажи Twitch Client ID и Client Secret в настройках интеграций.")
    return client_id, client_secret


def begin_oauth(admin_username: str) -> str:
    client_id, _ = _credentials()
    now = time.time()
    for key in list(_PENDING):
        if _PENDING[key]["expires_at"] < now:
            _PENDING.pop(key, None)
    state = secrets.token_urlsafe(32)
    _PENDING[state] = {"admin": admin_username, "expires_at": now + 600}
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "force_verify": "true",
    }
    return "https://id.twitch.tv/oauth2/authorize?" + urlencode(params)


def complete_oauth(code: str, state: str, username: str) -> dict:
    pending = _PENDING.pop(state, None)
    if not pending or pending["expires_at"] < time.time() or not secrets.compare_digest(pending["admin"], username):
        raise ValueError("OAuth state недействителен или истёк. Запусти подключение заново.")
    if not code:
        raise ValueError("Twitch не вернул authorization code.")
    client_id, client_secret = _credentials()
    response = requests.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        },
        timeout=20,
    )
    if not response.ok:
        raise ValueError("Не удалось обменять OAuth code: " + str(response.status_code))
    token_data = response.json()
    access_token = str(token_data.get("access_token", ""))
    refresh_token = str(token_data.get("refresh_token", ""))
    scopes = token_data.get("scope", [])
    if not access_token or not refresh_token or not {"user:read:chat", "user:write:chat"}.issubset(set(scopes)):
        raise ValueError("Twitch не выдал все необходимые разрешения для чата и отслеживания фолловеров.")
    user_response = requests.get(
        "https://api.twitch.tv/helix/users",
        headers={"Client-ID": client_id, "Authorization": f"Bearer {access_token}"},
        timeout=20,
    )
    if not user_response.ok:
        raise ValueError("Токен получен, но не удалось проверить Twitch-аккаунт.")
    users = user_response.json().get("data", [])
    if not users:
        raise ValueError("Twitch не вернул данные аккаунта.")
    account = users[0]
    save_integration_settings({
        "twitch_oauth": access_token,
        "twitch_refresh_token": refresh_token,
        "twitch_bot_nick": account["login"],
        "twitch_bot_id": account["id"],
        "twitch_oauth_scopes": " ".join(scopes),
    })
    return {"login": account["login"], "id": account["id"]}


def oauth_connection_status() -> dict:
    settings = read_integration_settings()
    login = str(settings.get("twitch_bot_nick") or "").strip()
    token = str(settings.get("twitch_oauth") or "").strip()
    refresh = str(settings.get("twitch_refresh_token") or "").strip()
    return {"connected": bool(login and token and refresh), "login": login or None}


def disconnect_oauth() -> None:
    settings = read_integration_settings()
    for key in ("twitch_oauth", "twitch_refresh_token", "twitch_bot_nick", "twitch_bot_id", "twitch_oauth_scopes"):
        settings.pop(key, None)
    from runtime_config import SETTINGS_FILE
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = SETTINGS_FILE.with_suffix(".tmp")
    import json
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        temp.chmod(0o600)
    except OSError:
        pass
    temp.replace(SETTINGS_FILE)


def refresh_bot_token() -> dict:
    """Refresh the bot account's user token and persist Twitch's rotated refresh token."""
    settings = read_integration_settings()
    client_id, client_secret = _credentials()
    refresh_token = str(settings.get("twitch_refresh_token") or "").strip()
    if not refresh_token:
        raise ValueError("Нет Twitch refresh token. Переподключи аккаунт бота в админке.")
    response = requests.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=20,
    )
    if not response.ok:
        raise ValueError("Не удалось обновить Twitch OAuth token: HTTP " + str(response.status_code))
    data = response.json()
    access_token = str(data.get("access_token") or "")
    rotated_refresh = str(data.get("refresh_token") or refresh_token)
    scopes = data.get("scope", [])
    if not access_token or not set(SCOPES).issubset(set(scopes)):
        raise ValueError("Обновлённый Twitch token не содержит обязательных chat scopes. Переподключи аккаунт бота.")
    save_integration_settings({
        "twitch_oauth": access_token,
        "twitch_refresh_token": rotated_refresh,
        "twitch_oauth_scopes": " ".join(scopes),
    })
    return {"access_token": access_token, "refresh_token": rotated_refresh, "scopes": scopes}

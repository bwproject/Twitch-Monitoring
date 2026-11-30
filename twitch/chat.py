"""Twitch chat bot powered by EventSub WebSockets and the Helix Send Chat Message API."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Any

import aiohttp
from dotenv import load_dotenv

from runtime_status import update as update_runtime_status
from .chat_commands import get_all_commands
from .chat_automations import get_automations
from paths import LOG_DIR, TWITCH_STREAMERS_FILE
from runtime_config import apply_integration_settings

load_dotenv()

LOG_DIR.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger("twitch_chat")
if not logger.handlers:
    handler = logging.FileHandler(LOG_DIR / "chat.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)

TWITCH_API = "https://api.twitch.tv/helix"
OAUTH_VALIDATE = "https://id.twitch.tv/oauth2/validate"
EVENTSUB_WS = "wss://eventsub.wss.twitch.tv/ws"
REQUIRED_SCOPES = {"user:read:chat", "user:write:chat"}


def load_channels() -> list[str]:
    try:
        data = json.loads(TWITCH_STREAMERS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("Не удалось прочитать список Twitch-каналов")
        return []
    if not isinstance(data, list):
        return []
    result = []
    for item in data:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("login") or "").strip().lower()
            if name and name not in result:
                result.append(name)
    return result


class TwitchEventSubBot:
    def __init__(self) -> None:
        self.client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
        self.access_token = os.getenv("TWITCH_OAUTH", "").strip()
        self.refresh_token = os.getenv("TWITCH_REFRESH_TOKEN", "").strip()
        self.bot_login = os.getenv("TWITCH_BOT_NICK", "").strip().lower()
        self.bot_id = os.getenv("TWITCH_BOT_ID", "").strip()
        self.prefix = os.getenv("TWITCH_CHAT_PREFIX", "!")
        self.session: aiohttp.ClientSession | None = None
        self.subscribed_channels: set[str] = set()
        self.seen_ids: set[str] = set()
        self.seen_order: deque[str] = deque(maxlen=2000)
        self.channel_ids: dict[str, str] = {}
        self.timer_last_sent: dict[str, float] = {}
        self.follow_seen: dict[str, set[str]] = {}
        self.follow_poll_at: dict[str, float] = {}
        self.automation_error_at: dict[str, float] = {}
        self.automation_tick_at = 0.0

    def headers(self) -> dict[str, str]:
        return {
            "Client-ID": self.client_id,
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    async def refresh_access_token(self) -> None:
        from twitch.oauth import refresh_bot_token
        data = await asyncio.to_thread(refresh_bot_token)
        self.access_token = data["access_token"]
        self.refresh_token = data["refresh_token"]
        logger.info("OAuth access token Twitch обновлён")

    async def validate_token(self) -> None:
        assert self.session is not None
        async with self.session.get(
            OAUTH_VALIDATE,
            headers={"Authorization": f"OAuth {self.access_token}"},
        ) as response:
            if response.status == 401:
                await self.refresh_access_token()
                async with self.session.get(
                    OAUTH_VALIDATE,
                    headers={"Authorization": f"OAuth {self.access_token}"},
                ) as retry:
                    payload = await retry.json(content_type=None)
                    if retry.status != 200:
                        raise RuntimeError(f"OAuth token validation: HTTP {retry.status}: {payload}")
            else:
                payload = await response.json(content_type=None)
                if response.status != 200:
                    raise RuntimeError(f"OAuth token validation: HTTP {response.status}: {payload}")
        scopes = set(payload.get("scopes", []))
        missing = REQUIRED_SCOPES - scopes
        if missing:
            raise RuntimeError(
                "Требуется заново подключить Twitch-аккаунт бота в админке. "
                "Не выданы OAuth-разрешения: " + ", ".join(sorted(missing))
            )
        if str(payload.get("user_id", "")) != self.bot_id:
            raise RuntimeError("TWITCH_BOT_ID не совпадает с владельцем OAuth-токена. Переподключите аккаунт бота.")
        logger.info("OAuth проверен: %s (%s), scopes=%s", payload.get("login"), self.bot_id, sorted(scopes))

    async def api_request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Any = None,
        body: dict | None = None,
    ) -> dict:
        assert self.session is not None
        url = endpoint if endpoint.startswith("https://") else f"{TWITCH_API}/{endpoint.lstrip('/')}"
        for attempt in range(2):
            async with self.session.request(
                method,
                url,
                headers=self.headers(),
                params=params,
                json=body,
            ) as response:
                payload = await response.json(content_type=None)
                if response.status == 401 and attempt == 0:
                    await self.refresh_access_token()
                    continue
                if response.status >= 400:
                    message = payload.get("message") if isinstance(payload, dict) else str(payload)
                    raise RuntimeError(f"Twitch API {method} {url}: HTTP {response.status}: {message}")
                return payload
        raise RuntimeError("Twitch API: не удалось выполнить запрос после обновления OAuth")

    async def resolve_channels(self, names: list[str]) -> dict[str, str]:
        if not names:
            return {}
        params = [("login", name) for name in names]
        payload = await self.api_request("GET", "users", params=params)
        result = {
            str(item.get("login", "")).lower(): str(item.get("id", ""))
            for item in payload.get("data", [])
            if item.get("login") and item.get("id")
        }
        missing = sorted(set(names) - set(result))
        if missing:
            logger.warning("Не найдены Twitch-каналы: %s", missing)
        return result

    async def subscribe(self, session_id: str, names: list[str]) -> set[str]:
        channel_ids = await self.resolve_channels(names)
        self.channel_ids = channel_ids
        subscribed: set[str] = set()
        failures: list[str] = [f"#{name}: канал не найден через Twitch API" for name in sorted(set(names) - set(channel_ids))]
        for login, broadcaster_id in channel_ids.items():
            body = {
                "type": "channel.chat.message",
                "version": "1",
                "condition": {
                    "broadcaster_user_id": broadcaster_id,
                    "user_id": self.bot_id,
                },
                "transport": {
                    "method": "websocket",
                    "session_id": session_id,
                },
            }
            try:
                await self.api_request("POST", "eventsub/subscriptions", body=body)
                subscribed.add(login)
                logger.info("EventSub подписка активна: #%s", login)
            except Exception as exc:
                failures.append(f"#{login}: {exc}")
                logger.error("Не удалось подписаться на #%s: %s", login, exc)
        self.subscribed_channels = subscribed
        if not subscribed:
            raise RuntimeError("Не удалось подписаться ни на один Twitch-чат. " + " | ".join(failures))
        update_runtime_status(
            "twitch_chat",
            state="connected",
            username=self.bot_login,
            channels=sorted(subscribed),
            subscribed_channels=sorted(subscribed),
            configured_channels=sorted(set(names)),
            error="Частичные ошибки подписки: " + " | ".join(failures) if failures else None,
        )
        return subscribed

    async def send_chat_message(self, channel_id: str, message: str, reply_to: str | None = None) -> None:
        body = {
            "broadcaster_id": channel_id,
            "sender_id": self.bot_id,
            "message": message[:500],
        }
        if reply_to:
            body["reply_parent_message_id"] = reply_to
        result = await self.api_request("POST", "chat/messages", body=body)
        items = result.get("data", [])
        if items and not items[0].get("is_sent", False):
            reason = items[0].get("drop_reason") or {}
            logger.warning("Twitch не отправил сообщение в %s: %s", channel_id, reason.get("message") or reason.get("code"))
        else:
            logger.info("Ответ отправлен в Twitch #%s", channel_id)

    async def process_automations(self) -> None:
        """Run per-channel timer messages and poll the newest follower when configured."""
        now = time.monotonic()
        for channel in sorted(self.subscribed_channels):
            channel_id = self.channel_ids.get(channel)
            if not channel_id:
                continue
            items = get_automations(channel)
            for item in items:
                kind = str(item.get("type", ""))
                identifier = str(item.get("id", ""))
                message = str(item.get("message", "")).strip()
                if not identifier or not message:
                    continue
                key = f"{channel}:{item.get('scope')}:{item.get('owner')}:{identifier}"
                if kind == "timer":
                    try:
                        interval = max(5, min(1440, int(item.get("interval_minutes", 60)))) * 60
                    except (TypeError, ValueError):
                        continue
                    last = self.timer_last_sent.setdefault(key, now)
                    if now - last >= interval:
                        try:
                            await self.send_chat_message(channel_id, message)
                            self.timer_last_sent[key] = now
                        except Exception:
                            logger.exception("Не удалось отправить таймерное сообщение в #%s", channel)
                elif kind == "follow" and now - self.follow_poll_at.get(channel, 0) >= 60:
                    self.follow_poll_at[channel] = now
                    try:
                        payload = await self.api_request(
                            "GET", "channels/followers",
                            params={"broadcaster_id": channel_id, "moderator_id": self.bot_id, "first": 100},
                        )
                        followers = payload.get("data", [])
                        current_ids = {
                            str(follower.get("user_id", ""))
                            for follower in followers if follower.get("user_id")
                        }
                        seen = self.follow_seen.get(channel)
                        if seen is None:
                            # Establish a baseline on first run; do not greet old followers.
                            self.follow_seen[channel] = current_ids
                            continue
                        new_followers = [
                            follower for follower in reversed(followers)
                            if str(follower.get("user_id", "")) and str(follower.get("user_id", "")) not in seen
                        ]
                        seen.update(current_ids)
                        if len(seen) > 500:
                            self.follow_seen[channel] = set(list(seen)[-250:])
                            seen = self.follow_seen[channel]
                        for follower in new_followers:
                            user_name = str(follower.get("user_name") or "Новый зритель")
                            rendered = message.replace("{user}", user_name).replace("{channel}", channel)
                            await self.send_chat_message(channel_id, rendered)
                    except Exception as exc:
                        last_error = self.automation_error_at.get(channel, 0)
                        if now - last_error >= 300:
                            logger.warning(
                                "Не удалось проверить новых фолловеров #%s. Проверь moderator:read:followers "
                                "и права модератора аккаунта бота: %s", channel, exc
                            )
                            self.automation_error_at[channel] = now

    async def handle_notification(self, envelope: dict) -> None:
        metadata = envelope.get("metadata", {})
        message_id = str(metadata.get("message_id", ""))
        if message_id:
            if message_id in self.seen_ids:
                logger.debug("Повторное EventSub-событие пропущено: %s", message_id)
                return
            if len(self.seen_order) == self.seen_order.maxlen:
                expired = self.seen_order.popleft()
                self.seen_ids.discard(expired)
            self.seen_order.append(message_id)
            self.seen_ids.add(message_id)

        payload = envelope.get("payload", {})
        event = payload.get("event", {})
        channel = str(event.get("broadcaster_user_login", "")).lower()
        channel_id = str(event.get("broadcaster_user_id", ""))
        chatter_id = str(event.get("chatter_user_id", ""))
        text = str((event.get("message") or {}).get("text", "")).strip()
        if not channel or not channel_id or not text:
            return
        if chatter_id == self.bot_id or not text.startswith(self.prefix):
            return

        command = text.split()[0].lower()
        logger.info("Получена команда %s в #%s от %s", command, channel, event.get("chatter_user_name", "unknown"))
        commands = get_all_commands(channel)
        data = commands.get(command)
        if not data:
            logger.info("Команда не найдена: %s в #%s", command, channel)
            return
        response = data if isinstance(data, str) else data.get("text", "") if isinstance(data, dict) else ""
        response = str(response).strip()
        if not response:
            logger.warning("Команда %s в #%s имеет пустой ответ", command, channel)
            return
        try:
            await self.send_chat_message(channel_id, response, str(event.get("message_id") or "") or None)
        except Exception:
            logger.exception("Не удалось ответить на %s в #%s", command, channel)

    async def run(self) -> None:
        if not all([self.client_id, self.client_secret, self.access_token, self.bot_login, self.bot_id]):
            raise RuntimeError("Не заполнены Twitch Client ID/Secret или OAuth-данные аккаунта чат-бота")
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            self.session = session
            await self.validate_token()
            backoff = 2
            while True:
                names = load_channels()
                if not names:
                    self.subscribed_channels.clear()
                    update_runtime_status(
                        "twitch_chat",
                        state="disabled",
                        username=self.bot_login,
                        channels=[],
                        subscribed_channels=[],
                        configured_channels=[],
                        error="Нет подключённых Twitch-каналов",
                    )
                    await asyncio.sleep(15)
                    continue
                update_runtime_status(
                    "twitch_chat",
                    state="connecting",
                    username=self.bot_login,
                    configured_channels=sorted(set(names)),
                    channels=sorted(self.subscribed_channels),
                    subscribed_channels=sorted(self.subscribed_channels),
                    error=None,
                )
                try:
                    # AsyncExitStack keeps the old socket alive until Twitch confirms
                    # that the replacement socket has received its session_welcome.
                    async with AsyncExitStack() as sockets:
                        logger.info("Подключение EventSub WebSocket: %s", EVENTSUB_WS)
                        ws = await sockets.enter_async_context(
                            session.ws_connect(EVENTSUB_WS, autoping=True, autoclose=True, max_msg_size=2**20)
                        )
                        welcome = await asyncio.wait_for(ws.receive(), timeout=15)
                        if welcome.type != aiohttp.WSMsgType.TEXT:
                            raise RuntimeError(f"EventSub не прислал welcome: {welcome.type}")
                        first = json.loads(welcome.data)
                        if first.get("metadata", {}).get("message_type") != "session_welcome":
                            raise RuntimeError("Первое сообщение EventSub не session_welcome")
                        session_data = first.get("payload", {}).get("session", {})
                        session_id = str(session_data.get("id", ""))
                        keepalive = int(session_data.get("keepalive_timeout_seconds") or 10)
                        if not session_id:
                            raise RuntimeError("EventSub welcome не содержит session_id")
                        await self.subscribe(session_id, names)
                        backoff = 2
                        last_message = time.monotonic()
                        last_channel_check = time.monotonic()

                        while True:
                            try:
                                incoming = await asyncio.wait_for(ws.receive(), timeout=5)
                            except asyncio.TimeoutError:
                                incoming = None

                            now = time.monotonic()
                            if incoming is not None:
                                if incoming.type == aiohttp.WSMsgType.TEXT:
                                    last_message = now
                                    envelope = json.loads(incoming.data)
                                    kind = envelope.get("metadata", {}).get("message_type")

                                    if kind == "notification":
                                        await self.handle_notification(envelope)
                                    elif kind == "session_keepalive":
                                        logger.debug("EventSub keepalive")
                                    elif kind == "session_reconnect":
                                        reconnect_url = str(
                                            envelope.get("payload", {}).get("session", {}).get("reconnect_url") or ""
                                        )
                                        if not reconnect_url.startswith("wss://"):
                                            raise RuntimeError("EventSub reconnect не содержит корректный WSS URL")

                                        logger.info(
                                            "Twitch запросил перенос EventSub-сессии; подключаем новый WebSocket"
                                        )
                                        replacement = await sockets.enter_async_context(
                                            session.ws_connect(
                                                reconnect_url,
                                                autoping=True,
                                                autoclose=True,
                                                max_msg_size=2**20,
                                            )
                                        )
                                        replacement_welcome = await asyncio.wait_for(
                                            replacement.receive(), timeout=15
                                        )
                                        if replacement_welcome.type != aiohttp.WSMsgType.TEXT:
                                            raise RuntimeError(
                                                "Новый EventSub WebSocket не прислал session_welcome"
                                            )
                                        replacement_payload = json.loads(replacement_welcome.data)
                                        if replacement_payload.get("metadata", {}).get("message_type") != "session_welcome":
                                            raise RuntimeError(
                                                "Новый EventSub WebSocket не подтвердил session_welcome"
                                            )

                                        replacement_session = replacement_payload.get("payload", {}).get("session", {})
                                        if not replacement_session.get("id"):
                                            raise RuntimeError(
                                                "Новый EventSub session_welcome не содержит session_id"
                                            )

                                        # Twitch transfers existing subscriptions to this socket.
                                        # Do not create duplicate subscriptions after a reconnect.
                                        ws = replacement
                                        keepalive = int(
                                            replacement_session.get("keepalive_timeout_seconds") or keepalive
                                        )
                                        last_message = time.monotonic()
                                        last_channel_check = last_message
                                        logger.info("EventSub WebSocket успешно перенесён; подписки сохранены")
                                        continue
                                    elif kind == "revocation":
                                        sub = envelope.get("payload", {}).get("subscription", {})
                                        logger.error(
                                            "EventSub подписка отозвана: %s (%s)",
                                            sub.get("type"),
                                            sub.get("status"),
                                        )
                                        raise RuntimeError(
                                            f"EventSub подписка отозвана: {sub.get('status')}"
                                        )
                                elif incoming.type in (
                                    aiohttp.WSMsgType.CLOSED,
                                    aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.ERROR,
                                ):
                                    raise RuntimeError(f"EventSub WebSocket закрыт: {incoming.data}")

                            if now - self.automation_tick_at >= 5:
                                self.automation_tick_at = now
                                await self.process_automations()

                            if now - last_message > keepalive + 10:
                                raise RuntimeError("Истёк таймаут EventSub keepalive")

                            if now - last_channel_check >= 20:
                                current_names = load_channels()
                                if set(current_names) != set(names):
                                    logger.info(
                                        "Список Twitch-каналов изменился — пересоздаём EventSub-подписки"
                                    )
                                    break
                                last_channel_check = now
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    update_runtime_status(
                        "twitch_chat",
                        state="error",
                        username=self.bot_login,
                        channels=sorted(self.subscribed_channels),
                        subscribed_channels=sorted(self.subscribed_channels),
                        configured_channels=sorted(set(names)),
                        error=str(exc),
                    )
                    logger.exception("Twitch EventSub worker error")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)


async def start_chat_bot() -> None:
    apply_integration_settings()
    update_runtime_status("twitch_chat", state="connecting", channels=[], subscribed_channels=[], configured_channels=[], error=None)
    bot = TwitchEventSubBot()
    await bot.run()


async def main() -> None:
    await start_chat_bot()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Twitch chat stopped")

from __future__ import annotations
import json, re, os, uuid, hmac, hashlib, time, base64
from urllib.parse import parse_qsl
from datetime import datetime, timezone
from pathlib import Path
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from web.auth import authenticate, get_session_secret, load_users, save_users
from runtime_status import snapshot as runtime_status_snapshot
from runtime_config import save_integration_settings, integration_status
from twitch.api import get_streamer_status, get_live_preview
from paths import ROOT_DIR, TWITCH_STREAMERS_FILE, TWITCH_STREAMER_CONFIG_DIR, APPLICATIONS_FILE, TEMPLATES_DIR, DATA_DIR

BASE_DIR = ROOT_DIR
STREAMERS_FILE = TWITCH_STREAMERS_FILE
ADMIN_HTML = TEMPLATES_DIR / "admin.html"
TWITCH_WEBAPP_HTML = TEMPLATES_DIR / "twitch" / "index.html"
router=APIRouter()
def configure_web_app(app):
    app.add_middleware(SessionMiddleware,secret_key=get_session_secret(),session_cookie="twitch_admin_session",
                       same_site="lax",https_only=os.getenv("WEB_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on"),max_age=43200)
    app.include_router(router)
def current_user(request):
    """Resolve the signed-in account against current server-side permissions."""
    session_user = request.session.get("user")
    if not isinstance(session_user, dict) or not session_user.get("username"):
        return None
    username = str(session_user["username"])
    account = next((item for item in load_users()
                    if str(item.get("username", "")) == username), None)
    if not account or not account.get("enabled", True):
        request.session.clear()
        return None
    return {
        "username": account["username"],
        "role": account.get("role", "user"),
        "streamers": [str(x).strip().lower() for x in account.get("streamers", [])],
    }
def require_user(request): return current_user(request)
def load_json(file):
    try:
        with file.open("r",encoding="utf-8") as f: return json.load(f)
    except (OSError,ValueError) as exc:
        print("[WEBAPP JSON ERROR]",file,exc); return None
def save_json(file,data):
    file.parent.mkdir(parents=True,exist_ok=True)
    temp=file.with_suffix(file.suffix+".tmp")
    with temp.open("w",encoding="utf-8") as f: json.dump(data,f,ensure_ascii=False,indent=2)
    temp.replace(file)
def get_streamer_file(name):
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,50}",name): raise ValueError("Некорректное имя стримера")
    return TWITCH_STREAMER_CONFIG_DIR / f"{name}.json"
def load_streamers():
    data=load_json(STREAMERS_FILE)
    return data if isinstance(data,list) else []

STREAMER_ORDER_FILE = STREAMERS_FILE.parent / "streamer_order.json"
def ordered_streamers(items):
    """Apply the administrator's public display order; append newly added channels."""
    try:
        saved = load_json(STREAMER_ORDER_FILE)
    except Exception:
        saved = None
    if not isinstance(saved, list):
        saved = []
    by_name = {str(item.get("name", "")).strip().lower(): item for item in items
               if isinstance(item, dict) and item.get("name")}
    ordered = [by_name.pop(str(name).strip().lower()) for name in saved
               if str(name).strip().lower() in by_name]
    ordered.extend(item for item in items if isinstance(item, dict)
                   and str(item.get("name", "")).strip().lower() in by_name
                   and by_name.pop(str(item.get("name", "")).strip().lower(), None) is not None)
    return ordered
def load_streamer(name):
    custom=get_streamer_file(name)
    if custom.exists():
        data=load_json(custom)
        if isinstance(data,dict): return data
    for item in load_streamers():
        if str(item.get("name","")).lower()==name.lower(): return item
    return None
def save_streamer(data):
    name=str(data.get("name","")).strip().lower()
    save_json(get_streamer_file(name),data)
def can_edit(user,name):
    return bool(user and (
        user.get("role") == "admin"
        or name.strip().lower() in user.get("streamers", [])
    ))

def telegram_webapp_user_id(request: Request) -> int | None:
    """Validate Telegram Mini App initData; never trust a client-supplied user ID."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    if not init_data or not token:
        return None
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = fields.pop("hash")
        auth_date = int(fields["auth_date"])
        now = int(time.time())
        if auth_date > now + 30 or now - auth_date > 86400:
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None
        telegram_user = json.loads(fields["user"])
        return int(telegram_user["id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None

def telegram_owns_streamer(request: Request, name: str):
    telegram_id = telegram_webapp_user_id(request)
    if telegram_id is None:
        return None
    streamer = load_streamer(name)
    if not streamer:
        return None
    owner_value = streamer.get("tg_id")
    if owner_value in (None, ""):
        master = next((item for item in load_streamers()
                       if str(item.get("name", "")).lower() == name.lower()), None)
        owner_value = master.get("tg_id") if master else None
        if owner_value not in (None, ""):
            streamer = dict(streamer)
            streamer["tg_id"] = owner_value
    try:
        owner_id = int(owner_value or 0)
    except (TypeError, ValueError):
        return None
    return streamer if owner_id == telegram_id else None
@router.get("/", include_in_schema=False)
async def landing_page(): return FileResponse(TEMPLATES_DIR / "index.html")

@router.get("/status", include_in_schema=False)
async def public_status():
    status = runtime_status_snapshot()
    return {
        "telegram": {"state": status["telegram"]["state"], "label": status["telegram"].get("label")},
        "discord": {"state": status["discord"]["state"], "username": status["discord"].get("username"), "id": status["discord"].get("id")},
        "lolka": {"state": status["lolka"]["state"], "username": status["lolka"].get("username")},
        "twitch_chat": {"state": status["twitch_chat"]["state"], "username": status["twitch_chat"].get("username"), "channels": status["twitch_chat"].get("channels", []), "configured_channels": status["twitch_chat"].get("configured_channels", []), "error": status["twitch_chat"].get("error")},
        "twitch_monitor": {"state": status["twitch_monitor"]["state"], "last_check": status["twitch_monitor"].get("last_check")},
    }

@router.get("/admin/api/status")
async def admin_runtime_status(request: Request):
    if not require_user(request):
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    return runtime_status_snapshot()

@router.get("/public/streamers", include_in_schema=False)
async def public_streamers():
    """Public list of configured Twitch channels, profile images and live/offline previews."""
    items = ordered_streamers(load_streamers())
    names = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("login") or item.get("username") or "").strip().lower()
        if re.fullmatch(r"[a-zA-Z0-9_]{1,50}", name) and name not in names:
            names.append(name)
    if not names:
        return {"streamers": [], "live": []}

    api = __import__("twitch.api", fromlist=["get_streamers_status", "get_twitch_api"])
    try:
        statuses = await run_in_threadpool(api.get_streamers_status, names)
    except Exception as exc:
        print("[PUBLIC STREAMERS STATUS ERROR]", exc)
        statuses = {}

    # Helix /users provides profile avatars and optional offline channel banners.
    try:
        users = await run_in_threadpool(api.get_twitch_api().fetch_users, names)
    except Exception as exc:
        print("[PUBLIC STREAMERS USERS ERROR]", exc)
        users = {}

    result = []
    for name in names:
        status = statuses.get(name) or {}
        profile = users.get(name) or {}
        online = bool(status.get("online") or (status.get("offline") is False and status.get("started_at")))
        live_thumb = str(status.get("thumbnail_url") or "")
        if live_thumb:
            live_thumb = live_thumb.replace("{width}", "640").replace("{height}", "360")

        avatar = str(profile.get("profile_image_url") or status.get("profile_image_url") or "")
        offline_preview = str(profile.get("offline_image_url") or status.get("offline_image_url") or "")
        # A profile avatar is a reliable fallback when a channel has no custom offline banner.
        preview = live_thumb if online and live_thumb else (offline_preview or avatar)
        result.append({
            "name": name,
            "display_name": profile.get("display_name") or status.get("user_name") or status.get("user_login") or name,
            "is_live": online,
            "title": status.get("title") or "",
            "game_name": status.get("game_name") or "",
            "viewer_count": int(status.get("viewer_count") or 0),
            "started_at": status.get("started_at") or "",
            "avatar_url": avatar,
            "thumbnail_url": live_thumb,
            "preview_url": preview,
            "url": f"https://twitch.tv/{name}",
        })
    return {"streamers": result, "live": [item for item in result if item["is_live"]]}
 
@router.get("/apply", include_in_schema=False)
async def application_page(): return FileResponse(TEMPLATES_DIR / "apply.html")

@router.get("/admin",include_in_schema=False)
@router.get("/admin/login",include_in_schema=False)
async def admin_page(): return FileResponse(ADMIN_HTML)
@router.post("/admin/api/login")
async def admin_login(request:Request):
    try:
        data=await request.json()
        user=authenticate(str(data.get("username","")),str(data.get("password","")))
    except Exception: user=None
    if not user: return JSONResponse({"ok":False,"error":"Неверный логин или пароль"},status_code=401)
    request.session.clear(); request.session["user"]=user
    return {"ok":True,"user":{"username":user["username"],"role":user["role"]}}
@router.post("/admin/api/logout")
async def admin_logout(request:Request):
    request.session.clear(); return {"ok":True}
@router.get("/admin/api/me")
async def admin_me(request:Request):
    user=require_user(request)
    if not user: return JSONResponse({"error":"Требуется вход"},status_code=401)
    return {"username":user["username"],"role":user["role"]}
@router.get("/admin/api/streamers")
async def admin_streamers(request:Request):
    user=require_user(request)
    if not user: return JSONResponse({"error":"Требуется вход"},status_code=401)
    items=ordered_streamers(load_streamers())
    if user.get("role")!="admin":
        allowed=set(user.get("streamers",[])); items=[x for x in items if str(x.get("name","")).lower() in allowed]
    return [{"name":x.get("name")} for x in items if x.get("name")]


@router.put("/admin/api/streamers/order")
async def admin_update_streamer_order(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Менять порядок стримеров может только администратор"}, status_code=403)
    try:
        payload = await request.json()
        names = payload.get("order") if isinstance(payload, dict) else None
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            raise ValueError("Ожидается список Twitch-логинов")
        names = [name.strip().lower() for name in names]
        if len(names) != len(set(names)):
            raise ValueError("В списке есть повторяющиеся каналы")
        current = {str(item.get("name", "")).strip().lower() for item in load_streamers()
                   if isinstance(item, dict) and item.get("name")}
        if set(names) != current:
            raise ValueError("Список каналов изменился. Обновите страницу и попробуйте снова.")
        save_json(STREAMER_ORDER_FILE, names)
        return {"ok": True, "order": names}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

@router.post("/admin/api/streamers")
async def admin_add_streamer(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Добавлять Twitch-каналы может только администратор"}, status_code=403)

    try:
        payload = await request.json()
        name = str(payload.get("name", "")).strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-z0-9_]{1,25}", name):
            raise ValueError("Укажите корректный Twitch-логин (латинские буквы, цифры и _, до 25 символов).")

        existing = load_streamers()
        if any(str(item.get("name", "")).lower() == name for item in existing):
            return JSONResponse({"error": f"Канал @{name} уже добавлен."}, status_code=409)

        # Confirm that this login is a real Twitch account before writing any files.
        preview = await run_in_threadpool(get_live_preview, name)
        streamer = {
            "name": preview.get("login", name),
            "preview": True,
            "channels": [],
            "messages": {
                "start": "🟢 <b><a href=\"{url}\">{name}</a></b> начал трансляцию!\n🟢 Категория: <b>{game}</b>\n🟢 Название: <i>{title}</i>",
                "title_change": "Сменил название: <b><a href=\"{url}\">{name}</a></b>\nС \"<i>{old_title}</i>\" на \"<i>{title}</i>\"",
                "game_change": "Сменил категорию: <b><a href=\"{url}\">{name}</a></b>\nС \"<b>{old_game}</b>\" на \"<b>{game}</b>\"",
                "end": "🔴 <b><a href=\"{url}\">{name}</a></b> завершил трансляцию.\nДлительность: <b>{duration}</b>\nПиковый онлайн: <b>{peak_viewers}</b>"
            }
        }

        config_file = get_streamer_file(name)
        if config_file.exists():
            return JSONResponse({"error": "Файл настроек этого канала уже существует. Проверьте конфигурацию."}, status_code=409)

        save_json(config_file, streamer)
        try:
            existing.append({"name": streamer["name"], "preview": True, "channels": [], "messages": streamer["messages"]})
            save_json(STREAMERS_FILE, existing)
        except Exception:
            config_file.unlink(missing_ok=True)
            raise

        return {"ok": True, "streamer": {"name": streamer["name"]}, "twitch": preview}
    except LookupError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        print("[ADMIN ADD STREAMER ERROR]", exc)
        return JSONResponse({"error": "Не удалось добавить канал. Проверьте настройки Twitch API и журнал сервера."}, status_code=502)


@router.get("/admin/api/twitch/{name}")
async def admin_twitch_preview(name: str, request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if not can_edit(user, name):
        return JSONResponse({"error": "Нет доступа к этому стримеру"}, status_code=403)
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,50}", name):
        return JSONResponse({"error": "Некорректный Twitch-логин"}, status_code=400)
    try:
        return await run_in_threadpool(get_live_preview, name)
    except LookupError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except Exception as exc:
        print("[ADMIN TWITCH PREVIEW ERROR]", name, exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

@router.get("/admin/api/streamer/{name}")
async def admin_get_streamer(name:str,request:Request):
    user=require_user(request)
    if not user: return JSONResponse({"error":"Требуется вход"},status_code=401)
    if not can_edit(user,name): return JSONResponse({"error":"Нет доступа к этому стримеру"},status_code=403)
    data=load_streamer(name)
    if not data: return JSONResponse({"error":"Стример не найден"},status_code=404)
    return data
@router.put("/admin/api/streamer/{name}")
async def admin_update_streamer(name:str,request:Request):
    user=require_user(request)
    if not user: return JSONResponse({"error":"Требуется вход"},status_code=401)
    if not can_edit(user,name): return JSONResponse({"error":"Нет доступа к этому стримеру"},status_code=403)
    try:
        data=await request.json()
        if not isinstance(data,dict): raise ValueError("Ожидается объект")
        original=load_streamer(name)
        if not original: return JSONResponse({"error":"Стример не найден"},status_code=404)
        data["name"] = original["name"]
        if user.get("role") != "admin":
            owner_id = original.get("tg_id")
            if owner_id in (None, ""):
                master = next((item for item in load_streamers()
                               if str(item.get("name", "")).lower() == name.lower()), None)
                owner_id = master.get("tg_id") if master else None
            data["tg_id"] = owner_id
        save_streamer(data); return {"ok":True}
    except (ValueError,TypeError) as exc:
        return JSONResponse({"ok":False,"error":str(exc)},status_code=400)


# Twitch bot-account OAuth (Authorization Code Grant).
from twitch.oauth import begin_oauth, complete_oauth, oauth_connection_status, disconnect_oauth

@router.get("/admin/api/twitch/oauth/status")
async def admin_twitch_oauth_status(request: Request):
    user = require_user(request)
    if not user: return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin": return JSONResponse({"error": "Только администратор"}, status_code=403)
    return oauth_connection_status()

@router.post("/admin/api/twitch/oauth/start")
async def admin_twitch_oauth_start(request: Request):
    user = require_user(request)
    if not user: return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin": return JSONResponse({"error": "Только администратор"}, status_code=403)
    try:
        return {"authorization_url": begin_oauth(user["username"])}
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

@router.get("/admin/api/twitch/oauth/callback")
async def admin_twitch_oauth_callback(request: Request):
    user = require_user(request)
    if not user or user.get("role") != "admin":
        return JSONResponse({"error": "OAuth callback должен быть открыт в той же авторизованной сессии администратора."}, status_code=403)
    error = request.query_params.get("error")
    if error:
        return JSONResponse({"error": "Twitch не выдал разрешение: " + error}, status_code=400)
    try:
        result = complete_oauth(
            code=request.query_params.get("code", ""),
            state=request.query_params.get("state", ""),
            username=user["username"],
        )
        return JSONResponse({"ok": True, "message": f"Аккаунт @{result['login']} подключён. Перезапустите сервер Pelican, чтобы чат-бот применил токен."})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

@router.post("/admin/api/twitch/oauth/disconnect")
async def admin_twitch_oauth_disconnect(request: Request):
    user = require_user(request)
    if not user: return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin": return JSONResponse({"error": "Только администратор"}, status_code=403)
    disconnect_oauth()
    return {"ok": True}

@router.get("/admin/api/settings/integrations")
async def admin_get_integration_settings(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)
    return {"configured": integration_status()}

@router.put("/admin/api/settings/integrations")
async def admin_update_integration_settings(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("Ожидается JSON-объект")
        values = data.get("values", {})
        clear = data.get("clear", [])
        if not isinstance(values, dict) or not isinstance(clear, list):
            raise ValueError("Некорректный формат настроек")
        allowed = {"telegram_token", "twitch_client_id", "twitch_client_secret", "twitch_bot_nick", "twitch_bot_id", "twitch_oauth", "discord_token", "lolka_token", "discord_channel_id", "lolka_channel_id"}
        if any(key not in allowed for key in values) or any(key not in allowed for key in clear):
            raise ValueError("Неизвестный параметр")
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError("Значения должны быть строками")
        saved = save_integration_settings(values, clear)
        return {"ok": True, "configured": {key: bool(saved.get(key) or os.getenv(env_name)) for key, env_name in {
            "telegram_token": "TELEGRAM_TOKEN", "twitch_client_id": "TWITCH_CLIENT_ID",
            "twitch_client_secret": "TWITCH_CLIENT_SECRET", "twitch_bot_nick": "TWITCH_BOT_NICK",
            "twitch_bot_id": "TWITCH_BOT_ID", "twitch_oauth": "TWITCH_OAUTH", "discord_token": "DISCORD_BOT_TOKEN", "lolka_token": "LOLKA_BOT_TOKEN",
            "discord_channel_id": "DISCORD_CHANNEL_ID", "lolka_channel_id": "LOLKA_CHANNEL_ID"
        }.items()}, "restart_required": True}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

@router.post("/api/applications")
async def submit_application(request: Request):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("Некорректная заявка")
        twitch_login = str(data.get("twitch_login", "")).strip()
        contact = str(data.get("contact", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{1,50}", twitch_login):
            raise ValueError("Укажите корректный Twitch-логин")
        if not contact or len(contact) > 160:
            raise ValueError("Укажите контакт для обратной связи")
        platform = str(data.get("platform", "telegram"))
        if platform not in {"telegram", "discord", "lolka", "all"}:
            raise ValueError("Неизвестная платформа")
        items = load_json(APPLICATIONS_FILE)
        if not isinstance(items, list):
            items = []
        item = {"id": uuid.uuid4().hex[:12], "created_at": datetime.now(timezone.utc).isoformat(),
                "twitch_login": twitch_login, "contact": contact, "platform": platform,
                "channel": str(data.get("channel", "")).strip()[:200],
                "message": str(data.get("message", "")).strip()[:1000], "status": "new"}
        items.append(item)
        save_json(APPLICATIONS_FILE, items)
        return {"ok": True, "id": item["id"]}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

@router.get("/admin/api/applications")
async def admin_applications(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)
    items = load_json(APPLICATIONS_FILE)
    return items if isinstance(items, list) else []

@router.post("/admin/api/applications/{application_id}/status")
async def admin_application_status(application_id: str, request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)
    try:
        data = await request.json()
        status = str(data.get("status", ""))
        if status not in {"new", "reviewing", "accepted", "rejected"}:
            raise ValueError("Недопустимый статус")
        items = load_json(APPLICATIONS_FILE)
        if not isinstance(items, list):
            items = []
        target = next((x for x in items if x.get("id") == application_id), None)
        if target is None:
            return JSONResponse({"error": "Заявка не найдена"}, status_code=404)
        target["status"] = status
        save_json(APPLICATIONS_FILE, items)
        return {"ok": True}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

@router.get("/admin/api/users")
async def admin_list_users(request:Request):
    user=require_user(request)
    if not user: return JSONResponse({"error":"Требуется вход"},status_code=401)
    if user.get("role")!="admin": return JSONResponse({"error":"Только администратор"},status_code=403)
    return [{"username":x.get("username"),"role":x.get("role"),"streamers":x.get("streamers",[]),"enabled":x.get("enabled",True)} for x in load_users()]
@router.post("/admin/api/users")
async def admin_save_user(request:Request):
    actor=require_user(request)
    if not actor: return JSONResponse({"error":"Требуется вход"},status_code=401)
    if actor.get("role")!="admin": return JSONResponse({"error":"Только администратор"},status_code=403)
    try:
        data=await request.json(); username=str(data.get("username","")).strip(); role=str(data.get("role","user"))
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,40}",username): raise ValueError("Логин: 3–40 символов, латиница, цифры, . _ -")
        if role not in ("admin","user"): raise ValueError("Недопустимая роль")
        users=load_users(); target=next((x for x in users if x.get("username")==username),None)
        if not target: target={"username":username,"enabled":True}; users.append(target)
        target["role"]=role; target["streamers"]=sorted({str(x).lower() for x in data.get("streamers",[])})
        target["enabled"]=bool(data.get("enabled",True)); password=str(data.get("password",""))
        if password:
            if len(password)<10: raise ValueError("Пароль должен быть не короче 10 символов")
            target.pop("password_hash", None); target["password"]=password
        elif not target.get("password") and not target.get("password_hash"): raise ValueError("Для нового пользователя укажите пароль")
        save_users(users); return {"ok":True}
    except (ValueError,TypeError) as exc:
        return JSONResponse({"ok":False,"error":str(exc)},status_code=400)
@router.get("/preview/{name}")
async def preview(name: str, request: Request):
    user = require_user(request)
    if user:
        allowed = can_edit(user, name)
    else:
        allowed = telegram_owns_streamer(request, name) is not None
    if not allowed:
        return JSONResponse({"error": "Нет доступа к этому стримеру"}, status_code=403)
    streamer = load_streamer(name)
    if not streamer:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        twitch = get_streamer_status(name) or {}
    except Exception as exc:
        print("[WEBAPP TWITCH ERROR]", exc)
        twitch = {}
    return {"name": streamer.get("name", name), "url": f"https://twitch.tv/{name}",
            "title": twitch.get("title", ""), "game": twitch.get("game_name", ""),
            "viewer_count": twitch.get("viewer_count", 0), "started_at": twitch.get("started_at", ""),
            "thumbnail_url": twitch.get("thumbnail_url", ""), "offline": twitch.get("offline", True),
            "old_title": streamer.get("old_title", ""), "old_game": streamer.get("old_game", ""),
            "duration": streamer.get("duration", "0"), "peak_viewers": streamer.get("peak_viewers", 0)}
# Telegram Mini App endpoints require a valid Telegram-signed initData value.
@router.get("/twitch", include_in_schema=False)
@router.get("/twitch/", include_in_schema=False)
async def twitch_webapp_page(): return FileResponse(TWITCH_WEBAPP_HTML)

@router.get("/streamers")
async def streamers(request: Request):
    telegram_id = telegram_webapp_user_id(request)
    if telegram_id is None:
        return JSONResponse({"error": "Требуется авторизация Telegram"}, status_code=401)
    owned = []
    for item in load_streamers():
        if not item.get("name"):
            continue
        try:
            is_owner = int(item.get("tg_id", 0)) == telegram_id
        except (TypeError, ValueError):
            is_owner = False
        if is_owner:
            owned.append({"name": item["name"], "file": get_streamer_file(item["name"]).exists()})
    return owned

@router.get("/streamer/{name}")
async def get_streamer(name: str, request: Request):
    data = telegram_owns_streamer(request, name)
    if data is None:
        return JSONResponse({"error": "Нет доступа к этому стримеру"}, status_code=403)
    return data

@router.post("/streamer/{name}")
async def update_streamer(name: str, request: Request):
    original = telegram_owns_streamer(request, name)
    if original is None:
        return JSONResponse({"ok": False, "error": "Нет доступа к этому стримеру"}, status_code=403)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            return JSONResponse({"ok": False, "error": "JSON должен быть объектом"}, status_code=400)
        updated = dict(original)
        incoming_messages = data.get("messages")
        if isinstance(incoming_messages, dict):
            messages = dict(original.get("messages", {}))
            for key in ("start", "title_change", "game_change", "end"):
                value = incoming_messages.get(key)
                if isinstance(value, str):
                    messages[key] = value[:10000]
            updated["messages"] = messages
        if isinstance(data.get("preview"), bool):
            updated["preview"] = data["preview"]
        incoming_channels = data.get("channels")
        if isinstance(incoming_channels, list):
            requested = {}
            for channel in incoming_channels:
                if isinstance(channel, dict):
                    requested.setdefault(str(channel.get("chat_id", "")), []).append(channel)
            merged_channels = []
            for channel in original.get("channels", []):
                if not isinstance(channel, dict):
                    continue
                saved_channel = dict(channel)
                candidates = requested.get(str(channel.get("chat_id", "")), [])
                candidate = candidates.pop(0) if candidates else {}
                for field in ("notify_start", "notify_title_change", "notify_game_change", "notify_end"):
                    if isinstance(candidate.get(field), bool):
                        saved_channel[field] = candidate[field]
                merged_channels.append(saved_channel)
            updated["channels"] = merged_channels
        # name, tg_id, channel IDs and every other protected field come from server data.
        updated["name"] = original["name"]
        updated["tg_id"] = original.get("tg_id")
        save_streamer(updated)
        return {"ok": True, "file": f"{name}.json"}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


# ============================================================
# TWITCH CHAT COMMAND MANAGEMENT
# ============================================================
from paths import TWITCH_CHAT_COMMANDS_DIR, ADMIN_DATA_DIR

USER_CHAT_COMMANDS_FILE = ADMIN_DATA_DIR / "user_chat_commands.json"
GLOBAL_CHAT_COMMANDS_FILE = TWITCH_CHAT_COMMANDS_DIR / "global_commands.json"

def _read_command_file(path):
    value = load_json(path)
    return value if isinstance(value, dict) else {}

def _valid_command_map(value):
    if not isinstance(value, list):
        raise ValueError("Ожидается список команд")
    if len(value) > 100:
        raise ValueError("Можно создать не более 100 команд")
    result = {}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Некорректная команда")
        name = str(item.get("name", "")).strip().lower()
        text = str(item.get("text", "")).strip()
        if not re.fullmatch(r"![a-z0-9_]{1,24}", name):
            raise ValueError("Имя команды должно начинаться с ! и содержать латиницу, цифры или _ (до 25 символов)")
        if not text:
            raise ValueError(f"У команды {name} пустой ответ")
        if len(text) > 500:
            raise ValueError(f"Ответ команды {name} превышает 500 символов")
        if name in result:
            raise ValueError(f"Команда {name} указана несколько раз")
        result[name] = {"text": text}
    return result

@router.get("/admin/api/chat-commands/all")
async def admin_get_all_chat_commands(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)

    global_commands = _read_command_file(GLOBAL_CHAT_COMMANDS_FILE)
    user_commands = _read_command_file(USER_CHAT_COMMANDS_FILE)
    global_auto = _read_command_file(GLOBAL_CHAT_AUTOMATIONS_FILE)
    user_auto = _read_command_file(USER_CHAT_AUTOMATIONS_FILE)

    def command_list(commands):
        if not isinstance(commands, dict):
            return []
        return [{"name": key, "text": value if isinstance(value, str) else value.get("text", "")}
                for key, value in sorted(commands.items()) if isinstance(value, (str, dict))]

    groups = [{
        "key": "global",
        "title": "Глобальные команды",
        "kind": "global",
        "commands": command_list(global_commands),
        "automations": global_auto.get("items", []) if isinstance(global_auto.get("items", []), list) else []
    }]
    for account in sorted(load_users(), key=lambda item: str(item.get("username", "")).lower()):
        username = str(account.get("username", "")).strip()
        if not username or account.get("role") == "admin":
            continue
        commands = user_commands.get(username, {})
        automations = user_auto.get(username, [])
        groups.append({
            "key": username,
            "title": f"Пользователь: {username}",
            "kind": "user",
            "commands": command_list(commands),
            "automations": automations if isinstance(automations, list) else []
        })
    return {"groups": groups}


@router.put("/admin/api/chat-commands/users/{username}")
async def admin_put_user_chat_commands(username: str, request: Request):
    actor = require_user(request)
    if not actor:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if actor.get("role") != "admin":
        return JSONResponse({"error": "Только администратор"}, status_code=403)
    accounts = load_users()
    target = next((item for item in accounts
                   if str(item.get("username", "")).lower() == username.lower()
                   and item.get("role") != "admin"), None)
    if target is None:
        return JSONResponse({"error": "Пользователь не найден"}, status_code=404)
    try:
        payload = await request.json()
        commands = _valid_command_map(payload.get("commands") if isinstance(payload, dict) else None)
        all_users = _read_command_file(USER_CHAT_COMMANDS_FILE)
        all_users[target["username"]] = commands
        save_json(USER_CHAT_COMMANDS_FILE, all_users)
        return {"ok": True, "username": target["username"], "count": len(commands)}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.get("/admin/api/chat-commands")
async def admin_get_chat_commands(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") == "admin":
        commands = _read_command_file(GLOBAL_CHAT_COMMANDS_FILE)
        scope = "global"
    else:
        all_users = _read_command_file(USER_CHAT_COMMANDS_FILE)
        commands = all_users.get(user["username"], {})
        if not isinstance(commands, dict):
            commands = {}
        scope = "user"
    return {"scope": scope, "commands": [{"name": key, "text": value if isinstance(value, str) else value.get("text", "")}
            for key, value in sorted(commands.items()) if isinstance(value, (str, dict))]}

@router.put("/admin/api/chat-commands")
async def admin_put_chat_commands(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    try:
        payload = await request.json()
        commands = _valid_command_map(payload.get("commands") if isinstance(payload, dict) else None)
        if user.get("role") == "admin":
            save_json(GLOBAL_CHAT_COMMANDS_FILE, commands)
            scope = "global"
        else:
            all_users = _read_command_file(USER_CHAT_COMMANDS_FILE)
            all_users[user["username"]] = commands
            save_json(USER_CHAT_COMMANDS_FILE, all_users)
            scope = "user"
        return {"ok": True, "scope": scope, "count": len(commands)}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.get("/commands", include_in_schema=False)
@router.get("/commands/", include_in_schema=False)
async def chat_commands_page():
    return FileResponse(TEMPLATES_DIR / "commands.html")

# Timer and Twitch follow-event automations are stored separately from chat commands.
USER_CHAT_AUTOMATIONS_FILE = ADMIN_DATA_DIR / "user_chat_automations.json"
GLOBAL_CHAT_AUTOMATIONS_FILE = TWITCH_CHAT_COMMANDS_DIR / "global_automations.json"

def _valid_automations(value):
    if not isinstance(value, list):
        raise ValueError("Ожидается список автоматизаций")
    if len(value) > 100:
        raise ValueError("Можно создать не более 100 автоматизаций")
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Некорректная автоматизация")
        kind = str(item.get("type", "")).strip().lower()
        if kind not in {"timer", "follow"}:
            raise ValueError("Тип должен быть timer или follow")
        message = str(item.get("message", "")).strip()
        if not message or len(message) > 500:
            raise ValueError("Текст сообщения должен содержать от 1 до 500 символов")
        identifier = str(item.get("id", "")).strip() or uuid.uuid4().hex[:12]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", identifier) or identifier in seen:
            raise ValueError("Некорректный или повторяющийся ID автоматизации")
        seen.add(identifier)
        entry = {"id": identifier, "type": kind, "message": message,
                 "enabled": bool(item.get("enabled", True))}
        if kind == "timer":
            try:
                interval = int(item.get("interval_minutes", 60))
            except (TypeError, ValueError):
                raise ValueError("Интервал должен быть числом минут")
            if interval < 5 or interval > 1440:
                raise ValueError("Интервал таймера: от 5 до 1440 минут")
            entry["interval_minutes"] = interval
        result.append(entry)
    return result

@router.get("/admin/api/chat-automations")
async def admin_get_chat_automations(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    if user.get("role") == "admin":
        stored = _read_command_file(GLOBAL_CHAT_AUTOMATIONS_FILE)
        items = stored.get("items", [])
        scope = "global"
    else:
        stored = _read_command_file(USER_CHAT_AUTOMATIONS_FILE)
        items = stored.get(user["username"], [])
        scope = "user"
    return {"scope": scope, "automations": items if isinstance(items, list) else []}

@router.put("/admin/api/chat-automations")
async def admin_put_chat_automations(request: Request):
    user = require_user(request)
    if not user:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    try:
        payload = await request.json()
        items = _valid_automations(payload.get("automations") if isinstance(payload, dict) else None)
        if user.get("role") == "admin":
            save_json(GLOBAL_CHAT_AUTOMATIONS_FILE, {"items": items})
            scope = "global"
        else:
            stored = _read_command_file(USER_CHAT_AUTOMATIONS_FILE)
            stored[user["username"]] = items
            save_json(USER_CHAT_AUTOMATIONS_FILE, stored)
            scope = "user"
        return {"ok": True, "scope": scope, "count": len(items)}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


# ============================================================
# OBS HUD — per-account banner builder
# ============================================================
OBS_HUD_FILE = DATA_DIR / "obs_hud" / "banner_settings.json"

def _read_obs_hud():
    value = load_json(OBS_HUD_FILE)
    return value if isinstance(value, dict) else {"global": [], "users": {}}

def _obs_hud_target(actor, owner=None):
    if actor.get("role") != "admin":
        if owner not in (None, "", actor["username"]):
            return None, JSONResponse({"error": "Нет доступа к настройкам другого пользователя"}, status_code=403)
        return ("user", actor["username"]), None
    if owner in (None, "", "global"):
        return ("global", "global"), None
    target = next((item for item in load_users()
                   if str(item.get("username", "")).lower() == str(owner).lower()
                   and item.get("role") != "admin"), None)
    if target is None:
        return None, JSONResponse({"error": "Пользователь не найден"}, status_code=404)
    return ("user", target["username"]), None

def _obs_hud_get_items(data, target):
    kind, key = target
    if kind == "global":
        items = data.get("global", [])
    else:
        users = data.get("users", {})
        items = users.get(key, []) if isinstance(users, dict) else []
    return items if isinstance(items, list) else []

def _obs_hud_valid(payload):
    if not isinstance(payload, dict):
        raise ValueError("Ожидается объект настроек")
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) or len(raw_groups) > 15:
        raise ValueError("Можно создать не более 15 групп")
    groups = []
    for group in raw_groups:
        if not isinstance(group, dict):
            raise ValueError("Некорректная группа")
        name = str(group.get("name", "Группа")).strip()[:80] or "Группа"
        try: gap = int(group.get("gap_seconds", 0))
        except (TypeError, ValueError): raise ValueError("Пауза группы должна быть числом секунд")
        if not 0 <= gap <= 3600: raise ValueError("Пауза группы: от 0 до 3600 секунд")
        raw_banners = group.get("banners", [])
        if not isinstance(raw_banners, list) or len(raw_banners) > 15:
            raise ValueError("В каждой группе можно создать не более 15 баннеров")
        banners = []
        for banner in raw_banners:
            if not isinstance(banner, dict): raise ValueError("Некорректный баннер")
            try: duration = int(banner.get("duration_seconds", 5))
            except (TypeError, ValueError): raise ValueError("Время показа должно быть числом секунд")
            if not 1 <= duration <= 3600: raise ValueError("Время показа: от 1 до 3600 секунд")
            bg = str(banner.get("background", "#2563eb")).strip()
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", bg): raise ValueError("Цвет фона должен быть HEX")
            try: border_radius = int(banner.get("border_radius", 0))
            except (TypeError, ValueError): raise ValueError("Скругление углов должно быть числом")
            border_radius = max(0, min(100, border_radius))
            try:
                width = int(banner.get("width", 600))
                height = int(banner.get("height", 150))
            except (TypeError, ValueError):
                raise ValueError("Ширина и высота баннера должны быть числами")
            width = max(100, min(1920, width))
            height = max(80, min(1080, height))
            elements = banner.get("elements", [])
            if not isinstance(elements, list) or len(elements) > 20: raise ValueError("До 20 элементов в одном баннере")
            clean = []
            for element in elements:
                if not isinstance(element, dict): raise ValueError("Некорректный элемент")
                kind = str(element.get("type", "text")).lower()
                if kind not in {"text", "image", "icon", "qr", "divider"}: raise ValueError("Неизвестный тип элемента")
                value = str(element.get("value", "")).strip()
                if len(value) > (2800000 if kind == "image" else 10000): raise ValueError("Содержимое элемента слишком большое")
                color = str(element.get("color", "#ffffff"))
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", color): raise ValueError("Цвет элемента должен быть HEX")
                size = max(1, min(40, int(element.get("size", 4)))) if kind == "divider" else max(12, min(160, int(element.get("size", 32))))
                if kind == "text": value = value[:1000]
                elif kind == "image" and value:
                    if value.startswith("data:image/svg+xml;base64,"):
                        try:
                            svg = base64.b64decode(value.split(",", 1)[1], validate=True).decode("utf-8")
                        except Exception:
                            raise ValueError("Некорректный SVG")
                        if len(svg) > 75000 or re.search(r"<\\s*(script|foreignObject)|\\bon[a-z]+\\s*=|javascript:|<!ENTITY|<!DOCTYPE", svg, re.I):
                            raise ValueError("SVG содержит небезопасные конструкции или слишком велик")
                    elif value.startswith("data:image/gif;base64,"):
                        try:
                            gif = base64.b64decode(value.split(",", 1)[1], validate=True)
                        except Exception:
                            raise ValueError("Некорректный GIF")
                        if len(gif) > 2000000 or not gif.startswith((b"GIF87a", b"GIF89a")):
                            raise ValueError("GIF должен быть корректным и не больше 2 МБ")
                    elif not re.match(r"^https?://", value, re.I):
                        raise ValueError("Изображение должно быть URL, GIF или безопасным SVG")
                elif kind == "icon" and value and not re.fullmatch(r"(?:fa-solid|fa-regular|fa-brands|fas|far|fab) fa-[a-z0-9-]{1,60}", value):
                    raise ValueError("Пример класса иконки: fa-brands fa-vk")
                elif kind == "qr" and value and not re.match(r"^(https?://|tg://)", value, re.I):
                    raise ValueError("QR-код должен содержать http(s) или tg:// ссылку")
                item = {"type": kind, "value": value, "color": color, "size": size}
                if kind == "text":
                    font_family = str(element.get("font_family", "Arial")).strip()
                    if font_family not in {"Arial", "Inter", "Roboto", "Verdana", "Georgia", "serif", "sans-serif", "monospace"}:
                        raise ValueError("Недопустимый шрифт текста")
                    text_align = str(element.get("align", "center")).lower()
                    if text_align not in {"left", "center", "right"}:
                        raise ValueError("Выравнивание текста: слева, по центру или справа")
                    item["font_family"] = font_family
                    item["align"] = text_align
                if kind == "divider":
                    try: height = int(element.get("height", 80))
                    except (TypeError, ValueError): raise ValueError("Высота разделителя должна быть числом")
                    item["height"] = max(20, min(500, height))
                clean.append(item)
            banners.append({"name": str(banner.get("name", "Баннер"))[:80],
                            "duration_seconds": duration, "background": bg,
                            "border_radius": border_radius, "width": width,
                            "height": height, "elements": clean})
        groups.append({"name": name, "gap_seconds": gap, "banners": banners})
    return {"groups": groups}

@router.get("/obs-hud", include_in_schema=False)
@router.get("/obs-hud/", include_in_schema=False)
async def obs_hud_page():
    return FileResponse(TEMPLATES_DIR / "obs_hud.html")

@router.get("/obs-hud/banner", include_in_schema=False)
@router.get("/obs-hud/banner/", include_in_schema=False)
async def obs_hud_banner_page():
    return FileResponse(TEMPLATES_DIR / "obs_banner.html")

@router.get("/admin/api/obs-hud/overview")
async def obs_hud_overview(request: Request):
    actor = require_user(request)
    if not actor:
        return JSONResponse({"error": "Требуется вход"}, status_code=401)
    data = _read_obs_hud()
    def banner_count(settings):
        return sum(len(group.get("banners", [])) for group in settings.get("groups", [])
                   if isinstance(group, dict)) if isinstance(settings, dict) else 0
    if actor.get("role") != "admin":
        settings = data.get("user_settings", {}).get(actor["username"], {})
        return {"scope": "user", "groups": [{"kind": "user", "key": actor["username"],
                "title": "Мои настройки", "banner_count": banner_count(settings)}]}
    global_settings = data.get("global_settings", {})
    groups = [{"kind": "global", "key": "global", "title": "Глобальные настройки",
               "banner_count": banner_count(global_settings)}]
    for account in sorted(load_users(), key=lambda item: str(item.get("username", "")).lower()):
        username = str(account.get("username", "")).strip()
        if not username or account.get("role") == "admin":
            continue
        settings = data.get("user_settings", {}).get(username, {})
        groups.append({"kind": "user", "key": username, "title": f"Пользователь: {username}",
                       "banner_count": banner_count(settings)})
    return {"scope": "global", "groups": groups}

@router.get("/admin/api/obs-hud/banner")
async def obs_hud_get_banner(request: Request, owner: str | None = None):
    actor = require_user(request)
    if not actor: return JSONResponse({"error": "Требуется вход"}, status_code=401)
    target, error = _obs_hud_target(actor, owner)
    if error: return error
    data = _read_obs_hud()
    kind, key = target
    settings = data.get("global_settings", {}) if kind == "global" else data.get("user_settings", {}).get(key, {})
    return {"scope": kind, "owner": key, "groups": settings.get("groups", []) if isinstance(settings, dict) else []}

@router.put("/admin/api/obs-hud/banner")
async def obs_hud_put_banner(request: Request, owner: str | None = None):
    actor = require_user(request)
    if not actor: return JSONResponse({"error": "Требуется вход"}, status_code=401)
    target, error = _obs_hud_target(actor, owner)
    if error: return error
    try:
        settings = _obs_hud_valid(await request.json())
        data = _read_obs_hud()
        kind, key = target
        if kind == "global":
            data["global_settings"] = settings
        else:
            user_settings = data.get("user_settings", {})
            if not isinstance(user_settings, dict): user_settings = {}
            user_settings[key] = settings
            data["user_settings"] = user_settings
        save_json(OBS_HUD_FILE, data)
        return {"ok": True, "scope": kind, "owner": key,
                "count": sum(len(group["banners"]) for group in settings["groups"])}
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.get("/obs-hud/banner/view", include_in_schema=False)
async def obs_hud_banner_view_page():
    return FileResponse(TEMPLATES_DIR / "obs_banner_view.html")

@router.get("/obs-hud/banner/config", include_in_schema=False)
async def obs_hud_banner_public_config(owner: str):
    data = _read_obs_hud()
    if owner == "global":
        settings = data.get("global_settings", {})
        key = "global"
    else:
        account = next((item for item in load_users()
                        if str(item.get("username", "")).lower() == owner.lower()
                        and item.get("role") != "admin"), None)
        if account is None: return JSONResponse({"error": "Профиль не найден"}, status_code=404)
        key = account["username"]
        settings = data.get("user_settings", {}).get(key, {})
    return {"owner": key, "groups": settings.get("groups", []) if isinstance(settings, dict) else []}

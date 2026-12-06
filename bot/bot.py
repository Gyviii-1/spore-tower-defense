# -*- coding: utf-8 -*-
"""Telegram-бот игры Tower Defense: таблица лидеров, роли и личный рекорд.

Работает в двух режимах:
  * локально:  python bot.py              (токен и ключ из config.py/service-account.json)
  * в облаке (GitHub Actions): всё берётся из переменных окружения

Роли хранятся в Firestore (коллекция "users"). Запись идёт через сервисный
аккаунт (Firebase Admin), поэтому правила Firestore клиентам писать запрещают.
"""

import base64
import html as _html
import json
import os
import random
import re
import time

import requests
import urllib3.util.connection as urllib_conn

# Отключаем IPv6 для urllib3/requests на системах с отключённым IPv6 в ядре (предотвращает [Errno 99])
urllib_conn.HAS_IPV6 = False

BOT_USERNAME = "SporeTDBot"

try:
    import firebase_admin
    from firebase_admin import credentials, firestore

    FIREBASE_ADMIN_AVAILABLE = True
except ImportError:
    firebase_admin = None
    firestore = None
    FIREBASE_ADMIN_AVAILABLE = False


def _server_timestamp():
    return firestore.SERVER_TIMESTAMP if firestore is not None else int(time.time())

BOT_TOKEN = os.environ.get("BOT_TOKEN")
CREATOR_ID = os.environ.get("CREATOR_ID") or "1802519292"
CREATOR_USERNAME = os.environ.get("CREATOR_USERNAME") or "gyviii"
PROJECT_ID = "telegram-tower-defense"
API_KEY = "AIzaSyDSIr6tflEu5cYQNXexM0co5hqkDXMVd8Y"
SA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "service-account.json")
SA_B64 = os.environ.get("FIREBASE_SERVICE_ACCOUNT")

# Локальный config.py (не попадает в Git) может переопределить настройки.
try:
    import config

    BOT_TOKEN = BOT_TOKEN or getattr(config, "BOT_TOKEN", None)
    CREATOR_ID = CREATOR_ID or getattr(config, "CREATOR_ID", None)
    CREATOR_USERNAME = getattr(config, "CREATOR_USERNAME", CREATOR_USERNAME)
    PROJECT_ID = getattr(config, "PROJECT_ID", PROJECT_ID)
    API_KEY = getattr(config, "API_KEY", API_KEY)
except ImportError:
    pass

def is_creator_user(user_id, username=None):
    """Проверяет, является ли пользователь создателем по ID или @username."""
    if user_id and str(user_id) == str(CREATOR_ID):
        return True
    if username and str(username).lower().lstrip('@') == str(CREATOR_USERNAME).lower().lstrip('@'):
        return True
    return False

if not BOT_TOKEN:
    raise SystemExit("Не задан BOT_TOKEN (переменная окружения BOT_TOKEN или config.py).")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
FIRESTORE_URL = (
    f"https://firestore.googleapis.com/v1/projects/{PROJECT_ID}"
    f"/databases/(default)/documents/leaderboard?key={API_KEY}"
)

TOP_BUTTON = "🏆 Топ-10"
ME_BUTTON = "📊 Мой рекорд"
SETTINGS_BUTTON = "⚙ Настройки"
HELP_BUTTON = "❓ Помощь"
UNITY_BUTTON = "🧪 Тест (Vercel)"
GAME_URL = "https://170-168-76-97.sslip.io/unity/"
UNITY_URL = "https://telegram-tower-defense-git-beta-gyviii.vercel.app/unity/"
BETA_URL = "https://telegram-tower-defense-git-beta-gyviii.vercel.app/unity/"
MENU_KEYBOARD = {
    "keyboard": [
        [{"text": TOP_BUTTON}, {"text": ME_BUTTON}],
        [{"text": SETTINGS_BUTTON}, {"text": HELP_BUTTON}],
    ],
    "resize_keyboard": True,
}
CURRENT_KEYBOARD = MENU_KEYBOARD


def menu_keyboard(role):
    """Клавиатура внизу. Создателю/тестерам добавляем кнопку тестовой версии."""
    rows = [
        [{"text": TOP_BUTTON}, {"text": ME_BUTTON}],
        [{"text": SETTINGS_BUTTON}, {"text": HELP_BUTTON}],
    ]
    if role in ("creator", "tester"):
        rows.append([
            {"text": UNITY_BUTTON, "web_app": {"url": UNITY_URL}},
        ])
    return {"keyboard": rows, "resize_keyboard": True}

TOP_LIMIT = 10
PAGE_SIZE = 10
ROLE_LABELS = {"creator": "создатель", "tester": "тестер", "vip": "VIP", "player": ""}

# Состояние диалогов с создателем (по chat_id).
search_pending = {}
search_query = {}

# --------------------------- Firebase Admin ---------------------------
db = None


def init_firebase():
    """Подключаем Firebase Admin (сервисный аккаунт) — для чтения и записи ролей."""
    global db, _MOD_DATA_CACHE, _MOD_DATA_CACHE_TIME, _MOD_DATA_FROM_DB
    if not FIREBASE_ADMIN_AVAILABLE:
        print("[WARN] firebase-admin не установлен — роли недоступны.")
        return

    try:
        if firebase_admin._apps:
            db = firestore.client()
            _MOD_DATA_CACHE = None
            _MOD_DATA_CACHE_TIME = 0
            _MOD_DATA_FROM_DB = False
            return
    except Exception:
        pass

    try:
        if os.path.exists(SA_PATH):
            cred = credentials.Certificate(SA_PATH)
        elif SA_B64:
            cred = credentials.Certificate(json.loads(base64.b64decode(SA_B64)))
        else:
            print("[WARN] Нет ключа сервисного аккаунта — роли недоступны.")
            return

        firebase_admin.initialize_app(cred)
        db = firestore.client()
        _MOD_DATA_CACHE = None
        _MOD_DATA_CACHE_TIME = 0
        _MOD_DATA_FROM_DB = False
        print("[INFO] Firebase Admin подключён.")
    except Exception as error:
        print("[ERROR] Firebase Admin:", error)


# ----------------------------- Telegram API -----------------------------
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

def _create_http_session():
    sess = requests.Session()
    retries = Retry(total=2, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504], raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retries, pool_connections=5, pool_maxsize=10)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess

SESSION_UPDATES = _create_http_session()
SESSION_API = _create_http_session()

def api(method, **params):
    """Вызов метода Telegram Bot API с пулом и автоматическим переподключением."""
    global SESSION_UPDATES, SESSION_API
    is_get_updates = (method == "getUpdates")
    timeout = 25 if is_get_updates else 12
    max_attempts = 1 if is_get_updates else 3

    last_error = None
    for attempt in range(max_attempts):
        sess = SESSION_UPDATES if is_get_updates else SESSION_API
        try:
            response = sess.post(f"{API}/{method}", json=params, timeout=timeout)
            return response.json()
        except Exception as e:
            last_error = e
            print(f"[API ERROR] {method} (попытка {attempt+1}/{max_attempts}): {e}")
            try:
                if is_get_updates:
                    SESSION_UPDATES.close()
                    SESSION_UPDATES = _create_http_session()
                else:
                    SESSION_API.close()
                    SESSION_API = _create_http_session()
            except Exception:
                pass
            if attempt < max_attempts - 1:
                time.sleep(0.3)
    return {"ok": False, "description": str(last_error)}


def html_escape(value):
    """Безопасное экранирование текста для Telegram parse_mode='HTML'."""
    return _html.escape(str(value if value is not None else ""), quote=False)


def strip_html_tags(text):
    """Убирает HTML-теги как фоллбэк при ошибке парсинга сущностей."""
    cleaned = re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s+[^>]*)?>", "", str(text or ""))
    return _html.unescape(cleaned)


def format_user_display(user_dict, fallback_id=None):
    """Единое каноническое отображаемое имя пользователя."""
    if not isinstance(user_dict, dict):
        return f"ID:{fallback_id}" if fallback_id else "Пользователь"
    uname = user_dict.get("username")
    if uname:
        return f"@{str(uname).lstrip('@')}"
    name = " ".join(filter(None, [user_dict.get("first_name"), user_dict.get("last_name")]))
    if name:
        return name
    uid = user_dict.get("id") or fallback_id
    return f"ID:{uid}" if uid else "Пользователь"


def format_user_link(user_id, display_name=None):
    """Формирует HTML-ссылку или упоминание пользователя для Telegram."""
    name = str(display_name or (f"ID:{user_id}" if user_id else "Пользователь")).strip()
    if name.startswith("@"):
        return f"<b>{html_escape(name)}</b>"
    if user_id and str(user_id).lstrip("-").isdigit():
        return f'<a href="tg://user?id={user_id}">{html_escape(name)}</a>'
    return f"<b>{html_escape(name)}</b>"


def send_message(chat_id, text, markdown=True, keyboard=None, html=False):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": keyboard if keyboard is not None else CURRENT_KEYBOARD,
    }
    if html:
        payload["parse_mode"] = "HTML"
    elif markdown:
        payload["parse_mode"] = "Markdown"
    res = api("sendMessage", **payload)
    if not res.get("ok"):
        desc = res.get("description", "").lower()
        if "can't parse entities" in desc:
            payload.pop("parse_mode", None)
            if html:
                payload["text"] = strip_html_tags(text)
            res = api("sendMessage", **payload)
    return res


# ------------------------------- Роли -------------------------------
def user_nick(message):
    """Ник игрока из профиля Telegram."""
    user = message.get("from", {})
    if user.get("username"):
        return "@" + user["username"]
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
    return name or "Игрок"


def ensure_user(user_id, nick, username):
    """Заводим/обновляем пользователя. Роль по умолчанию — player."""
    if db is None:
        return
    try:
        ref = db.collection("users").document(str(user_id))
        snapshot = ref.get()
        is_creator = str(user_id) == str(CREATOR_ID)

        if not snapshot.exists:
            data = {
                "nick": nick,
                "role": "creator" if is_creator else "player",
                "updatedAt": _server_timestamp(),
            }
            if username:
                data["username"] = username.lower()
            ref.set(data)
        else:
            update = {"nick": nick, "updatedAt": _server_timestamp()}
            if username:
                update["username"] = username.lower()
            if is_creator:
                update["role"] = "creator"
            ref.set(update, merge=True)
    except Exception as error:
        print("[WARN] ensure_user error:", error)


def set_role(user_id, role):
    """Выдать роль пользователю (создаёт документ, если его нет)."""
    if db is None:
        return False
    db.collection("users").document(str(user_id)).set(
        {"role": role, "updatedAt": _server_timestamp()}, merge=True
    )
    return True


def set_ban(user_id, value):
    """Забанить/разбанить пользователя."""
    if db is None:
        return False
    db.collection("users").document(str(user_id)).set(
        {"banned": bool(value), "updatedAt": _server_timestamp()}, merge=True
    )
    return True


def toggle_ban(user_id):
    """Переключает бан. Возвращает новое значение или None."""
    if db is None:
        return None
    ref = db.collection("users").document(str(user_id))
    snap = ref.get()
    current = bool(snap.to_dict().get("banned")) if snap.exists else False
    ref.set({"banned": not current, "updatedAt": _server_timestamp()}, merge=True)
    return not current


def is_username_banned(username):
    """Забанен ли @username (срабатывает даже до первого входа в бота)."""
    if db is None or not username:
        return False
    try:
        return db.collection("banned_usernames").document(username.lstrip("@").lower()).get().exists
    except Exception as error:
        print("Ошибка чтения бан-ников:", error)
        return False


def set_username_ban(username, value):
    """Добавить/убрать @username в список бан-ников."""
    if db is None or not username:
        return False
    ref = db.collection("banned_usernames").document(username.lstrip("@").lower())
    if value:
        ref.set({"banned": True, "updatedAt": _server_timestamp()})
    else:
        ref.delete()
    return True


def resolve_target(target):
    """Находит игрока по @username или числовому ID. Возвращает (doc_id, ошибка)."""
    if db is None:
        return None, "Роли недоступны (нет ключа сервисного аккаунта)."

    target = (target or "").strip()
    if target.startswith("@"):
        target = target[1:]

    if target.isdigit():
        return target, None
    if not target:
        return None, "Не указан пользователь."

    uname_lower = target.lower()
    docs = list(db.collection("users").where("username", "==", uname_lower).limit(1).stream())
    if not docs:
        docs = list(db.collection("users").where("username", "==", target).limit(1).stream())
    if not docs:
        docs = list(db.collection("users").where("username", "==", f"@{uname_lower}").limit(1).stream())
    for document in docs:
        return document.id, None

    return None, (
        "Не нашёл такого пользователя. Пусть он сначала напишет боту /start, "
        "или укажи числовой ID."
    )


def get_user_data(user_id):
    """Данные пользователя из Firestore (роль, скрыт и т.д.)."""
    if db is None:
        return {}
    try:
        snapshot = db.collection("users").document(str(user_id)).get()
        return snapshot.to_dict() if snapshot.exists else {}
    except Exception as error:
        print("[WARN] get_user_data error:", error)
        return {}


def settings_text(user_id):
    hidden = "Да" if get_user_data(user_id).get("hidden") else "Нет"
    return f"⚙ Настройки\n\nСкрыт из списка: {hidden}"


def settings_keyboard(user_id):
    hidden = bool(get_user_data(user_id).get("hidden"))
    label = "Показать в списке" if hidden else "Скрыть из списка"
    return {"inline_keyboard": [[{"text": label, "callback_data": "toggle_hidden"}]]}


def toggle_hidden(user_id):
    """Переключает «скрыт из списка». Возвращает новое значение или None."""
    if db is None:
        return None
    try:
        new_value = not bool(get_user_data(user_id).get("hidden"))
        db.collection("users").document(str(user_id)).set(
            {"hidden": new_value, "updatedAt": _server_timestamp()}, merge=True
        )
        return new_value
    except Exception as error:
        print("[WARN] toggle_hidden error:", error)
        return None


def commands_text(role, is_staff=False):
    """Список доступных команд с учётом роли (только админ-модули Iris для стаффа)."""
    lines = [
        "📖 *Справочник команд*",
        "",
        "🎮 *Игра Spore Tower Defense:*",
        "• Играть — кнопка «Играть» слева внизу",
        "• Топ-10 и личный рекорд — кнопки меню внизу",
        "• /whoami — мой ID и статус в боте",
        "• /settings — настройки профиля",
    ]
    if role in ("creator", "tester"):
        lines.append("• /unity — запуск тестовой Unity-версии")

    if role == "creator" or is_staff:
        lines += [
            "",
            "💡 _Админ-команды в группах работают без знака ! (естественный ввод)_",
            "",
            "🛡 *Модерация чата (в группах):*",
            "• мут [время] [причина] — ограничить участника (ответом или @user)",
            "• размут / -мут / снять мут — снять ограничения",
            "• мутлист — список замученных в чате",
            "• бан [время] [причина] — заблокировать в группе (Админ+)",
            "• разбан / -бан / вернуть [@user / ID] — снять бан (Админ+)",
            "• банлист — список заблокированных в чате (Админ+)",
            "• кик [причина] — выгнать из группы",
            "• варн [причина] — предупреждение (3 варна = мут на 24ч)",
            "• -варн / снять варн — снять 1 варн; анварн — снять все",
            "• варны [@user] — предупреждения; варнлист — список варнов чата",
            "• дел — удалить сообщение; -смс [N / @user] — чистка чата (Админ+)",
            "• пин / открепить — закрепить / открепить сообщение",
            "• закрыть чат / открыть чат — тихий режим (закрыть/открыть тему)",
            "• правила / +правила [текст] / -правила — правила чата",
            "• приветствие / -приветствие — закрепить топик для капчи",
            "• модлог / -модлог — лог действий модерации в тему",
            "• капча [@user] — выдать проверку; тест капча — проверка в ЛС",
            "• id [@user / ответ] — ID пользователя, чата и ветки",
            "• сетка / сетка баны / сетка муты — статус и базы единой сетки чатов",
            "",
            "👑 *Иерархия и управление:*",
            "• состав / кто админ — список администрации чата",
            "• ранг [@user] — ранг, права и варны в чате",
            "• админ @user / снять админ @user — управление админами (Создатель)",
            "• модер @user / снять модер @user — управление модерами (Админ+)",
            "• повысить / понизить / снять @user — изменение должности",
            "*(Время: 30с, 10м, 2ч, 1д, 1н, навсегда; по умолчанию 1 час)*",
        ]
    if role == "creator":
        lines += [
            "",
            "👑 *Только для создателя:*",
            "• вайтлист — белый список разрешённых чатов бота",
            "• +чат [ID] [название] — добавить чат в белый список (в ЛС бота)",
            "• -чат [ID] — удалить чат из белого списка",
            "• сетка / сетка вкл|выкл / +сетка ID / -сетка ID — управление сеткой",
            "• /tester @user или ID — выдать тестер",
            "• /untester @user или ID — забрать тестер",
            "• /vip @user или ID — выдать VIP",
            "• /unvip @user или ID — забрать VIP",
            "• /ban @user или ID — глобальный бан в боте",
            "• /unban @user или ID — снять бан в боте",
            "• /banlist — список забаненных",
            "• /players — список пользователей",
            "Перешли сообщение человека или чата — бот покажет его ID",
        ]
    return "\n".join(lines)


# --------------------------- Таблица лидеров ---------------------------
def firestore_value(value):
    if not value:
        return None
    for key in ("integerValue", "stringValue", "doubleValue", "booleanValue"):
        if key in value:
            return value[key]
    return None


def load_hidden_ids():
    """ID игроков, которые скрылись из списка."""
    if db is None:
        return set()
    try:
        return {document.id for document in db.collection("users").where("hidden", "==", True).stream()}
    except Exception as error:
        print("Ошибка чтения скрытых:", error)
        return set()


def load_banned_ids():
    """ID забаненных игроков."""
    if db is None:
        return set()
    try:
        return {document.id for document in db.collection("users").where("banned", "==", True).stream()}
    except Exception as error:
        print("Ошибка чтения банов:", error)
        return set()


def load_users():
    """Все пользователи для списка/поиска."""
    users = []
    if db is None:
        return users
    try:
        for document in db.collection("users").stream():
            data = document.to_dict() or {}
            users.append({
                "id": document.id,
                "role": data.get("role", "player"),
                "nick": data.get("nick", ""),
                "username": data.get("username"),
                "hidden": bool(data.get("hidden")),
                "banned": bool(data.get("banned")),
            })
    except Exception as error:
        print("Ошибка чтения пользователей:", error)
    users.sort(key=lambda u: u["id"])
    return users


def user_line(user):
    """Строка пользователя: id — роль — ник (+метки)."""
    nick = user.get("nick", "")
    username = user.get("username")
    if username and ("@" + username).lower() != (nick or "").lower():
        nick = f"{nick} @{username}" if nick else f"@{username}"
    tags = ""
    if user.get("hidden"):
        tags += " (скрыт)"
    if user.get("banned"):
        tags += " 🚫"
    return f"{user['id']} — {user.get('role', 'player')} — {nick}{tags}"


def render_users(page, mode, query=None):
    """Текст + inline-клавиатура для страницы списка. mode: 'a' (все) или 's' (поиск)."""
    if mode == "s":
        query = (query or "").strip()
        q = query.lower().lstrip("@")
        users = [
            u for u in load_users()
            if not q
            or q in u["id"].lower()
            or q in (u.get("username") or "").lower()
            or q in (u.get("nick") or "").lower()
        ]
        title = f"🔍 Поиск «{query}» — найдено: {len(users)}"
    else:
        users = load_users()
        title = f"👥 Пользователи — всего: {len(users)}"

    total_pages = max(1, (len(users) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = users[start:start + PAGE_SIZE]

    lines = [title, ""]
    if not chunk:
        lines.append("Ничего не найдено.")
    for user in chunk:
        lines.append(user_line(user))

    prefix = "sp" if mode == "s" else "pl"
    rows = []
    nav = []
    if page > 0:
        nav.append({"text": "◀ Назад", "callback_data": f"{prefix}:{page - 1}"})
    nav.append({"text": f"стр. {page + 1}/{total_pages}", "callback_data": "noop"})
    if page < total_pages - 1:
        nav.append({"text": "Вперёд ▶", "callback_data": f"{prefix}:{page + 1}"})
    rows.append(nav)
    rows.append([{"text": "🔍 Поиск", "callback_data": "sr"}])

    return "\n".join(lines), {"inline_keyboard": rows}


def render_banlist():
    """Текст бан-листа: по ID и по @username."""
    if db is None:
        return "⚠️ Роли недоступны."

    id_bans = []
    try:
        for document in db.collection("users").where("banned", "==", True).stream():
            data = document.to_dict() or {}
            nick = data.get("nick", "")
            uname = data.get("username")
            extra = f" @{uname}" if uname else ""
            id_bans.append(f"{document.id} — {nick}{extra}")
    except Exception as error:
        print("banlist users error:", error)

    name_bans = []
    try:
        for document in db.collection("banned_usernames").stream():
            name_bans.append("@" + document.id)
    except Exception as error:
        print("banlist usernames error:", error)

    lines = ["🚫 Бан-лист", "", "По ID:"]
    lines += [f"• {item}" for item in id_bans] or ["• пусто"]
    lines += ["", "По @username:"]
    lines += [f"• {item}" for item in name_bans] or ["• пусто"]
    return "\n".join(lines)


def load_leaderboard():
    response = requests.get(FIRESTORE_URL, timeout=30)
    response.raise_for_status()
    documents = response.json().get("documents", [])

    records = []
    for document in documents:
        doc_id = document["name"].rsplit("/", 1)[-1]
        fields = document.get("fields", {})
        records.append({
            "id": doc_id,
            "nick": firestore_value(fields.get("nick")) or "Игрок",
            "wave": int(firestore_value(fields.get("wave")) or 0),
            "gold": int(firestore_value(fields.get("gold")) or 0),
        })

    # Скрытых и забаненных игроков не показываем.
    excluded = load_hidden_ids() | load_banned_ids()
    records = [record for record in records if record["id"] not in excluded]

    records.sort(key=lambda r: (r["wave"], r["gold"]), reverse=True)
    return records


def format_top(records):
    if not records:
        return "📭 Пока нет рекордов. Сыграй в игру и проиграй — рекорд сохранится!"

    lines = ["🏆 *Топ игроков*", ""]
    medals = ["🥇", "🥈", "🥉"]
    for index, record in enumerate(records[:TOP_LIMIT]):
        place = medals[index] if index < len(medals) else f"{index + 1}."
        lines.append(f"{place} {record['nick']} — Волна {record['wave']}, {record['gold']} золота")
    return "\n".join(lines)


def format_player(player_id, records):
    for index, record in enumerate(records):
        if record["id"] == player_id:
            return (
                "📊 *Твой рекорд*\n\n"
                f"Волна: *{record['wave']}*\n"
                f"Золото: *{record['gold']}*\n"
                f"Место в топе: *{index + 1}* из {len(records)}"
            )
    return "🤷 Ты ещё не играл. Пройди игру до Game Over — рекорд сохранится автоматически."


# --------------------------- Модерация и Капча ---------------------------
MODERATION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "moderation_data.json")

MOD_MAP = {
    # Мут (ограничение отправки сообщений)
    "мут": "mute", "!мут": "mute", "/мут": "mute", "+мут": "mute",
    "mute": "mute", "/mute": "mute", "!mute": "mute", "+mute": "mute",
    "замутить": "mute", "!замутить": "mute", "/замутить": "mute",
    "заткнуть": "mute", "!заткнуть": "mute", "мьют": "mute", "/мьют": "mute", "!мьют": "mute",
    # Размут (снятие ограничений)
    "размут": "unmute", "!размут": "unmute", "/размут": "unmute", "-мут": "unmute",
    "анмут": "unmute", "!анмут": "unmute", "/анмут": "unmute",
    "unmute": "unmute", "/unmute": "unmute", "!unmute": "unmute", "-mute": "unmute",
    "размутить": "unmute", "!размутить": "unmute", "/размутить": "unmute",
    "размьют": "unmute", "/размьют": "unmute", "снятьмут": "unmute",
    # Бан (блокировка)
    "бан": "ban", "!бан": "ban", "/бан": "ban", "+бан": "ban",
    "ban": "ban", "/ban": "ban", "!ban": "ban", "+ban": "ban",
    "чс": "ban", "!чс": "ban", "/чс": "ban", "+чс": "ban",
    "пермбан": "ban", "!пермбан": "ban", "/permban": "ban", "permban": "ban",
    "забанить": "ban", "!забанить": "ban", "/забанить": "ban",
    "заблокать": "ban", "заблокировать": "ban", "!заблокировать": "ban", "/заблокировать": "ban",
    # Разбан (снятие блокировки)
    "разбан": "unban", "!разбан": "unban", "/разбан": "unban", "-бан": "unban",
    "анбан": "unban", "!анбан": "unban", "/анбан": "unban",
    "unban": "unban", "/unban": "unban", "!unban": "unban", "-ban": "unban",
    "разчс": "unban", "-чс": "unban", "вернуть": "unban", "!вернуть": "unban", "/вернуть": "unban",
    "разбанить": "unban", "!разбанить": "unban", "/разбанить": "unban",
    "разблокировать": "unban", "!разблокировать": "unban", "/разблокировать": "unban",
    "снятьбан": "unban",
    # Кик (исключение из чата)
    "кик": "kick", "!кик": "kick", "/кик": "kick", "+кик": "kick", "!+кик": "kick", "/+кик": "kick",
    "kick": "kick", "/kick": "kick", "!kick": "kick",
    "кикнуть": "kick", "!кикнуть": "kick", "/кикнуть": "kick",
    "выгнать": "kick", "!выгнать": "kick", "/выгнать": "kick",
    "исключить": "kick", "!исключить": "kick", "/исключить": "kick",
    # Варн (предупреждение)
    "варн": "warn", "!варн": "warn", "/варн": "warn", "+варн": "warn",
    "warn": "warn", "/warn": "warn", "!warn": "warn", "+warn": "warn",
    "пред": "warn", "!пред": "warn", "/пред": "warn", "+пред": "warn",
    "предупреждение": "warn", "!предупреждение": "warn", "/предупреждение": "warn",
    "предупредить": "warn", "!предупредить": "warn", "/предупредить": "warn",
    "заварнить": "warn", "!заварнить": "warn", "/заварнить": "warn",
    # Снять 1 варн (-варн)
    "-варн": "unwarn_one", "-пред": "unwarn_one", "-warn": "unwarn_one",
    "снятьварн": "unwarn_one", "!снятьварн": "unwarn_one",
    "снятьпред": "unwarn_one", "!снятьпред": "unwarn_one",
    # Анварн (снятие всех предупреждений)
    "анварн": "unwarn", "!анварн": "unwarn", "/анварн": "unwarn",
    "unwarn": "unwarn", "/unwarn": "unwarn", "!unwarn": "unwarn",
    "разварн": "unwarn", "!разварн": "unwarn", "/разварн": "unwarn", "разварнить": "unwarn",
    "снятьварны": "unwarn", "!снятьварны": "unwarn",
    "снятьпреды": "unwarn", "сбросварнов": "unwarn",
    # Варны (просмотр количества варнов)
    "варны": "warns", "!варны": "warns", "/варны": "warns",
    "warns": "warns", "/warns": "warns", "!warns": "warns",
    "преды": "warns", "!преды": "warns", "/преды": "warns",
    "предупреждения": "warns", "варнлист": "warns", "моиварны": "warns",
    # Дел (удаление одного сообщения)
    "дел": "del", "!дел": "del", "/дел": "del", "del": "del", "/del": "del", "!del": "del",
    "удалить": "del", "!удалить": "del", "/удалить": "del",
}


_MOD_DATA_CACHE = None
_MOD_DATA_CACHE_TIME = 0
_MOD_DATA_FROM_DB = False
MOD_CACHE_TTL = 30  # кэш в памяти на 30 сек для защиты от лишних сетевых вызовов
MAX_KNOWN_USERS = 2000  # ограничение кэша участников (защита от лимита 1 МБ документа Firestore)


def _collect_protected_uids(data):
    """Собирает ID пользователей, которых нельзя вытеснять из known_users."""
    protected = {str(CREATOR_ID)}
    if isinstance(_BOT_INFO, dict) and _BOT_INFO.get("id"):
        protected.add(str(_BOT_INFO["id"]))
    for group_key in ("chat_roles", "chat_bans", "chat_mutes"):
        for bucket in (data.get(group_key) or {}).values():
            if isinstance(bucket, dict):
                protected.update(str(uid) for uid in bucket.keys())
    for w_key, w_cnt in (data.get("warns") or {}).items():
        if w_cnt:
            protected.add(str(w_key).rsplit("_", 1)[-1])
    for pc_key, pc_val in (data.get("pending_captcha") or {}).items():
        if isinstance(pc_val, dict) and pc_val.get("user_id"):
            protected.add(str(pc_val["user_id"]))
        elif "_" in str(pc_key):
            protected.add(str(pc_key).rsplit("_", 1)[-1])
    return protected


def prune_known_users(data, max_entries=MAX_KNOWN_USERS):
    """Ограничивает размер known_users и known_users_by_id, сохраняя стафф и наказанных."""
    if not isinstance(data, dict) or max_entries <= 0:
        return
    by_id = data.get("known_users_by_id")
    by_uname = data.get("known_users")
    if not isinstance(by_id, dict) or not isinstance(by_uname, dict):
        return
    if len(by_id) <= max_entries and len(by_uname) <= max_entries:
        return

    protected = _collect_protected_uids(data)
    evicted_uids = set()

    if len(by_id) > max_entries:
        for uid_k in list(by_id.keys()):
            if len(by_id) <= max_entries:
                break
            if str(uid_k) in protected:
                continue
            by_id.pop(uid_k, None)
            evicted_uids.add(str(uid_k))

    if evicted_uids:
        for u_k, u_val in list(by_uname.items()):
            u_uid = str(u_val[0]) if isinstance(u_val, (list, tuple)) and u_val else ""
            if u_uid in evicted_uids:
                by_uname.pop(u_k, None)
                _KNOWN_USERS.pop(str(u_k).lower().lstrip("@"), None)

    if len(by_uname) > max_entries:
        creator_uname = str(CREATOR_USERNAME).lower().lstrip("@")
        for u_k in list(by_uname.keys()):
            if len(by_uname) <= max_entries:
                break
            u_val = by_uname.get(u_k)
            u_uid = str(u_val[0]) if isinstance(u_val, (list, tuple)) and u_val else ""
            if u_uid in protected or str(u_k).lower().lstrip("@") == creator_uname:
                continue
            by_uname.pop(u_k, None)
            _KNOWN_USERS.pop(str(u_k).lower().lstrip("@"), None)


def sanitize_mod_data(data):
    """Гарантирует корректную структуру данных модерации и чистит битые записи."""
    if not isinstance(data, dict):
        data = {}

    had_wl_key = isinstance(data.get("whitelisted_chats"), dict)

    for key in (
        "warns",
        "warn_history",
        "pending_captcha",
        "chat_topics",
        "mod_logs",
        "whitelisted_chats",
        "chat_roles",
        "chat_rules",
        "chat_bans",
        "chat_mutes",
        "saved_chat_perms",
        "known_users",
        "known_users_by_id",
        "network_settings",
        "network_bans",
        "network_mutes",
    ):
        if not isinstance(data.get(key), dict):
            data[key] = {}

    # Очищаем битые записи белого списка вроде 'None' или target_id='None'
    wl = data["whitelisted_chats"]
    for bad_k in list(wl.keys()):
        k_str = str(bad_k).strip()
        info = wl.get(bad_k)
        if not k_str or k_str.lower() in ("none", "null") or k_str.startswith("@-"):
            del wl[bad_k]
            continue
        if isinstance(info, dict) and str(info.get("target_id", "")).lower() == "none":
            del wl[bad_k]

    # Legacy-миграция только если ключа whitelisted_chats ещё не было в старой схеме БД
    if not had_wl_key and not wl and data.get("chat_topics"):
        for cid in list(data["chat_topics"].keys()):
            cid_s = str(cid).strip()
            if cid_s and cid_s.lower() not in ("none", "null"):
                wl[cid_s] = {
                    "title": "Spore TD Chat",
                    "added_at": int(time.time()),
                    "added_by": "system",
                }

    prune_known_users(data)

    for k, v in data.get("known_users", {}).items():
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            _KNOWN_USERS[str(k).lower().lstrip("@")] = (str(v[0]), str(v[1]))

    return data


def load_mod_data(force=False):
    """Загружает данные модерации (варны, капчи, топики) из кэша памяти, Firestore или файла."""
    global _MOD_DATA_CACHE, _MOD_DATA_CACHE_TIME, _MOD_DATA_FROM_DB
    now = time.time()
    if not force and _MOD_DATA_CACHE is not None and (now - _MOD_DATA_CACHE_TIME) < MOD_CACHE_TTL:
        return _MOD_DATA_CACHE

    data = None
    loaded_from_db = False
    if db is not None:
        try:
            doc = db.collection("settings").document("moderation").get(timeout=5)
            loaded_from_db = True
            if doc.exists:
                data = doc.to_dict() or {}
        except Exception as e:
            print("[WARN] Firestore load_mod_data error:", e)

    if data is None and os.path.exists(MODERATION_FILE):
        try:
            with open(MODERATION_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as error:
            print("[ERROR] load_mod_data file error:", error)

    if loaded_from_db:
        _MOD_DATA_FROM_DB = True

    _MOD_DATA_CACHE = sanitize_mod_data(data)
    _MOD_DATA_CACHE_TIME = now
    return _MOD_DATA_CACHE


def save_mod_data(data):
    """Сохраняет данные модерации в память, локальный файл и полностью синхронизирует с Firestore."""
    global _MOD_DATA_CACHE, _MOD_DATA_CACHE_TIME, _MOD_DATA_FROM_DB
    data = sanitize_mod_data(data)
    _MOD_DATA_CACHE = data
    _MOD_DATA_CACHE_TIME = time.time()

    try:
        with open(MODERATION_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as error:
        print("[ERROR] save_mod_data local:", error)

    if db is not None:
        try:
            # Если при старте чтение из Firestore сорвалось, перепроверяем соединение,
            # чтобы случайно не перезаписать облачную базу пустым локальным состоянием.
            if not _MOD_DATA_FROM_DB:
                doc = db.collection("settings").document("moderation").get(timeout=5)
                _MOD_DATA_FROM_DB = True
                if doc.exists:
                    remote = sanitize_mod_data(doc.to_dict() or {})
                    for key in (
                        "warns", "warn_history", "pending_captcha", "chat_topics", "mod_logs",
                        "whitelisted_chats", "chat_roles", "chat_rules", "chat_bans", "chat_mutes",
                        "saved_chat_perms", "known_users", "known_users_by_id",
                        "network_settings", "network_bans", "network_mutes",
                    ):
                        if remote.get(key) and not data.get(key):
                            data[key] = remote[key]
            # Полная перезапись документа (без merge=True), чтобы удалённые ключи
            # (pending_captcha, warns, вайтлист, топики, роли) реально удалялись в Firestore.
            db.collection("settings").document("moderation").set(data)
        except Exception as e:
            print("[WARN] Firestore save_mod_data error:", e)


CAPTCHA_CATEGORIES = [
    # Геометрия
    ["●", "■", "◆", "▲", "★", "⬟", "✦", "✖", "◈", "▼", "◀", "▶", "⬢", "⬡", "◉", "◎"],
    # Эмодзи еда и фрукты
    ["🍎", "🍌", "🍇", "🍉", "🍓", "🍒", "🍕", "🍔", "🍦", "🍩", "🍪", "🥑", "🥕", "🌽"],
    # Эмодзи космос и техника
    ["🚀", "🛸", "🎮", "👾", "⚡", "🔥", "💎", "⭐", "🔔", "🔑", "🛡", "👑", "🎯", "🎲"],
    # Эмодзи животные
    ["🐱", "🐶", "🦊", "🐼", "🦁", "🐯", "🐸", "🐵", "🦄", "🐧", "🦉", "🐙", "🐬", "🦋"],
    # Масти и символы
    ["♠", "♣", "♥", "♦", "♈", "♉", "♊", "♋", "♌", "♍", "♎", "♏", "♐", "♑", "♒", "♓"],
    # Цифры и буквы
    ["1", "2", "3", "4", "5", "6", "7", "8", "9", "A", "B", "C", "D", "E", "X", "Y", "Z"],
]


def generate_symbol_captcha(chat_id, user_id):
    """Генерирует разнообразную капчу со случайной категорией и 4 кнопками в ряд."""
    category = random.choice(CAPTCHA_CATEGORIES)
    chosen = random.sample(category, 4)
    target = random.choice(chosen)
    buttons = []
    for sym in chosen:
        is_correct = (sym == target)
        cb = f"c_ok:{chat_id}:{user_id}:{sym}" if is_correct else f"c_no:{chat_id}:{user_id}:{sym}"
        buttons.append({"text": sym, "callback_data": cb})
    keyboard = {"inline_keyboard": [buttons]}
    text = (
        "✅ *Быстрая проверка*\n\n"
        f"Чтобы войти в группу, нажмите кнопку с символом: *{target}*\n\n"
        "✅ *Quick check*\n"
        f"To enter the chat, press: *{target}*"
    )
    return text, keyboard, target


BARE_TIME_UNITS = {
    "полчаса": 1800,
    "минута": 60, "минуту": 60, "мин": 60,
    "час": 3600, "часик": 3600,
    "день": 86400, "сутки": 86400,
    "неделя": 604800, "неделю": 604800,
    "месяц": 2592000,
}

_TIME_UNIT_PART = (
    r"(?:[смчднwsmhd]|сек\w*|мин\w*|час\w*|дн\w*|ден\w*|сут\w*|нед\w*|мес\w*"
    r"|sec\w*|min\w*|hrs?|hour\w*|days?|weeks?|mo(?:n\w*)?)"
)


def _unit_seconds(val, u_raw):
    """Переводит число + единицу времени в секунды."""
    u = u_raw.lower()
    if u in ("с", "s") or u.startswith(("сек", "sec")):
        return val
    if u in ("м", "m") or u.startswith(("мин", "min")):
        return val * 60
    if u in ("ч", "h") or u.startswith(("час", "hour", "hr")):
        return val * 3600
    if u in ("д", "d") or u.startswith(("дн", "ден", "сут", "day")):
        return val * 86400
    if u in ("н", "w") or u.startswith(("нед", "week")):
        return val * 604800
    if u.startswith(("мес", "mo")):
        return val * 2592000
    return val * 60


def parse_time_str(s, allow_bare_unit=False):
    """Парсит строку вида '10м', '1ч30м', '10 мин', '2ч', '1д', '1н', '1мес', '60', 'час' в секунды."""
    if not s:
        return None
    raw = s.strip().lower()
    stripped = raw.rstrip(".,;:!?")
    if not stripped:
        return None
    if stripped != raw and stripped.isdigit():
        return None
    s_clean = stripped
    if s_clean in ("навсегда", "forever", "перм", "вечно", "0"):
        return 0
    if allow_bare_unit and s_clean in BARE_TIME_UNITS:
        return BARE_TIME_UNITS[s_clean]

    if re.fullmatch(rf"(?:\d+\s*{_TIME_UNIT_PART})+", s_clean):
        pairs = re.findall(rf"(\d+)\s*({_TIME_UNIT_PART})", s_clean)
        total = sum(_unit_seconds(int(v), u) for v, u in pairs if int(v) > 0)
        if total <= 0:
            return 0
        return max(30, total) if total < 30 else total

    if s_clean.isdigit():
        val = int(s_clean)
        if val <= 0:
            return 0
        # Голое число без единицы измерения: минуты (5+ знаков не путаем с ID)
        if len(s_clean) >= 5 or val > 10080:
            return None
        return val * 60
    return None


def format_duration(seconds):
    """Форматирует секунды в человеческий вид."""
    if not seconds or seconds <= 0:
        return "навсегда"
    if seconds < 60:
        return f"{seconds} сек."
    if seconds >= 86400:
        days = seconds // 86400
        hours = (seconds % 86400) // 3600
        return f"{days} дн. {hours} ч." if hours else f"{days} дн."
    if seconds >= 3600:
        hours = seconds // 3600
        mins = (seconds % 3600) // 60
        return f"{hours} ч. {mins} мин." if mins else f"{hours} ч."
    return f"{max(1, seconds // 60)} мин."


def _extract_duration_step(line1_args, i, allow_bare):
    """Пробует прочитать длительность с позиции i (1 или 2 токена)."""
    if i + 1 < len(line1_args):
        second = line1_args[i + 1]
        if allow_bare and f"{line1_args[i]} {second}".lower().rstrip(".,;:!?") in ("пол часа", "пол-часа"):
            return 1800, 2
        if not second.isdigit():
            comb = parse_time_str(f"{line1_args[i]} {second}")
            if comb is not None:
                return comb, 2
    return parse_time_str(line1_args[i], allow_bare_unit=allow_bare), 1


def parse_duration_and_reason(remaining_args, first_line_count=None):
    """Извлекает длительность (только в начале аргументов, в т.ч. 'на 10м', '1ч 30м', '2 дня', 'час')."""
    if first_line_count is None:
        first_line_count = len(remaining_args)
    line1_args = remaining_args[:first_line_count]
    tail_args = remaining_args[first_line_count:]

    total_sec = None
    used_indices = set()
    i = 0

    # Поддержка разговорного предлога «на» перед сроком: "мут @user на 10м флуд", "бан на всегда"
    if len(line1_args) >= 2 and line1_args[0].lower() == "на":
        if line1_args[1].lower() in ("всегда", "вечно", "forever"):
            used_indices.update((0, 1))
            total_sec = 0
            i = len(line1_args)
        else:
            probe_sec, _ = _extract_duration_step(line1_args, 1, True)
            if probe_sec is not None:
                used_indices.add(0)
                i = 1

    while i < len(line1_args):
        sec, step = _extract_duration_step(line1_args, i, total_sec is None)
        if sec is None:
            break
        if sec == 0:
            if total_sec is None:
                total_sec = 0
                used_indices.update(range(i, i + step))
            break
        total_sec = (total_sec or 0) + sec
        used_indices.update(range(i, i + step))
        i += step

    reason_parts = [arg for idx, arg in enumerate(line1_args) if idx not in used_indices] + list(tail_args)
    reason = " ".join(reason_parts).strip() or "Не указана"
    return total_sec, reason


_ADMIN_CACHE = {}

def is_chat_admin(chat_id, user_id):
    """Проверяет, является ли пользователь администратором группы (с локальным кэшем на 60 сек)."""
    if is_creator_user(user_id):
        return True
    key = f"{chat_id}_{user_id}"
    now = time.time()
    if key in _ADMIN_CACHE:
        val, ts = _ADMIN_CACHE[key]
        if now - ts < 60:
            return val
    try:
        res = api("getChatMember", chat_id=chat_id, user_id=user_id)
        if res.get("ok"):
            status = res["result"].get("status")
            is_adm = status in ("creator", "administrator")
            _ADMIN_CACHE[key] = (is_adm, now)
            return is_adm
    except Exception as e:
        print(f"[WARN] is_chat_admin error: {e}")
    return False


# --------------------------- Система рангов и Белый список ---------------------------
RANK_CREATOR = 3
RANK_ADMIN = 2
RANK_MODER = 1
RANK_USER = 0

RANK_NAMES = {
    RANK_CREATOR: "👑 Создатель",
    RANK_ADMIN: "⭐️ Админ",
    RANK_MODER: "🛡 Модер",
    RANK_USER: "👤 Участник",
}

_BOT_INFO = None
def get_bot_info():
    global _BOT_INFO, BOT_USERNAME
    if _BOT_INFO is None:
        try:
            res = api("getMe")
            if res.get("ok") and isinstance(res.get("result"), dict):
                _BOT_INFO = res["result"]
                if _BOT_INFO.get("username"):
                    BOT_USERNAME = _BOT_INFO["username"]
        except Exception:
            pass
    return _BOT_INFO or {}


def get_bot_username():
    """Возвращает актуальный username бота из getMe или фоллбэк BOT_USERNAME."""
    return get_bot_info().get("username") or BOT_USERNAME

_KNOWN_USERS = {}  # username.lower() -> (user_id_str, display_name)
_CHAT_ADMINS_CACHE = {}  # str(chat_id) -> (admins_dict, timestamp)
_CHAT_PERMS_CACHE = {}  # str(chat_id) -> (permissions_dict, timestamp)
_RECENT_CHAT_MSGS = {}  # str(chat_id) -> list of {"id": int, "thread_id": ..., "user_id": str, "username": str, "sender_chat_id": ...}

try:
    _init_known = load_mod_data().get("known_users", {})
    if isinstance(_init_known, dict):
        for k, v in _init_known.items():
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                _KNOWN_USERS[str(k).lower().lstrip("@")] = (str(v[0]), str(v[1]))
except Exception:
    pass


def track_chat_message(chat_id, message_id, thread_id=None, user_id=None, username=None, sender_chat_id=None):
    """Запоминает последние сообщения чата для чистки (-смс) с учётом топика и ранга."""
    if not chat_id or not message_id:
        return
    cid = str(chat_id).strip()
    bucket = _RECENT_CHAT_MSGS.setdefault(cid, [])
    if bucket and bucket[-1]["id"] == message_id:
        return
    bucket.append({
        "id": int(message_id),
        "thread_id": thread_id,
        "user_id": str(user_id) if user_id else "",
        "username": str(username).lower().lstrip("@") if username else "",
        "sender_chat_id": str(sender_chat_id) if sender_chat_id else "",
    })
    if len(bucket) > 250:
        del bucket[:-250]


def _get_verified_username(user_id):
    """Возвращает подтверждённый @username по числовому ID (без опоры на first_name)."""
    uid_str = str(user_id).strip() if user_id is not None else ""
    if not uid_str:
        return None
    for uname, val in _KNOWN_USERS.items():
        if isinstance(val, (list, tuple)) and val and str(val[0]) == uid_str:
            return uname
    mod_data = load_mod_data()
    for uname, val in mod_data.get("known_users", {}).items():
        if isinstance(val, (list, tuple)) and val and str(val[0]) == uid_str:
            return uname
    return None


def _purge_old_username_aliases(known_map, uid_str, keep_uname):
    """Удаляет устаревшие алиасы @username для указанного user_id."""
    changed = False
    for old_u, old_val in list(known_map.items()):
        if old_u != keep_uname and isinstance(old_val, (list, tuple)) and old_val and str(old_val[0]) == uid_str:
            del known_map[old_u]
            _KNOWN_USERS.pop(old_u, None)
            changed = True
    return changed


def register_known_user(user_id, username=None, display_name=None, auto_save=True, mod_data=None):
    """Сохраняет соответствие @username <-> ID в память и БД без лишних перезаписей."""
    if not user_id:
        return False
    uid_str = str(user_id).strip()
    if not uid_str or uid_str.lower() == "none" or uid_str in ("777000", "1087968824", "136817688"):
        return False

    uname = str(username).lower().lstrip("@").strip() if username else None
    fallback_disp = f"ID:{uid_str}"
    if uname:
        disp = f"@{str(username).lstrip('@')}"
    elif display_name and display_name != fallback_disp:
        disp = display_name
    else:
        disp = None

    if mod_data is None:
        mod_data = load_mod_data()

    known_map = mod_data.setdefault("known_users", {})
    by_id_map = mod_data.setdefault("known_users_by_id", {})

    if disp is None:
        disp = by_id_map.get(uid_str) or fallback_disp

    if uname and _KNOWN_USERS.get(uname) == (uid_str, disp) and by_id_map.get(uid_str) == disp:
        return False

    changed = False
    if uname:
        if _purge_old_username_aliases(known_map, uid_str, uname):
            changed = True
        u_entry = [uid_str, disp]
        if known_map.get(uname) != u_entry:
            known_map.pop(uname, None)
            known_map[uname] = u_entry
            changed = True
        _KNOWN_USERS[uname] = (uid_str, disp)

    if by_id_map.get(uid_str) != disp:
        by_id_map.pop(uid_str, None)
        by_id_map[uid_str] = disp
        changed = True

    if changed and auto_save:
        save_mod_data(mod_data)
    return changed


def register_known_users_batch(user_dicts):
    """Пакетно регистрирует пользователей и сохраняет БД максимум один раз."""
    if not user_dicts:
        return False
    mod_data = load_mod_data()
    any_changed = False
    for u in user_dicts:
        if not isinstance(u, dict) or u.get("is_bot") or not u.get("id"):
            continue
        uid = u.get("id")
        if register_known_user(uid, u.get("username"), format_user_display(u, uid), auto_save=False, mod_data=mod_data):
            any_changed = True
    if any_changed:
        save_mod_data(mod_data)
    return any_changed


def get_chat_admins_dict(chat_id, force=False):
    """Возвращает кэшированный словарь администраторов чата без write amplification."""
    cid_str = str(chat_id).strip()
    now = time.time()
    if not force and cid_str in _CHAT_ADMINS_CACHE:
        entry, ts = _CHAT_ADMINS_CACHE[cid_str]
        if (now - ts) < 60:
            return entry

    admins_dict = {}
    try:
        res = api("getChatAdministrators", chat_id=chat_id)
        if res.get("ok"):
            mod_data = load_mod_data()
            any_changed = False
            for m in res.get("result", []):
                u = m.get("user", {})
                uid = str(u.get("id"))
                st = m.get("status")
                rank = RANK_CREATOR if st == "creator" else RANK_ADMIN
                admins_dict[uid] = rank
                uname = u.get("username")
                disp = format_user_display(u, uid)
                if uname:
                    uname_lower = uname.lower().lstrip("@")
                    u_tuple = (uid, disp)
                    admins_dict[uname_lower] = u_tuple
                    _KNOWN_USERS[uname_lower] = u_tuple
                if register_known_user(uid, uname, disp, auto_save=False, mod_data=mod_data):
                    any_changed = True
            if any_changed:
                save_mod_data(mod_data)
            _CHAT_ADMINS_CACHE[cid_str] = (admins_dict, now)
            return admins_dict
    except Exception as e:
        print(f"[WARN] getChatAdministrators error: {e}")

    if cid_str in _CHAT_ADMINS_CACHE:
        return _CHAT_ADMINS_CACHE[cid_str][0]
    return {}


def get_user_chat_rank(chat_id, user_id, username=None, sender_chat_id=None):
    """Определяет ранг участника в чате:
    3 - Создатель (глобальный владелец бота или создатель группы в Telegram)
    2 - Админ (назначенный создателем, администратор группы или анонимный админ группы)
    1 - Модер (назначенный админом или создателем)
    0 - Участник
    """
    if is_creator_user(user_id, username):
        return RANK_CREATOR

    if sender_chat_id is not None and str(sender_chat_id) == str(chat_id):
        return RANK_ADMIN

    uid_str = str(user_id).strip() if user_id is not None else ""
    if not uid_str or uid_str.lower() == "none":
        return RANK_USER

    mod_data = load_mod_data()
    saved_roles = {}
    for cand in normalize_chat_candidates(chat_id):
        if cand in mod_data.get("chat_roles", {}):
            saved_roles = mod_data["chat_roles"][cand]
            break

    explicit_role = saved_roles.get(uid_str) or saved_roles.get(int(uid_str) if uid_str.isdigit() else uid_str)
    if isinstance(explicit_role, dict):
        explicit_role = explicit_role.get("role")
    if explicit_role == "creator":
        return RANK_CREATOR
    if explicit_role == "admin":
        return RANK_ADMIN
    if explicit_role == "moder":
        return RANK_MODER
    if explicit_role in ("user", "none", "demoted"):
        return RANK_USER

    # Проверяем кэшированных администраторов Telegram-чата
    admins = get_chat_admins_dict(chat_id)
    if uid_str in admins:
        return admins[uid_str]
    if username:
        uname_clean = str(username).lower().lstrip("@")
        if uname_clean in admins and isinstance(admins[uname_clean], tuple):
            admin_uid = admins[uname_clean][0]
            if admin_uid in admins:
                return admins[admin_uid]

    # Fallback на getChatMember только если getChatAdministrators не заполнил кэш чата
    if str(chat_id).strip() not in _CHAT_ADMINS_CACHE and is_chat_admin(chat_id, user_id):
        return RANK_ADMIN

    return RANK_USER


def is_any_chat_staff(user_id, username=None):
    """Проверяет, является ли пользователь модером/админом хотя бы в одном вайтлищенном чате."""
    if is_creator_user(user_id, username):
        return True
    uid_str = str(user_id).strip() if user_id is not None else ""
    if not uid_str or uid_str.lower() == "none":
        return False
    mod_data = load_mod_data()
    wl = mod_data.get("whitelisted_chats", {})
    unique_cids = [
        cid for cid, info in wl.items()
        if str(cid).lower() not in ("none", "null") and isinstance(info, dict) and "target_id" not in info
    ]
    for cid in unique_cids:
        if get_user_chat_rank(cid, uid_str, username) >= RANK_MODER:
            return True
    for role_map in mod_data.get("chat_roles", {}).values():
        if isinstance(role_map, dict):
            r_val = role_map.get(uid_str)
            if isinstance(r_val, dict):
                r_val = r_val.get("role")
            if r_val in ("creator", "admin", "moder"):
                return True
    return False


def set_chat_role(chat_id, user_id, role, set_by="creator", target_name=None):
    """Назначает роль в чате ('admin', 'moder', 'user')."""
    mod_data = load_mod_data()
    cid_str = str(chat_id).strip()
    uid_str = str(user_id).strip()
    if "chat_roles" not in mod_data:
        mod_data["chat_roles"] = {}
    if cid_str not in mod_data["chat_roles"]:
        mod_data["chat_roles"][cid_str] = {}
    mod_data["chat_roles"][cid_str][uid_str] = role
    if target_name:
        verified_uname = _get_verified_username(uid_str)
        if not verified_uname and target_name.startswith("@") and re.match(r"^@[A-Za-z0-9_]{3,}$", target_name):
            verified_uname = target_name.lstrip("@")
        register_known_user(uid_str, verified_uname, target_name, auto_save=False, mod_data=mod_data)
    save_mod_data(mod_data)
    return True


def remove_chat_role(chat_id, user_id):
    """Удаляет назначенную роль в чате."""
    mod_data = load_mod_data()
    uid_str = str(user_id).strip()
    removed = False
    for cand in normalize_chat_candidates(chat_id):
        if "chat_roles" in mod_data and cand in mod_data["chat_roles"]:
            if uid_str in mod_data["chat_roles"][cand]:
                del mod_data["chat_roles"][cand][uid_str]
                removed = True
            if uid_str.isdigit() and int(uid_str) in mod_data["chat_roles"][cand]:
                del mod_data["chat_roles"][cand][int(uid_str)]
                removed = True
    if removed:
        save_mod_data(mod_data)
        return True
    return False


def normalize_chat_candidates(chat_id):
    """Генерирует все возможные варианты ID/псевдонима чата для надёжного сопоставления."""
    if chat_id is None:
        return []
    s = str(chat_id).strip()
    if not s or s.lower() in ("none", "null"):
        return []
    candidates = {s, s.lower()}
    clean = s.lstrip("@").lower()
    if clean and clean not in ("none", "null"):
        candidates.add(clean)
        if not clean.startswith("-") and not clean.isdigit():
            candidates.add(f"@{clean}")

    # Ссылки t.me
    if "t.me/" in s:
        if "/c/" in s:
            m = re.search(r"/c/(\d+)", s)
            if m:
                candidates.add(f"-100{m.group(1)}")
                candidates.add(m.group(1))
        else:
            m = re.search(r"t\.me/([a-zA-Z0-9_]+)", s)
            if m:
                u = m.group(1).lower()
                candidates.add(f"@{u}")
                candidates.add(u)

    # Числовые вариации (-100xxx, -xxx, xxx)
    num_part = s.lstrip("-")
    if num_part.isdigit():
        if num_part.startswith("100") and len(num_part) > 3:
            raw = num_part[3:]
            candidates.update([f"-100{raw}", f"-{raw}", raw, f"100{raw}"])
        else:
            candidates.update([f"-100{num_part}", f"-{num_part}", num_part])

    return list(candidates)


def is_chat_whitelisted(chat_id):
    """Проверяет, находится ли чат в белом списке разрешённых."""
    if not chat_id:
        return False
    mod_data = load_mod_data()
    wl = mod_data.get("whitelisted_chats", {})
    for c in normalize_chat_candidates(chat_id):
        if c in wl:
            return True
    return False


def add_whitelisted_chat(chat_id, title=None, added_by="creator"):
    """Добавляет чат в белый список. Поддерживает ID, @username и ссылки t.me."""
    if chat_id is None:
        return None, None
    target = str(chat_id).strip()
    if not target or target.lower() in ("none", "null"):
        return None, None

    mod_data = load_mod_data()
    if "whitelisted_chats" not in mod_data:
        mod_data["whitelisted_chats"] = {}

    if "t.me/" in target:
        if "/c/" in target:
            m = re.search(r"/c/(\d+)", target)
            if m:
                target = f"-100{m.group(1)}"
        else:
            m = re.search(r"t\.me/([a-zA-Z0-9_]+)", target)
            if m:
                target = f"@{m.group(1)}"

    resolved_id = target
    resolved_title = title

    try:
        cinfo = api("getChat", chat_id=target)
        if cinfo.get("ok") and isinstance(cinfo.get("result"), dict):
            res = cinfo["result"]
            if res.get("id") is not None:
                resolved_id = str(res["id"])
            if not resolved_title:
                resolved_title = res.get("title") or res.get("username")
    except Exception as e:
        print(f"[WARN] add_whitelisted_chat getChat error: {e}")

    cid_str = str(resolved_id).strip()
    if not cid_str or cid_str.lower() in ("none", "null"):
        return None, None
    final_title = resolved_title or title or f"Чат {cid_str}"

    mod_data["whitelisted_chats"][cid_str] = {
        "title": final_title,
        "added_at": int(time.time()),
        "added_by": str(added_by),
    }

    # Добавляем все кандидаты псевдонимов
    for cand in normalize_chat_candidates(cid_str) + normalize_chat_candidates(target):
        if cand != cid_str and cand.lower() not in ("none", "null"):
            mod_data["whitelisted_chats"][cand] = {
                "title": final_title,
                "target_id": cid_str,
                "added_at": int(time.time()),
                "added_by": str(added_by),
            }

    save_mod_data(mod_data)
    return cid_str, final_title


def remove_whitelisted_chat(chat_id):
    """Удаляет чат из белого списка вместе со всеми алиасами."""
    mod_data = load_mod_data()
    removed = False

    if "whitelisted_chats" in mod_data:
        targets_to_remove = set(normalize_chat_candidates(chat_id))
        for t in list(targets_to_remove):
            if t in mod_data["whitelisted_chats"]:
                entry = mod_data["whitelisted_chats"].pop(t)
                removed = True
                if isinstance(entry, dict) and entry.get("target_id"):
                    tid = str(entry["target_id"])
                    targets_to_remove.update(normalize_chat_candidates(tid))
                    mod_data["whitelisted_chats"].pop(tid, None)

        for t in list(targets_to_remove):
            if t in mod_data["whitelisted_chats"]:
                del mod_data["whitelisted_chats"][t]
                removed = True

        for k, v in list(mod_data["whitelisted_chats"].items()):
            if isinstance(v, dict) and str(v.get("target_id", "")) in targets_to_remove:
                del mod_data["whitelisted_chats"][k]
                removed = True

        excluded_map = mod_data.get("network_settings", {}).get("excluded_chats")
        if isinstance(excluded_map, dict):
            for t in list(targets_to_remove):
                excluded_map.pop(t, None)

    if removed:
        save_mod_data(mod_data)
        return True
    return False


def _is_topic_service_reply(reply_to, thread_id=None):
    """Проверяет, является ли reply_to системным якорем топика или авто-постом канала."""
    if not reply_to or not isinstance(reply_to, dict):
        return True
    topic_keys = (
        "forum_topic_created",
        "forum_topic_closed",
        "forum_topic_reopened",
        "forum_topic_edited",
        "general_forum_topic_hidden",
        "general_forum_topic_unhidden",
    )
    if any(reply_to.get(k) for k in topic_keys):
        return True
    if thread_id is not None and reply_to.get("message_id") == thread_id:
        return True
    if reply_to.get("is_automatic_forward"):
        return True
    return False


def _extract_utf16_slice(text, offset, length):
    """Корректно вырезает подстроку по UTF-16 offset/length из Telegram Bot API."""
    if not text or length <= 0:
        return ""
    try:
        raw = text.encode("utf-16-le")
        return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")
    except Exception:
        return text[offset : offset + length]


def _extract_target_token(arg):
    """Извлекает @username или числовой ID из аргумента (@user, t.me/user, tg://user?id=123)."""
    if not arg:
        return None
    a = str(arg).strip()
    if a.startswith("@") and len(a) > 1:
        return a.rstrip(",.:;!?")
    m_tg = re.match(r"^tg://user\?id=(\d+)$", a, flags=re.IGNORECASE)
    if m_tg:
        return m_tg.group(1)
    m_link = re.match(r"^(?:https?://)?t\.me/([a-zA-Z0-9_]{3,})$", a.rstrip("/,.:;!?"), flags=re.IGNORECASE)
    if m_link:
        uname = m_link.group(1)
        if uname.lower() not in ("c", "joinchat", "addstickers", "s"):
            return f"@{uname}"
    return None


def _strip_mention_from_args(args, mention_tokens, u_name):
    """Удаляет слова text_mention или @username из списка аргументов."""
    rem = list(args)
    if mention_tokens:
        mlen = len(mention_tokens)
        for idx in range(len(rem) - mlen + 1):
            window = [x.rstrip(",.:;!?") for x in rem[idx : idx + mlen]]
            if window == mention_tokens:
                rem = rem[:idx] + rem[idx + mlen :]
                break
        else:
            rem = [a for a in rem if a.rstrip(",.:;!?") not in mention_tokens]
    if u_name:
        u_low = u_name.lower()
        rem = [a for a in rem if a.rstrip(",.:;!?").lstrip("@").lower() != u_low]
    return rem


def _resolve_text_mention_target(message, args):
    """Извлекает цель из сущности text_mention в тексте или подписи."""
    if not isinstance(message, dict):
        return None
    all_entities = list(message.get("entities", [])) + list(message.get("caption_entities", []))
    m_text = message.get("text") or message.get("caption") or ""
    for ent in all_entities:
        if ent.get("type") == "text_mention" and ent.get("user"):
            u = ent["user"]
            target_id = u.get("id")
            u_name = u.get("username")
            target_name = format_user_display(u, target_id)
            if target_id:
                register_known_user(target_id, u_name, target_name)
            mention_word = _extract_utf16_slice(m_text, ent.get("offset", 0), ent.get("length", 0)).strip()
            mention_tokens = [t.rstrip(",.:;!?") for t in mention_word.split() if t.rstrip(",.:;!?")]
            rem = _strip_mention_from_args(args, mention_tokens, u_name)
            return target_id, target_name, rem, None
    return None


def _resolve_reply_target(reply_to, args, chat_id):
    """Извлекает цель из reply_to_message, защищая системных ботов и анонимного админа."""
    user = reply_to.get("from", {})
    target_id = user.get("id")
    rt_sender_chat_id = (reply_to.get("sender_chat") or {}).get("id")
    if (rt_sender_chat_id is not None and chat_id is not None and str(rt_sender_chat_id) == str(chat_id)) or target_id == 1087968824:
        return None, None, args, "ℹ️ Нельзя применить команду к анонимному администратору (сообщению от имени группы)."
    if target_id == 777000:
        return None, None, args, "ℹ️ Нельзя применить команду к авто-посту привязанного канала."
    if target_id == 136817688:
        return None, None, args, "ℹ️ Сообщение отправлено от имени канала — команду участнику применить нельзя."
    if not target_id:
        return None
    u_name = user.get("username")
    target_name = format_user_display(user, target_id)
    register_known_user(target_id, u_name, target_name)
    rem = []
    for a in args:
        clean_a = (_extract_target_token(a) or a).lstrip("@").lower()
        if u_name and clean_a == u_name.lower():
            continue
        if a == str(target_id):
            continue
        rem.append(a)
    return target_id, target_name, rem, None


def _resolve_username_id(uname, reply_to, chat_id):
    """Каскадно находит числовой user_id по @username."""
    if reply_to:
        rt_u = reply_to.get("from", {})
        if rt_u.get("id") and rt_u.get("username") and rt_u["username"].lower() == uname:
            register_known_user(rt_u["id"], rt_u["username"], format_user_display(rt_u, rt_u["id"]))
            return int(rt_u["id"]), f"@{rt_u['username']}"

    if uname in _KNOWN_USERS:
        return int(_KNOWN_USERS[uname][0]), f"@{uname}"

    mod_data = load_mod_data()
    if uname in mod_data.get("known_users", {}):
        entry = mod_data["known_users"][uname]
        _KNOWN_USERS[uname] = tuple(entry)
        return int(entry[0]), f"@{uname}"

    if chat_id:
        admins = get_chat_admins_dict(chat_id, force=True)
        if uname in admins and isinstance(admins[uname], tuple):
            tid = int(admins[uname][0])
            register_known_user(tid, uname, f"@{uname}")
            return tid, f"@{uname}"

    doc_id, _ = resolve_target(f"@{uname}")
    if doc_id and str(doc_id).isdigit():
        tid = int(doc_id)
        register_known_user(tid, uname, f"@{uname}")
        return tid, f"@{uname}"

    try:
        cinfo = api("getChat", chat_id=f"@{uname}")
        if cinfo.get("ok") and isinstance(cinfo.get("result"), dict):
            res_u = cinfo["result"]
            if res_u.get("type") == "private" and res_u.get("id"):
                tid = int(res_u["id"])
                register_known_user(tid, uname, f"@{uname}")
                return tid, f"@{uname}"
    except Exception:
        pass
    return None, f"@{uname}"


def _find_arg_target_token(args, has_reply=False):
    """Находит явный @username / ссылку; при наличии reply не забирает теги из середины причины."""
    i = 0
    while i < len(args):
        tok = _extract_target_token(args[i])
        if tok:
            return tok, i
        if not has_reply:
            i += 1
            continue
        if args[i].lower() == "на" and i + 1 < len(args):
            probe, _ = _extract_duration_step(args, i + 1, True)
            if probe is not None:
                i += 1
                continue
            break
        sec, step = _extract_duration_step(args, i, True)
        if sec is not None:
            i += step
            continue
        break
    return None, -1


def _find_arg_numeric_id(args):
    """Находит числовой ID пользователя в аргументах (не путая с минутами)."""
    for idx, a in enumerate(args):
        if a.isdigit() and len(a) >= 5:
            return a, idx
    for idx, a in enumerate(args):
        if a.isdigit() and parse_time_str(a) is None:
            return a, idx
    return None, -1


def resolve_command_target(message, args, chat_id=None):
    """
    Универсальное определение целевого пользователя для команд:
    1. По сущности text_mention в сообщении или подписи (с учётом UTF-16 offset)
    2. По явному аргументу: @username, t.me/username, tg://user?id=...
    3. По ответу на сообщение (reply_to_message, кроме якорей топиков и системных ботов)
    4. По числовому ID в аргументах
    Возвращает кортеж: (target_id, target_name, remaining_args, error_msg)
    """
    thread_id = message.get("message_thread_id") if isinstance(message, dict) else None
    reply_to = message.get("reply_to_message") if isinstance(message, dict) else None
    if _is_topic_service_reply(reply_to, thread_id):
        reply_to = None

    tm_res = _resolve_text_mention_target(message, args)
    if tm_res is not None:
        return tm_res

    target_token, target_idx = _find_arg_target_token(args, has_reply=(reply_to is not None))
    if target_token is None and reply_to:
        rep_res = _resolve_reply_target(reply_to, args, chat_id)
        if rep_res is not None:
            return rep_res

    if target_token is None:
        target_token, target_idx = _find_arg_numeric_id(args)

    if target_token is None:
        return None, None, args, "ℹ️ Ответьте на сообщение пользователя или укажите: <code>команда @username</code> (или ID)."

    remaining_args = [a for i, a in enumerate(args) if i != target_idx]
    if target_token.isdigit():
        target_id = int(target_token)
        known_name = load_mod_data().get("known_users_by_id", {}).get(str(target_id))
        return target_id, known_name or f"ID:{target_id}", remaining_args, None

    uname = target_token.lstrip("@").lower()
    resolved_id, target_name = _resolve_username_id(uname, reply_to, chat_id)
    if resolved_id is not None:
        return resolved_id, target_name, remaining_args, None

    return None, target_name, remaining_args, (
        f"⚠️ Пользователь @{uname} пока не зафиксирован ботом в этом чате.\n"
        f"Чтобы применить команду, ответьте (reply) на его сообщение или укажите ID: <code>команда ID</code>."
    )


def _member_in_chat(cm):
    """Корректно определяет, находится ли участник в чате по объекту ChatMember."""
    if not isinstance(cm, dict):
        return False
    st = cm.get("status")
    if st in ("creator", "administrator", "member"):
        return True
    if st == "restricted":
        return bool(cm.get("is_member", False))
    return False


def get_pinned_welcome_topic(mod_data, chat_id):
    """Возвращает (is_pinned, thread_id) для приветствий и капчи."""
    topics = mod_data.get("chat_topics", {})
    for cand in normalize_chat_candidates(chat_id):
        if cand in topics:
            val = topics[cand]
            if val is None or val == 0 or str(val).lower() in ("general", "0", "none"):
                return True, None
            return True, val
    return False, None


def is_user_pending_captcha(chat_id, user_id, mod_data=None):
    """Проверяет, есть ли у пользователя активная непройденная капча в указанном чате."""
    if mod_data is None:
        mod_data = load_mod_data()
    pending_map = mod_data.get("pending_captcha", {})
    uid_str = str(user_id).strip()
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        if f"{cand}_{uid_str}" in pending_map:
            return True
    return False


def clear_user_pending_captcha(chat_id, user_id, mod_data=None):
    """Убирает пользователя из очереди капчи и удаляет сообщение-приветствие и напоминание."""
    if mod_data is None:
        mod_data = load_mod_data()
    pending_map = mod_data.get("pending_captcha", {})
    uid_str = str(user_id).strip()
    removed_entry = None
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        key = f"{cand}_{uid_str}"
        if key in pending_map:
            entry = pending_map.pop(key, None)
            if removed_entry is None:
                removed_entry = entry
    if removed_entry is not None:
        save_mod_data(mod_data)
        if isinstance(removed_entry, dict):
            for msg_key in ("greet_msg_id", "remind_msg_id"):
                mid = removed_entry.get(msg_key)
                if mid:
                    try:
                        api("deleteMessage", chat_id=chat_id, message_id=mid)
                    except Exception:
                        pass
    return removed_entry


def record_chat_mute(chat_id, user_id, name, reason, by_name, until_ts, mod_data=None):
    """Сохраняет активный мут пользователя в chat_mutes для команды мутлист."""
    if mod_data is None:
        mod_data = load_mod_data()
    cid_str = str(chat_id).strip()
    mod_data.setdefault("chat_mutes", {}).setdefault(cid_str, {})[str(user_id)] = {
        "name": name or f"ID:{user_id}",
        "reason": reason or "Не указана",
        "by": by_name or "Модератор",
        "until": int(until_ts or 0),
        "time": int(time.time()),
    }
    save_mod_data(mod_data)


def clear_chat_mute(chat_id, user_id, mod_data=None):
    """Удаляет запись о муте пользователя из chat_mutes."""
    if mod_data is None:
        mod_data = load_mod_data()
    uid_str = str(user_id).strip()
    removed = False
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        m_map = mod_data.get("chat_mutes", {}).get(cand)
        if isinstance(m_map, dict) and uid_str in m_map:
            m_map.pop(uid_str, None)
            removed = True
    if removed:
        save_mod_data(mod_data)
    return removed


def clear_chat_ban(chat_id, user_id, mod_data=None):
    """Удаляет запись о бане пользователя из chat_bans."""
    if mod_data is None:
        mod_data = load_mod_data()
    uid_str = str(user_id).strip()
    removed = False
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        b_map = mod_data.get("chat_bans", {}).get(cand)
        if isinstance(b_map, dict) and uid_str in b_map:
            b_map.pop(uid_str, None)
            removed = True
    if removed:
        save_mod_data(mod_data)
    return removed


_NETWORK_ANNOUNCE_COOLDOWN = {}


def _get_canonical_whitelist(mod_data=None):
    """Возвращает словарь основных (не алиас) чатов из белого списка."""
    if mod_data is None:
        mod_data = load_mod_data()
    wl = mod_data.get("whitelisted_chats", {})
    return {
        str(cid): info
        for cid, info in wl.items()
        if str(cid).lower() not in ("none", "null")
        and isinstance(info, dict)
        and "target_id" not in info
        and str(cid).lstrip("-").isdigit()
    }


def _get_chat_title_from_data(mod_data, chat_id):
    """Возвращает сохранённое название чата по ID или кандидатам."""
    wl = mod_data.get("whitelisted_chats", {})
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        info = wl.get(cand)
        if isinstance(info, dict) and info.get("title"):
            return str(info["title"])
    return f"Чат {chat_id}"


def is_network_enabled(mod_data=None):
    """Проверяет, включена ли глобальная сетка модерации (по умолчанию да)."""
    if mod_data is None:
        mod_data = load_mod_data()
    ns = mod_data.get("network_settings", {})
    return bool(ns.get("enabled", True))


def is_chat_excluded_from_network(chat_id, mod_data=None):
    """Проверяет, исключён ли чат из сетки (-сетка)."""
    if mod_data is None:
        mod_data = load_mod_data()
    excluded = mod_data.get("network_settings", {}).get("excluded_chats", {})
    if not isinstance(excluded, dict) or not excluded:
        return False
    return any(c in excluded for c in normalize_chat_candidates(chat_id) + [str(chat_id).strip()])


def is_chat_in_network(chat_id, mod_data=None):
    """Возвращает True, если чат в белом списке и подключён к активной сетке."""
    if mod_data is None:
        mod_data = load_mod_data()
    if not is_network_enabled(mod_data):
        return False
    wl = mod_data.get("whitelisted_chats", {})
    if not any(c in wl for c in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]):
        return False
    return not is_chat_excluded_from_network(chat_id, mod_data)


def get_network_chat_ids(mod_data=None, exclude_chat_id=None):
    """Возвращает список канонических ID чатов, подключённых к сетке."""
    if mod_data is None:
        mod_data = load_mod_data()
    if not is_network_enabled(mod_data):
        return []
    excl_cands = set(normalize_chat_candidates(exclude_chat_id) + [str(exclude_chat_id).strip()]) if exclude_chat_id is not None else set()
    res = []
    for cid_str in _get_canonical_whitelist(mod_data):
        if is_chat_excluded_from_network(cid_str, mod_data):
            continue
        if excl_cands and (set(normalize_chat_candidates(cid_str)) & excl_cands):
            continue
        res.append(cid_str)
    return res


def _prune_network_bucket(bucket_name, mod_data=None):
    """Очищает истёкшие временные записи из сетевой таблицы (network_bans / network_mutes)."""
    if mod_data is None:
        mod_data = load_mod_data()
    bucket = mod_data.setdefault(bucket_name, {})
    now = int(time.time())
    changed = False
    for uid_s, rec in list(bucket.items()):
        if not isinstance(rec, dict):
            bucket.pop(uid_s, None)
            changed = True
            continue
        until = int(rec.get("until") or 0)
        if 0 < until <= now:
            bucket.pop(uid_s, None)
            changed = True
    return bucket, changed


def get_active_network_record(bucket_name, user_id, mod_data=None):
    """Возвращает активную запись пользователя в network_bans или network_mutes, чистя истёкшую."""
    if mod_data is None:
        mod_data = load_mod_data()
    bucket = mod_data.get(bucket_name, {})
    uid_str = str(user_id).strip()
    rec = bucket.get(uid_str)
    if not isinstance(rec, dict):
        return None
    until = int(rec.get("until") or 0)
    if 0 < until <= int(time.time()):
        bucket.pop(uid_str, None)
        save_mod_data(mod_data)
        return None
    return rec


def _can_punish_in_peer_chat(peer_chat_id, target_id, target_uname, actor_rank):
    """Проверяет, позволяет ли субординация наказать/разбанить участника в другом чате сетки."""
    if is_creator_user(target_id, target_uname):
        return False
    peer_rank = get_user_chat_rank(peer_chat_id, target_id, target_uname)
    if peer_rank == RANK_CREATOR:
        return False
    if int(actor_rank) < RANK_CREATOR and peer_rank >= int(actor_rank):
        return False
    return True


def _clear_chat_entry_local(mod_data, chat_id, user_id, remove_captcha=False, remove_mute=False, remove_ban=False):
    """Очищает локальные структуры одного чата внутри mod_data без немедленного сохранения."""
    uid_str = str(user_id).strip()
    cands = normalize_chat_candidates(chat_id) + [str(chat_id).strip()]
    if remove_captcha:
        pending_map = mod_data.get("pending_captcha", {})
        for cand in cands:
            entry = pending_map.pop(f"{cand}_{uid_str}", None)
            if isinstance(entry, dict):
                for msg_key in ("greet_msg_id", "remind_msg_id"):
                    mid = entry.get(msg_key)
                    if mid:
                        try:
                            api("deleteMessage", chat_id=chat_id, message_id=mid)
                        except Exception:
                            pass
    if remove_mute:
        for cand in cands:
            m_map = mod_data.get("chat_mutes", {}).get(cand)
            if isinstance(m_map, dict):
                m_map.pop(uid_str, None)
    if remove_ban:
        for cand in cands:
            b_map = mod_data.get("chat_bans", {}).get(cand)
            if isinstance(b_map, dict):
                b_map.pop(uid_str, None)


def _has_chat_entry(mod_data, map_name, chat_id, user_id):
    """Проверяет наличие записи пользователя в chat_bans или chat_mutes."""
    uid_str = str(user_id).strip()
    bucket_root = mod_data.get(map_name, {})
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        sub = bucket_root.get(cand)
        if isinstance(sub, dict) and uid_str in sub:
            return True
    return False


def _to_api_chat_id(cid_str):
    """Преобразует строковый ID чата в int для Telegram Bot API, если возможно."""
    try:
        return int(cid_str)
    except (TypeError, ValueError):
        return cid_str


def propagate_network_punishment(action, source_chat_id, target_id, target_name, actor_id, actor_rank, actor_disp, reason, until_ts, mod_data=None):
    """Синхронизирует бан или мут по всем остальным чатам активной сетки."""
    if mod_data is None:
        mod_data = load_mod_data()
    if not is_chat_in_network(source_chat_id, mod_data):
        return {"in_network": False, "synced": 0, "skipped_rank": 0, "total_peers": 0}

    uid_str = str(target_id).strip()
    now = int(time.time())
    src_title = _get_chat_title_from_data(mod_data, source_chat_id)
    record = {
        "name": target_name or f"ID:{uid_str}",
        "reason": reason or "Не указана",
        "by": actor_disp or "Модератор",
        "by_id": str(actor_id or ""),
        "actor_rank": int(actor_rank),
        "source_chat": str(source_chat_id),
        "source_title": src_title,
        "until": int(until_ts or 0),
        "time": now,
    }
    bucket_name = "network_bans" if action == "ban" else "network_mutes"
    mod_data.setdefault(bucket_name, {})[uid_str] = record
    if action == "ban":
        mod_data.get("network_mutes", {}).pop(uid_str, None)

    target_uname = _get_verified_username(target_id)
    target_link = format_user_link(target_id, target_name)
    actor_link = format_user_link(actor_id, actor_disp)
    reason_html = html_escape(record["reason"])
    peers = get_network_chat_ids(mod_data, exclude_chat_id=source_chat_id)
    synced = 0
    skipped_rank = 0
    pending_logs = []

    for peer_cid in peers:
        peer_api_cid = _to_api_chat_id(peer_cid)
        if not _can_punish_in_peer_chat(peer_api_cid, target_id, target_uname, actor_rank):
            skipped_rank += 1
            continue
        if action == "ban":
            ban_kw = {"chat_id": peer_api_cid, "user_id": target_id}
            if int(until_ts or 0) > 0:
                ban_kw["until_date"] = max(now + 35, int(until_ts))
            res = api("banChatMember", **ban_kw)
            if res.get("ok"):
                _clear_chat_entry_local(mod_data, peer_api_cid, target_id, remove_captcha=True, remove_mute=True)
                mod_data.setdefault("chat_bans", {}).setdefault(str(peer_api_cid), {})[uid_str] = {
                    "name": record["name"],
                    "reason": f"[Сетка: {src_title}] {record['reason']}",
                    "by": record["by"],
                    "until": ban_kw.get("until_date", 0),
                    "time": now,
                }
                synced += 1
                pending_logs.append((peer_api_cid, f"🕸 <b>Сетка → Бан:</b> {target_link} (<code>{uid_str}</code>)\nИсточник: <b>{html_escape(src_title)}</b> ({actor_link})\nПричина: {reason_html}"))
        else:
            mute_until = max(now + 35, int(until_ts)) if int(until_ts or 0) > 0 else 0
            res = api("restrictChatMember", chat_id=peer_api_cid, user_id=target_id, until_date=mute_until, permissions=_full_mute_permissions())
            if res.get("ok"):
                _clear_chat_entry_local(mod_data, peer_api_cid, target_id, remove_captcha=True)
                mod_data.setdefault("chat_mutes", {}).setdefault(str(peer_api_cid), {})[uid_str] = {
                    "name": record["name"],
                    "reason": f"[Сетка: {src_title}] {record['reason']}",
                    "by": record["by"],
                    "until": mute_until,
                    "time": now,
                }
                synced += 1
                pending_logs.append((peer_api_cid, f"🕸 <b>Сетка → Мут:</b> {target_link} (<code>{uid_str}</code>)\nИсточник: <b>{html_escape(src_title)}</b> ({actor_link})\nПричина: {reason_html}"))

    save_mod_data(mod_data)
    for log_cid, log_txt in pending_logs:
        send_mod_log(log_cid, log_txt)
    return {"in_network": True, "synced": synced, "skipped_rank": skipped_rank, "total_peers": len(peers)}


def propagate_network_clear(action, source_chat_id, target_id, actor_rank, actor_link, mod_data=None):
    """Снимает сетевой бан/мут и очищает его во всех чатах сетки."""
    if mod_data is None:
        mod_data = load_mod_data()
    if not is_chat_in_network(source_chat_id, mod_data):
        return {"in_network": False, "was_in_net": False, "cleared": 0}

    uid_str = str(target_id).strip()
    bucket_name = "network_bans" if action == "unban" else "network_mutes"
    removed_net = mod_data.get(bucket_name, {}).pop(uid_str, None)
    was_in_net = removed_net is not None
    target_uname = _get_verified_username(target_id)
    t_name = (removed_net.get("name") if isinstance(removed_net, dict) else None) or _lookup_display_name(mod_data, uid_str)
    target_link = format_user_link(target_id, t_name)
    src_title = _get_chat_title_from_data(mod_data, source_chat_id)
    peers = get_network_chat_ids(mod_data, exclude_chat_id=source_chat_id)
    cleared = 0
    pending_logs = []

    for peer_cid in peers:
        peer_api_cid = _to_api_chat_id(peer_cid)
        if not _can_punish_in_peer_chat(peer_api_cid, target_id, target_uname, actor_rank):
            continue
        if action == "unban":
            had_local = _has_chat_entry(mod_data, "chat_bans", peer_api_cid, target_id)
            if not had_local and not was_in_net:
                continue
            res = api("unbanChatMember", chat_id=peer_api_cid, user_id=target_id, only_if_banned=True)
            if res.get("ok"):
                _clear_chat_entry_local(mod_data, peer_api_cid, target_id, remove_ban=True)
                if had_local or was_in_net:
                    cleared += 1
                    pending_logs.append((peer_api_cid, f"🕸 <b>Сетка → Разбан:</b> {target_link} (<code>{uid_str}</code>)\nИсточник: <b>{html_escape(src_title)}</b> ({actor_link})"))
        else:
            had_local = _has_chat_entry(mod_data, "chat_mutes", peer_api_cid, target_id)
            if not had_local:
                continue
            res = api("restrictChatMember", chat_id=peer_api_cid, user_id=target_id, permissions=get_chat_default_permissions(peer_api_cid))
            if res.get("ok"):
                _clear_chat_entry_local(mod_data, peer_api_cid, target_id, remove_captcha=True, remove_mute=True)
                cleared += 1
                pending_logs.append((peer_api_cid, f"🕸 <b>Сетка → Размут:</b> {target_link} (<code>{uid_str}</code>)\nИсточник: <b>{html_escape(src_title)}</b> ({actor_link})"))

    save_mod_data(mod_data)
    for log_cid, log_txt in pending_logs:
        send_mod_log(log_cid, log_txt)
    return {"in_network": True, "was_in_net": was_in_net, "cleared": cleared}


def _format_network_sync_note(sync_info, kind_label):
    """Формирует краткую строку статуса синхронизации по сетке."""
    if not sync_info or not sync_info.get("in_network"):
        return ""
    synced = sync_info.get("synced", 0)
    skipped = sync_info.get("skipped_rank", 0)
    note = f"\n🕸 <b>Сетка:</b> внесено в {kind_label} сетки"
    if synced > 0:
        note += f", продублировано ещё в <b>{synced}</b> чатах"
    if skipped > 0:
        note += f" (пропущено по рангу: {skipped})"
    return note


def enforce_network_punishment_for_user(chat_id, user_id, username=None, first_name=None, thread_id=None, mod_data=None, announce=True):
    """Проверяет сетевой бан/мут для участника в чате сетки и немедленно применяет наказание. Возвращает 'ban', 'mute' или None."""
    if mod_data is None:
        mod_data = load_mod_data()
    if not is_chat_in_network(chat_id, mod_data):
        return None
    net_ban = get_active_network_record("network_bans", user_id, mod_data)
    net_mute = None if net_ban else get_active_network_record("network_mutes", user_id, mod_data)
    kind = "ban" if net_ban else ("mute" if net_mute else None)
    rec = net_ban or net_mute
    if not kind or not rec:
        return None
    if not _can_punish_in_peer_chat(chat_id, user_id, username, rec.get("actor_rank", RANK_ADMIN)):
        return None

    uid_str = str(user_id).strip()
    api_uid = int(uid_str) if uid_str.lstrip("-").isdigit() else user_id
    now = int(time.time())
    u_name = first_name or rec.get("name") or (f"@{username.lstrip('@')}" if username else f"ID:{uid_str}")
    u_link = format_user_link(user_id, u_name)
    src_title = html_escape(rec.get("source_title") or "Сетка")
    reason_txt = rec.get("reason") or "Нарушение в сетке чатов"
    reason_html = html_escape(reason_txt)
    until_raw = int(rec.get("until") or 0)
    api_until = max(now + 35, until_raw) if until_raw > 0 else 0

    if kind == "ban":
        already_local = _has_chat_entry(mod_data, "chat_bans", chat_id, user_id)
        ban_kw = {"chat_id": chat_id, "user_id": api_uid}
        if api_until > 0:
            ban_kw["until_date"] = api_until
        res = api("banChatMember", **ban_kw)
        if not res.get("ok"):
            return None
        _clear_chat_entry_local(mod_data, chat_id, user_id, remove_captcha=True, remove_mute=True)
        mod_data.setdefault("chat_bans", {}).setdefault(str(chat_id), {})[uid_str] = {
            "name": u_name,
            "reason": f"[Сетка: {rec.get('source_title') or 'сетка'}] {reason_txt}",
            "by": rec.get("by") or "Сетка",
            "until": api_until,
            "time": now,
        }
        save_mod_data(mod_data)
        cd_key = f"{chat_id}_{uid_str}_ban"
        if announce and (not already_local or now - _NETWORK_ANNOUNCE_COOLDOWN.get(cd_key, 0) > 30):
            _NETWORK_ANNOUNCE_COOLDOWN[cd_key] = now
            send_group_msg(
                chat_id,
                f"🕸 {u_link} заблокирован по <b>сетке чатов</b>.\n📍 <b>Источник:</b> {src_title}\n📝 <b>Причина:</b> {reason_html}",
                thread_id=thread_id,
            )
            send_mod_log(chat_id, f"🕸 <b>Сетка → Авто-бан:</b> {u_link} (<code>{uid_str}</code>)\nИсточник: {src_title}\nПричина: {reason_html}")
        return "ban"

    already_local = _has_chat_entry(mod_data, "chat_mutes", chat_id, user_id)
    res = api("restrictChatMember", chat_id=chat_id, user_id=api_uid, until_date=api_until, permissions=_full_mute_permissions())
    if not res.get("ok"):
        return None
    _clear_chat_entry_local(mod_data, chat_id, user_id, remove_captcha=True)
    mod_data.setdefault("chat_mutes", {}).setdefault(str(chat_id), {})[uid_str] = {
        "name": u_name,
        "reason": f"[Сетка: {rec.get('source_title') or 'сетка'}] {reason_txt}",
        "by": rec.get("by") or "Сетка",
        "until": api_until,
        "time": now,
    }
    save_mod_data(mod_data)
    cd_key = f"{chat_id}_{uid_str}_mute"
    if announce and (not already_local or now - _NETWORK_ANNOUNCE_COOLDOWN.get(cd_key, 0) > 30):
        _NETWORK_ANNOUNCE_COOLDOWN[cd_key] = now
        term_str = f" (осталось {format_duration(until_raw - now)})" if until_raw > now else ""
        send_group_msg(
            chat_id,
            f"🕸 {u_link} ограничен по <b>сетке чатов</b>{term_str}.\n📍 <b>Источник:</b> {src_title}\n📝 <b>Причина:</b> {reason_html}",
            thread_id=thread_id,
        )
        send_mod_log(chat_id, f"🕸 <b>Сетка → Авто-мут:</b> {u_link} (<code>{uid_str}</code>)\nИсточник: {src_title}\nПричина: {reason_html}")
    return "mute"


def send_mod_log(chat_id, text_html):
    """Отправляет запись о действии модерации в привязанный лог-топик/чат, если он включён."""
    mod_data = load_mod_data()
    mod_logs = mod_data.get("mod_logs", {})
    target = None
    for cand in normalize_chat_candidates(chat_id):
        if cand in mod_logs:
            target = mod_logs[cand]
            break
    if not isinstance(target, dict) or not target.get("chat_id"):
        return
    try:
        send_group_msg(
            target["chat_id"],
            f"📋 <b>Модлог</b>\n{text_html}",
            thread_id=target.get("thread_id"),
        )
    except Exception as e:
        print(f"[WARN] send_mod_log error: {e}")


def cleanup_expired_captchas(timeout_sec=1800):
    """Кикает участников, не прошедших капчу за 30 минут, и чистит зависшие приветствия."""
    mod_data = load_mod_data()
    pending_map = mod_data.get("pending_captcha", {})
    if not pending_map:
        return 0

    now = time.time()
    expired_keys = [
        k for k, v in list(pending_map.items())
        if isinstance(v, dict) and (now - float(v.get("time", now))) >= timeout_sec
    ]
    if not expired_keys:
        return 0

    cleaned = 0
    for key in expired_keys:
        entry = pending_map.pop(key, None)
        cleaned += 1
        if not isinstance(entry, dict):
            continue
        cid = entry.get("chat_id")
        uid = entry.get("user_id")
        if cid:
            for msg_key in ("greet_msg_id", "remind_msg_id"):
                mid = entry.get(msg_key)
                if mid:
                    try:
                        api("deleteMessage", chat_id=cid, message_id=mid)
                    except Exception:
                        pass
        if cid and uid and not is_creator_user(uid):
            try:
                cm = api("getChatMember", chat_id=cid, user_id=uid)
                cm_res = cm.get("result", {}) if cm.get("ok") else {}
                status = cm_res.get("status")
                # Кикаем только если пользователь всё ещё в группе и остаётся ограниченным (не размучен админом)
                if status == "restricted" and cm_res.get("is_member", True) and not cm_res.get("can_send_messages", False):
                    res_ban = api("banChatMember", chat_id=cid, user_id=uid)
                    if res_ban.get("ok"):
                        api("unbanChatMember", chat_id=cid, user_id=uid)
                        fname = entry.get("first_name") or f"ID:{uid}"
                        send_mod_log(
                            cid,
                            f"⏱ <b>Авто-кик по капче:</b> {format_user_link(uid, fname)} (<code>{uid}</code>) не прошёл проверку за 30 мин.",
                        )
            except Exception as e:
                print(f"[WARN] cleanup_expired_captchas error: {e}")

    save_mod_data(mod_data)
    return cleaned


def handle_new_chat_members(chat_id, new_members, message_id=None, message_thread_id=None, force=False):
    """Ограничивает нового участника и отправляет сообщение-помощник с кнопкой проверки."""
    if not is_chat_whitelisted(chat_id):
        return

    mod_data = load_mod_data()
    is_pinned, pinned_thread = get_pinned_welcome_topic(mod_data, chat_id)
    target_thread = pinned_thread if is_pinned else message_thread_id
    changed = False
    now = time.time()

    for member in new_members:
        if member.get("is_bot"):
            continue
        uid = member.get("id")
        if not uid:
            continue
        first_name = member.get("first_name") or member.get("username") or "Новичок"

        # Создателя и модераторов группы никогда не ограничиваем и не вызываем для них капчу
        if is_creator_user(uid, member.get("username")) or get_user_chat_rank(chat_id, uid, member.get("username")) >= RANK_MODER:
            print(f"[CAPTCHA] Skipping staff/creator {uid} ({first_name}) in chat {chat_id}")
            continue

        has_net_ban = get_active_network_record("network_bans", uid, mod_data) is not None
        if has_net_ban or not force or not _has_chat_entry(mod_data, "chat_mutes", chat_id, uid):
            if enforce_network_punishment_for_user(chat_id, uid, member.get("username"), first_name, thread_id=target_thread, mod_data=mod_data, announce=True):
                mod_data = load_mod_data()
                continue

        key = f"{chat_id}_{uid}"
        existing = mod_data.get("pending_captcha", {}).get(key)
        # Дедупликация: Telegram часто шлёт и new_chat_members, и chat_member подряд
        if not force and isinstance(existing, dict) and (now - float(existing.get("time", 0))) < 60:
            print(f"[CAPTCHA] Dedup skipped for {uid} in chat {chat_id}")
            continue

        if isinstance(existing, dict) and existing.get("greet_msg_id"):
            try:
                api("deleteMessage", chat_id=chat_id, message_id=existing["greet_msg_id"])
            except Exception:
                pass

        print(f"[CAPTCHA] Restricting new member {uid} ({first_name}) in chat {chat_id}, thread: {target_thread}")
        api(
            "restrictChatMember",
            chat_id=chat_id,
            user_id=uid,
            permissions={
                "can_send_messages": False,
                "can_send_audios": False,
                "can_send_documents": False,
                "can_send_photos": False,
                "can_send_videos": False,
                "can_send_video_notes": False,
                "can_send_voice_notes": False,
                "can_send_polls": False,
                "can_send_other_messages": False,
                "can_add_web_page_previews": False,
            },
        )

        verify_url = f"https://t.me/{get_bot_username()}?start=verify_{chat_id}"
        keyboard = {
            "inline_keyboard": [
                [{"text": "🚪 Пройти капчу", "url": verify_url}]
            ]
        }
        text = (
            f"👋 <b>Добро пожаловать, {format_user_link(uid, first_name)}!</b>"
            "\n\n"
            "Открой помощника: он может решить частую проблему или сразу провести входную проверку."
            "\n\n"
            "⏳ <b>На вход и проверку даётся 30 минут.</b>"
        )

        res = send_group_msg(chat_id, text, thread_id=target_thread, keyboard=keyboard)
        greet_msg_id = res.get("result", {}).get("message_id") if res.get("ok") else None

        if "pending_captcha" not in mod_data:
            mod_data["pending_captcha"] = {}
        mod_data["pending_captcha"][key] = {
            "chat_id": chat_id,
            "user_id": uid,
            "first_name": first_name,
            "greet_msg_id": greet_msg_id,
            "time": now,
        }
        changed = True

    if changed:
        save_mod_data(mod_data)


def handle_chat_member_update(cm):
    """Событие изменения участника (вход через канал, инвайт, сообщество, перезаход)."""
    old_cm = cm.get("old_chat_member", {})
    new_cm = cm.get("new_chat_member", {})
    from_u = cm.get("from", {})

    # Гарантированно фиксируем всех участников события в базе и кэше бота одним пакетом
    register_known_users_batch((new_cm.get("user"), old_cm.get("user"), from_u))

    chat = cm.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "")
    if chat_type not in ("group", "supergroup"):
        return

    if not is_chat_whitelisted(chat_id):
        return

    old_status = old_cm.get("status")
    new_status = new_cm.get("status")
    old_is_member = _member_in_chat(old_cm)
    new_is_member = _member_in_chat(new_cm)
    new_user = new_cm.get("user", {})

    if not new_user or new_user.get("is_bot"):
        return

    uid = new_user.get("id")
    # Инвалидируем кэш прав при смене статуса администратора
    if old_status != new_status and ("administrator" in (old_status, new_status) or "creator" in (old_status, new_status)):
        _CHAT_ADMINS_CACHE.pop(str(chat_id).strip(), None)
        _ADMIN_CACHE.pop(f"{chat_id}_{uid}", None)

    if is_creator_user(uid, new_user.get("username")) or get_user_chat_rank(chat_id, uid, new_user.get("username")) >= RANK_MODER:
        clear_user_pending_captcha(chat_id, uid)
        clear_chat_mute(chat_id, uid)
        return

    print(f"[CHAT_MEMBER] Chat {chat_id}: user {uid} ({new_user.get('first_name')}) status {old_status} (member={old_is_member}) -> {new_status} (member={new_is_member})")

    # Если участник покинул чат или был разбанен в интерфейсе TG — чистим кэши
    bot_id = get_bot_info().get("id")
    is_manual_tg_actor = bool(from_u) and not from_u.get("is_bot") and (not bot_id or str(from_u.get("id")) != str(bot_id))
    if new_status in ("left", "kicked") or (old_is_member and not new_is_member):
        clear_user_pending_captcha(chat_id, uid)
        clear_chat_mute(chat_id, uid)
        if old_status == "kicked" and new_status != "kicked":
            clear_chat_ban(chat_id, uid)
            if is_manual_tg_actor and is_chat_in_network(chat_id):
                actor_id = from_u.get("id")
                actor_rank = max(RANK_ADMIN, get_user_chat_rank(chat_id, actor_id, from_u.get("username")))
                actor_link = format_user_link(actor_id, format_user_display(from_u, actor_id))
                propagate_network_clear("unban", chat_id, uid, actor_rank, actor_link)
        return

    # Если участник уже был в чате и админ вручную снял ограничения в интерфейсе Telegram —
    # снимаем pending_captcha и удаляем приветствие, чтобы его сообщения не удалялись!
    if old_is_member and new_is_member:
        if new_status in ("creator", "administrator", "member") or (
            new_status == "restricted" and new_cm.get("can_send_messages") is True
        ):
            mod_data_cur = load_mod_data()
            had_local_mute = _has_chat_entry(mod_data_cur, "chat_mutes", chat_id, uid)
            has_net_mute = get_active_network_record("network_mutes", uid, mod_data_cur) is not None
            if is_manual_tg_actor and (had_local_mute or has_net_mute) and is_chat_in_network(chat_id, mod_data_cur):
                actor_id = from_u.get("id")
                actor_rank = max(RANK_MODER, get_user_chat_rank(chat_id, actor_id, from_u.get("username")))
                actor_link = format_user_link(actor_id, format_user_display(from_u, actor_id))
                propagate_network_clear("unmute", chat_id, uid, actor_rank, actor_link, mod_data=mod_data_cur)
            clear_user_pending_captcha(chat_id, uid)
            clear_chat_mute(chat_id, uid)
        return

    # Участника раньше не было в чате, а теперь он вошёл — проверяем сетку и запускаем капчу
    was_not_in_chat = not old_is_member
    is_now_in_chat = new_is_member

    if was_not_in_chat and is_now_in_chat:
        mod_data = load_mod_data()
        if enforce_network_punishment_for_user(chat_id, uid, new_user.get("username"), new_user.get("first_name"), mod_data=mod_data, announce=True):
            return
        key = f"{chat_id}_{uid}"
        existing = mod_data.get("pending_captcha", {}).get(key)
        is_recent_same_join = isinstance(existing, dict) and (time.time() - float(existing.get("time", 0))) < 60
        if not is_recent_same_join:
            handle_new_chat_members(chat_id, [new_user], force=False)
        return


def handle_my_chat_member_update(mcm):
    """Событие добавления или изменения прав самого бота в чате."""
    inviter = mcm.get("from", {})
    if inviter and not inviter.get("is_bot") and inviter.get("id"):
        register_known_user(inviter.get("id"), inviter.get("username"), format_user_display(inviter))

    chat = mcm.get("chat", {})
    chat_id = chat.get("id")
    chat_title = chat.get("title") or chat.get("username") or str(chat_id)
    chat_type = chat.get("type", "")
    old_status = (mcm.get("old_chat_member") or {}).get("status")
    new_cm = mcm.get("new_chat_member", {})
    new_status = new_cm.get("status")

    if chat_type in ("group", "supergroup"):
        if new_status in ("member", "administrator"):
            if not is_chat_whitelisted(chat_id):
                inviter_name = format_user_display(inviter, inviter.get("id"))
                inviter_id = inviter.get("id")
                send_message(
                    CREATOR_ID,
                    f"🔔 <b>Бот добавлен в новую группу:</b>\n"
                    f"• Название: <b>{html_escape(chat_title)}</b>\n"
                    f"• ID чата: <code>{chat_id}</code>\n"
                    f"• Добавил: {format_user_link(inviter_id, inviter_name)} (<code>{inviter_id}</code>)\n\n"
                    f"➕ Добавить группу в белый список?",
                    html=True,
                    keyboard={
                        "inline_keyboard": [
                            [{"text": f"➕ Добавить {chat_title[:20]} в вайтлист", "callback_data": f"add_chat:{chat_id}"}]
                        ]
                    },
                )
            elif old_status in ("left", "kicked", None):
                send_group_msg(
                    chat_id,
                    f"👋 SporeTD Bot активен в чате <b>{html_escape(chat_title)}</b>!\n"
                    f"Напишите <code>помощь</code> или <code>команды</code> для списка возможностей.",
                )


def _check_captcha_network_block(callback, target_chat_id, target_user_id, pm_chat_id, message_id):
    """Не даёт обойти сетевой бан/мут через прохождение капчи."""
    cb_u = callback.get("from", {}) or {}
    net_act = enforce_network_punishment_for_user(
        target_chat_id,
        target_user_id,
        cb_u.get("username"),
        cb_u.get("first_name"),
        announce=True,
    )
    if not net_act:
        return False
    clear_user_pending_captcha(target_chat_id, target_user_id)
    if net_act == "ban":
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⛔ Вы заблокированы в сетке чатов.", show_alert=True)
        api("editMessageText", chat_id=pm_chat_id, message_id=message_id, text="⛔ Доступ в группу закрыт: вы заблокированы в сетке чатов.")
    else:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="🔇 Проверка пройдена, но активен мут в сетке.", show_alert=True)
        api("editMessageText", chat_id=pm_chat_id, message_id=message_id, text="✅ Проверка пройдена, но ограничения сохранены (активен мут в сетке чатов).")
    return True


def handle_captcha_callback(callback):
    """Снимает ограничения после нажатия старой кнопки капчи (обратная совместимость)."""
    callback_id = callback.get("id")
    user_id = callback.get("from", {}).get("id")
    chat_id = callback.get("message", {}).get("chat", {}).get("id")
    message_id = callback.get("message", {}).get("message_id")
    data = callback.get("data", "")

    target_chat = data.replace("verify_pass_", "").strip()
    try:
        target_chat_id = int(target_chat)
    except ValueError:
        target_chat_id = target_chat

    if not is_user_pending_captcha(target_chat_id, user_id):
        api("answerCallbackQuery", callback_query_id=callback_id, text="ℹ️ Эта проверка уже неактуальна.", show_alert=True)
        return

    if _check_captcha_network_block(callback, target_chat_id, user_id, chat_id, message_id):
        return

    api(
        "restrictChatMember",
        chat_id=target_chat_id,
        user_id=user_id,
        permissions=get_chat_default_permissions(target_chat_id),
    )

    clear_user_pending_captcha(target_chat_id, user_id)

    api("answerCallbackQuery", callback_query_id=callback_id, text="Проверка пройдена! Чат разблокирован.")
    api(
        "editMessageText",
        chat_id=chat_id,
        message_id=message_id,
        text=(
            "✅ *Проверка успешно пройдена!*\n\n"
            "Ограничения в группе сняты — добро пожаловать в чат!"
        ),
        parse_mode="Markdown",
    )


def send_group_msg(chat_id, text, thread_id=None, reply_to=None, html=True, markdown=False, **kwargs):
    """Отправляет сообщение в группу с поддержкой топиков, HTML-разметки и фоллбэками (в т.ч. при закрытой теме)."""
    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if html:
        payload["parse_mode"] = "HTML"
    elif markdown:
        payload["parse_mode"] = "Markdown"
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if thread_id:
        payload["message_thread_id"] = thread_id
    if "keyboard" in kwargs:
        kb_val = kwargs.pop("keyboard")
        if kb_val is not None:
            payload["reply_markup"] = kb_val
    payload.update(kwargs)
    res = api("sendMessage", **payload)
    if not res.get("ok"):
        desc = res.get("description", "").lower()
        print(f"[GROUP_MSG] Initial send error (thread={thread_id}, reply={reply_to}): {res}")
        if any(k in desc for k in ("reply", "replied")) and "not found" in desc:
            payload.pop("reply_to_message_id", None)
            res = api("sendMessage", **payload)
            desc = res.get("description", "").lower()
        if not res.get("ok") and "can't parse entities" in desc:
            payload.pop("parse_mode", None)
            if html:
                payload["text"] = strip_html_tags(text)
            res = api("sendMessage", **payload)
            desc = res.get("description", "").lower()
        topic_err_markers = (
            "thread not found",
            "message thread not found",
            "top_message",
            "topic_closed",
            "topic closed",
            "topic_deleted",
            "topic deleted",
            "message_thread_id",
        )
        if not res.get("ok") and thread_id and any(k in desc for k in topic_err_markers):
            payload.pop("message_thread_id", None)
            res = api("sendMessage", **payload)
            if not res.get("ok") and payload.get("reply_to_message_id"):
                payload.pop("reply_to_message_id", None)
                res = api("sendMessage", **payload)
            if not res.get("ok") and "can't parse entities" in res.get("description", "").lower():
                payload.pop("parse_mode", None)
                if html:
                    payload["text"] = strip_html_tags(text)
                res = api("sendMessage", **payload)
            print(f"[GROUP_MSG] Fallback to chat root: {res.get('ok')}")
    return res


def _full_unrestrict_permissions():
    return {
        "can_send_messages": True,
        "can_send_audios": True,
        "can_send_documents": True,
        "can_send_photos": True,
        "can_send_videos": True,
        "can_send_video_notes": True,
        "can_send_voice_notes": True,
        "can_send_polls": True,
        "can_send_other_messages": True,
        "can_add_web_page_previews": True,
    }


def _full_mute_permissions():
    return {
        "can_send_messages": False,
        "can_send_audios": False,
        "can_send_documents": False,
        "can_send_photos": False,
        "can_send_videos": False,
        "can_send_video_notes": False,
        "can_send_voice_notes": False,
        "can_send_polls": False,
        "can_send_other_messages": False,
        "can_add_web_page_previews": False,
    }


def get_chat_default_permissions(chat_id):
    """Возвращает права чата по умолчанию, чтобы размут/капча возвращали статус member."""
    cid_str = str(chat_id).strip()
    now = time.time()
    cached = _CHAT_PERMS_CACHE.get(cid_str)
    if cached and (now - cached[1]) < 60:
        return dict(cached[0])
    try:
        cinfo = api("getChat", chat_id=chat_id)
        if cinfo.get("ok") and isinstance(cinfo.get("result", {}).get("permissions"), dict):
            chat_perms = cinfo["result"]["permissions"]
            if chat_perms.get("can_send_messages", True):
                merged = dict(chat_perms)
                merged["can_send_messages"] = True
                _CHAT_PERMS_CACHE[cid_str] = (merged, now)
                return dict(merged)
    except Exception:
        pass
    mod_data = load_mod_data()
    for cand in normalize_chat_candidates(chat_id) + [cid_str]:
        saved = mod_data.get("saved_chat_perms", {}).get(cand)
        if isinstance(saved, dict) and saved:
            merged = dict(saved)
            merged["can_send_messages"] = True
            return merged
    return _full_unrestrict_permissions()


def _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id):
    """Возвращает корректное имя модератора (с учётом анонимного админа группы)."""
    if sender_chat_id is not None and str(sender_chat_id) == str(chat_id):
        sc_title = (message.get("sender_chat") or {}).get("title")
        return sc_title or "Администратор группы"
    return format_user_display(sender, sender_id)


def _handle_warns_query(message, args, chat_id, sender_id, actor_rank, actor_disp, reply_to, msg_reply):
    """Обрабатывает запрос списка предупреждений (варны / мои варны)."""
    mod_data = load_mod_data()
    has_explicit_target = bool(args) or any(
        ent.get("type") == "text_mention"
        for ent in (list(message.get("entities", [])) + list(message.get("caption_entities", [])))
    )
    target_id, target_name, _, err = resolve_command_target(message, args, chat_id)
    if not target_id and (has_explicit_target or reply_to is not None):
        msg_reply(err or "⚠️ Не удалось определить пользователя.")
        return
    check_uid = target_id if target_id else sender_id
    check_name = target_name if target_id else actor_disp
    is_self = str(check_uid) == str(sender_id)
    if not is_self and actor_rank < RANK_MODER:
        msg_reply("⛔ Просмотр чужих предупреждений доступен от ранга 🛡 Модер.")
        return

    warn_key = f"{chat_id}_{check_uid}"
    current_warns = mod_data.get("warns", {}).get(warn_key, 0)
    history = mod_data.get("warn_history", {}).get(warn_key, [])
    link = format_user_link(check_uid, check_name)

    if current_warns <= 0:
        msg_reply("✅ У вас нет активных предупреждений." if is_self else f"✅ У пользователя {link} нет активных предупреждений.")
        return

    header = (
        f"⚠️ У вас <b>{current_warns}/3</b> активных предупреждений:"
        if is_self
        else f"⚠️ У пользователя {link} сейчас <b>{current_warns}/3</b> активных предупреждений:"
    )
    lines = [header]
    for idx, item in enumerate(history[-3:], 1):
        w_reason = html_escape(item.get("reason") or "Не указана")
        w_ts = item.get("time")
        date_str = time.strftime("%d.%m %H:%M", time.localtime(w_ts)) if w_ts else ""
        lines.append(f"{idx}. {w_reason}" + (f" ({date_str})" if date_str else ""))
    msg_reply("\n".join(lines))


def handle_warnlist_command(message):
    """Показывает список всех участников с активными варнами в чате (варнлист)."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_MODER:
        send_group_msg(chat_id, "⛔ Просмотр варнлиста доступен от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
        return

    mod_data = load_mod_data()
    prefixes = [f"{cand}_" for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]]
    active = {}
    for w_key, cnt in mod_data.get("warns", {}).items():
        if not cnt or cnt <= 0:
            continue
        for pref in prefixes:
            if str(w_key).startswith(pref):
                uid = str(w_key)[len(pref):]
                if uid and uid not in active:
                    active[uid] = (int(cnt), w_key)
                break

    if not active:
        send_group_msg(chat_id, "📋 Активных предупреждений в этом чате нет.", thread_id=thread_id, reply_to=message_id)
        return

    lines = [f"⚠️ <b>Варнлист чата ({len(active)}):</b>\n"]
    sorted_items = sorted(active.items(), key=lambda x: x[1][0], reverse=True)[:25]
    for uid, (cnt, w_key) in sorted_items:
        disp = _lookup_display_name(mod_data, uid)
        hist = mod_data.get("warn_history", {}).get(w_key, [])
        last_r = html_escape(hist[-1].get("reason") or "Не указана") if hist else "Не указана"
        lines.append(f"• {format_user_link(uid, disp)} (<code>{uid}</code>) — <b>{cnt}/3</b>\n  <i>Последний: {last_r}</i>")
    lines.append("\n<i>Снять варн:</i> <code>-варн @user</code> или <code>анварн @user</code>")
    send_group_msg(chat_id, "\n".join(lines), thread_id=thread_id, reply_to=message_id)


def _handle_del_command(chat_id, message_id, actor_rank, reply_to, msg_reply):
    """Удаление одного сообщения нарушителя с проверкой субординации."""
    if not reply_to:
        msg_reply("ℹ️ Ответьте на сообщение нарушителя командой <code>дел</code>")
        return
    del_target_u = reply_to.get("from", {})
    del_target_id = del_target_u.get("id")
    del_sender_chat_id = (reply_to.get("sender_chat") or {}).get("id")
    del_target_rank = get_user_chat_rank(
        chat_id,
        del_target_id,
        del_target_u.get("username"),
        sender_chat_id=del_sender_chat_id,
    )
    if del_target_rank == RANK_CREATOR:
        msg_reply("👑 Нельзя удалить сообщение Создателя.")
        return
    if actor_rank <= del_target_rank and actor_rank < RANK_CREATOR:
        msg_reply(f"⚠️ Вы не можете удалить сообщение участника с равным или более высоким рангом ({RANK_NAMES.get(del_target_rank, 'Участник')}).")
        return
    api("deleteMessage", chat_id=chat_id, message_id=reply_to.get("message_id"))
    api("deleteMessage", chat_id=chat_id, message_id=message_id)


def _apply_mute_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, duration, reason, reason_html, msg_reply, actor_id=None, actor_rank=RANK_MODER):
    """Применяет мут в группе и записывает в мутлист."""
    if duration is None:
        duration = 3600
    until_date = int(time.time()) + max(35, duration) if duration > 0 else 0
    res = api(
        "restrictChatMember",
        chat_id=chat_id,
        user_id=target_id,
        until_date=until_date,
        permissions=_full_mute_permissions(),
    )
    if not res.get("ok"):
        msg_reply(f"⚠️ Ошибка мута: {html_escape(res.get('description', 'Недостаточно прав'))}")
        return
    mod_data = load_mod_data()
    record_chat_mute(chat_id, target_id, target_name, reason, actor_disp, until_date, mod_data)
    sync_info = propagate_network_punishment(
        "mute", chat_id, target_id, target_name, actor_id, actor_rank, actor_disp, reason, until_date, mod_data=mod_data,
    )
    sync_note = _format_network_sync_note(sync_info, "муты")
    time_str = format_duration(duration)
    kb = {"inline_keyboard": [[{"text": "🔊 Размутить", "callback_data": f"m_unmute:{chat_id}:{target_id}"}]]}
    msg_reply(f"🔇 {target_link} замучен на <b>{time_str}</b>.\n📝 <b>Причина:</b> {reason_html}{sync_note}", keyboard=kb)
    send_mod_log(chat_id, f"🔇 <b>Мут</b> ({time_str}): {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}\nПричина: {reason_html}")


def _apply_ban_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, duration, reason, reason_html, msg_reply, actor_id=None, actor_rank=RANK_ADMIN):
    """Применяет бан в группе и сохраняет запись в банлист."""
    ban_kwargs = {"chat_id": chat_id, "user_id": target_id}
    if duration and duration > 0:
        ban_kwargs["until_date"] = int(time.time()) + max(35, duration)
    res = api("banChatMember", **ban_kwargs)
    if not res.get("ok"):
        msg_reply(f"⚠️ Ошибка бана: {html_escape(res.get('description', 'Недостаточно прав'))}")
        return
    mod_data = load_mod_data()
    clear_user_pending_captcha(chat_id, target_id, mod_data)
    clear_chat_mute(chat_id, target_id, mod_data)
    mod_data = load_mod_data()
    mod_data.setdefault("chat_bans", {}).setdefault(str(chat_id), {})[str(target_id)] = {
        "name": target_name,
        "reason": reason,
        "by": actor_disp,
        "until": ban_kwargs.get("until_date", 0),
        "time": int(time.time()),
    }
    save_mod_data(mod_data)
    sync_info = propagate_network_punishment(
        "ban", chat_id, target_id, target_name, actor_id, actor_rank, actor_disp, reason, ban_kwargs.get("until_date", 0), mod_data=mod_data,
    )
    sync_note = _format_network_sync_note(sync_info, "ЧС")
    time_str = format_duration(duration) if duration is not None else "навсегда"
    kb = {"inline_keyboard": [[{"text": "🔓 Разбанить", "callback_data": f"m_unban:{chat_id}:{target_id}"}]]}
    msg_reply(f"⛔ {target_link} заблокирован в группе (<b>{time_str}</b>).\n📝 <b>Причина:</b> {reason_html}{sync_note}", keyboard=kb)
    send_mod_log(chat_id, f"⛔ <b>Бан</b> ({time_str}): {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}\nПричина: {reason_html}")


def _apply_warn_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, reason, reason_html, msg_reply, actor_id=None, actor_rank=RANK_MODER):
    """Выдаёт предупреждение и автомут на 24ч при достижении 3/3."""
    mod_data = load_mod_data()
    warn_key = f"{chat_id}_{target_id}"
    mod_data.setdefault("warns", {})
    mod_data.setdefault("warn_history", {})
    current_warns = mod_data["warns"].get(warn_key, 0) + 1
    hist = mod_data["warn_history"].setdefault(warn_key, [])
    hist.append({"reason": reason, "by": actor_disp, "time": int(time.time())})
    if len(hist) > 10:
        del hist[:-10]

    if current_warns >= 3:
        until_date = int(time.time()) + 86400
        res_mute = api(
            "restrictChatMember",
            chat_id=chat_id,
            user_id=target_id,
            until_date=until_date,
            permissions=_full_mute_permissions(),
        )
        if res_mute.get("ok"):
            mod_data["warns"][warn_key] = 0
            mod_data["warn_history"].pop(warn_key, None)
            record_chat_mute(chat_id, target_id, target_name, f"3/3 варна: {reason}", actor_disp, until_date, mod_data)
            sync_info = propagate_network_punishment(
                "mute", chat_id, target_id, target_name, actor_id, actor_rank, actor_disp, f"3/3 варна: {reason}", until_date, mod_data=mod_data,
            )
            sync_note = _format_network_sync_note(sync_info, "муты")
            kb = {"inline_keyboard": [[{"text": "🔊 Размутить", "callback_data": f"m_unmute:{chat_id}:{target_id}"}]]}
            msg_reply(
                f"🚫 {target_link} получил предупреждение (<b>3/3</b>).\n\n"
                f"Лимит исчерпан — выдан мут на <b>24 ч.</b>!\n"
                f"📝 <b>Причина:</b> {reason_html}{sync_note}",
                keyboard=kb,
            )
            send_mod_log(chat_id, f"🚫 <b>Варн 3/3 → Мут 24 ч.:</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}\nПричина: {reason_html}")
        else:
            mod_data["warns"][warn_key] = 3
            save_mod_data(mod_data)
            msg_reply(
                f"⚠️ {target_link} получил предупреждение (<b>3/3</b>), но выдать авто-мут не удалось: "
                f"{html_escape(res_mute.get('description', 'нет прав'))}"
            )
        return

    mod_data["warns"][warn_key] = current_warns
    save_mod_data(mod_data)
    kb = {"inline_keyboard": [[{"text": "✅ Снять варн", "callback_data": f"m_unwarn:{chat_id}:{target_id}"}]]}
    msg_reply(f"⚠️ {target_link} получил предупреждение (<b>{current_warns}/3</b>).\n📝 <b>Причина:</b> {reason_html}", keyboard=kb)
    send_mod_log(chat_id, f"⚠️ <b>Варн ({current_warns}/3):</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}\nПричина: {reason_html}")


def _apply_unwarn_cmd(cmd, chat_id, target_id, target_link, actor_link, msg_reply, count=1):
    """Снимает 1/N варнов или обнуляет все варны участника."""
    mod_data = load_mod_data()
    warn_key = f"{chat_id}_{target_id}"
    current_warns = mod_data.get("warns", {}).get(warn_key, 0)
    if current_warns <= 0:
        msg_reply(f"ℹ️ У {target_link} нет активных предупреждений.")
        return

    remove_n = current_warns if cmd == "unwarn" else max(1, int(count or 1))
    new_warns = max(0, current_warns - remove_n)
    if new_warns <= 0:
        mod_data.get("warns", {}).pop(warn_key, None)
        mod_data.get("warn_history", {}).pop(warn_key, None)
        save_mod_data(mod_data)
        msg_reply(f"✅ С {target_link} сняты все предупреждения.")
        label = "Сброс всех варнов" if cmd == "unwarn" else f"Снятие варна (-{remove_n})"
    else:
        mod_data["warns"][warn_key] = new_warns
        hist = mod_data.get("warn_history", {}).get(warn_key)
        if isinstance(hist, list) and hist:
            del hist[-min(len(hist), remove_n):]
        save_mod_data(mod_data)
        msg_reply(f"✅ С {target_link} снято {remove_n} предупреждение (осталось <b>{new_warns}/3</b>).")
        label = f"Снятие варна (-{remove_n})"
    send_mod_log(chat_id, f"✅ <b>{label}:</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}")


def _validate_mod_target(chat_id, actor_rank, sender_id, sender_chat_id, target_id, msg_reply):
    """Проверяет иммунитеты бота, создателя, себя и субординацию рангов."""
    bot_id = get_bot_info().get("id")
    if bot_id and str(target_id) == str(bot_id):
        msg_reply("🤖 Нельзя применить команду к боту.")
        return False
    target_uname = _get_verified_username(target_id)
    if is_creator_user(target_id, target_uname):
        msg_reply("👑 Нельзя применить действие к Создателю.")
        return False
    target_rank = get_user_chat_rank(chat_id, target_id, target_uname)
    if target_rank == RANK_CREATOR:
        msg_reply("👑 Нельзя применить действие к Создателю.")
        return False
    if sender_chat_id is None and str(target_id) == str(sender_id):
        msg_reply("ℹ️ Нельзя применить это действие к самому себе.")
        return False
    if actor_rank <= target_rank and actor_rank < RANK_CREATOR:
        msg_reply(f"⚠️ Вы не можете наказать участника с равным или более высоким рангом ({RANK_NAMES.get(target_rank, 'Участник')}).")
        return False
    return True


def _execute_moderation_action(cmd, chat_id, target_id, target_name, target_link, actor_disp, actor_link, duration, reason, reason_html, msg_reply, unwarn_count=1, actor_id=None, actor_rank=RANK_MODER):
    """Исполняет подтверждённую команду модерации."""
    if cmd == "mute":
        _apply_mute_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, duration, reason, reason_html, msg_reply, actor_id=actor_id, actor_rank=actor_rank)
    elif cmd == "unmute":
        res = api("restrictChatMember", chat_id=chat_id, user_id=target_id, permissions=get_chat_default_permissions(chat_id))
        if res.get("ok"):
            mod_data = load_mod_data()
            clear_user_pending_captcha(chat_id, target_id, mod_data)
            clear_chat_mute(chat_id, target_id, mod_data)
            clear_info = propagate_network_clear("unmute", chat_id, target_id, actor_rank, actor_link, mod_data=mod_data)
            net_note = ""
            if clear_info.get("was_in_net") or clear_info.get("cleared", 0) > 0:
                extra_c = f", снят ещё в <b>{clear_info['cleared']}</b> чатах" if clear_info.get("cleared", 0) > 0 else ""
                net_note = f"\n🕸 <b>Сетка:</b> удалён из мутов сетки{extra_c}."
            msg_reply(f"🔊 С {target_link} сняты ограничения (размут).{net_note}")
            send_mod_log(chat_id, f"🔊 <b>Размут:</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}")
        else:
            msg_reply(f"⚠️ Ошибка размута: {html_escape(res.get('description', 'Недостаточно прав'))}")
    elif cmd == "ban":
        _apply_ban_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, duration, reason, reason_html, msg_reply, actor_id=actor_id, actor_rank=actor_rank)
    elif cmd == "unban":
        res = api("unbanChatMember", chat_id=chat_id, user_id=target_id, only_if_banned=True)
        if res.get("ok"):
            clear_chat_ban(chat_id, target_id)
            clear_info = propagate_network_clear("unban", chat_id, target_id, actor_rank, actor_link)
            net_note = ""
            if clear_info.get("was_in_net") or clear_info.get("cleared", 0) > 0:
                extra_c = f", снят ещё в <b>{clear_info['cleared']}</b> чатах" if clear_info.get("cleared", 0) > 0 else ""
                net_note = f"\n🕸 <b>Сетка:</b> исключён из ЧС сетки{extra_c}."
            msg_reply(f"✅ {target_link} разблокирован в группе.{net_note}")
            send_mod_log(chat_id, f"🔓 <b>Разбан:</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}")
        else:
            msg_reply(f"⚠️ Ошибка разбана: {html_escape(res.get('description', 'Не удалось'))}")
    elif cmd == "kick":
        res = api("banChatMember", chat_id=chat_id, user_id=target_id)
        if res.get("ok"):
            api("unbanChatMember", chat_id=chat_id, user_id=target_id)
            mod_data = load_mod_data()
            clear_user_pending_captcha(chat_id, target_id, mod_data)
            clear_chat_mute(chat_id, target_id, mod_data)
            msg_reply(f"🚪 {target_link} исключён из группы.\n📝 <b>Причина:</b> {reason_html}")
            send_mod_log(chat_id, f"🚪 <b>Кик:</b> {target_link} (<code>{target_id}</code>)\nМодератор: {actor_link}\nПричина: {reason_html}")
        else:
            msg_reply(f"⚠️ Ошибка кика: {html_escape(res.get('description', 'Недостаточно прав'))}")
    elif cmd == "warn":
        _apply_warn_cmd(chat_id, target_id, target_name, target_link, actor_disp, actor_link, reason, reason_html, msg_reply, actor_id=actor_id, actor_rank=actor_rank)
    elif cmd in ("unwarn_one", "unwarn"):
        _apply_unwarn_cmd(cmd, chat_id, target_id, target_link, actor_link, msg_reply, count=unwarn_count)


def handle_moderation_command(message, cmd, args, line1_arg_count=None, extra_reason=None, unwarn_count=1):
    """Обрабатывает команды модератора: мут, бан, кик, варн, -варн, анварн, варны, дел."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")
    reply_to = message.get("reply_to_message")
    if _is_topic_service_reply(reply_to, thread_id):
        reply_to = None

    def msg_reply(text, keyboard=None):
        return send_group_msg(chat_id, text, thread_id=thread_id, reply_to=message_id, keyboard=keyboard)

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    actor_disp = _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id)

    if cmd == "warns":
        _handle_warns_query(message, args, chat_id, sender_id, actor_rank, actor_disp, reply_to, msg_reply)
        return

    if cmd in ("ban", "unban") and actor_rank < RANK_ADMIN:
        msg_reply("⛔ Команда бана/разбана доступна только ⭐️ Админам и 👑 Создателю.")
        return
    if cmd not in ("ban", "unban") and actor_rank < RANK_MODER:
        msg_reply("⛔ Команда модерации доступна от ранга 🛡 Модер.")
        return

    if cmd == "del":
        _handle_del_command(chat_id, message_id, actor_rank, reply_to, msg_reply)
        return

    target_id, target_name, remaining_args, err = resolve_command_target(message, args, chat_id)
    if not target_id:
        msg_reply(err or "ℹ️ Ответьте на сообщение нарушителя или укажите: <code>команда @username</code>")
        return

    if not _validate_mod_target(chat_id, actor_rank, sender_id, sender_chat_id, target_id, msg_reply):
        return

    effective_l1 = max(0, line1_arg_count - (len(args) - len(remaining_args))) if line1_arg_count is not None else len(remaining_args)
    if cmd in ("mute", "ban"):
        duration, line1_reason = parse_duration_and_reason(remaining_args, first_line_count=effective_l1)
    else:
        duration = None
        line1_reason = " ".join(remaining_args).strip() or "Не указана"

    if extra_reason:
        reason = extra_reason.strip() or "Не указана" if line1_reason == "Не указана" else f"{line1_reason}\n{extra_reason.strip()}"
    else:
        reason = line1_reason

    target_link = format_user_link(target_id, target_name)
    actor_link = format_user_link(sender_id, actor_disp)
    _execute_moderation_action(
        cmd, chat_id, target_id, target_name, target_link, actor_disp, actor_link,
        duration, reason, html_escape(reason), msg_reply, unwarn_count=unwarn_count,
        actor_id=sender_id, actor_rank=actor_rank,
    )


def _collect_clean_candidates(same_topic, reply_to, filter_uid, thread_id, message_id, count):
    """Собирает список сообщений для пакетной чистки (-смс)."""
    if reply_to and not filter_uid:
        start_id = reply_to.get("message_id")
        candidates = [m for m in same_topic if start_id <= m["id"] <= message_id]
        if not any(m["id"] == start_id for m in candidates):
            rt_u = reply_to.get("from", {})
            candidates.insert(0, {
                "id": start_id,
                "thread_id": thread_id,
                "user_id": str(rt_u.get("id") or ""),
                "username": str(rt_u.get("username") or "").lower(),
                "sender_chat_id": str((reply_to.get("sender_chat") or {}).get("id") or ""),
            })
        return candidates[-count:] if count is not None else candidates
    limit = count if count is not None else 10
    return same_topic[-limit:] if same_topic else []


def handle_clean_messages(message, args):
    """Пакетная чистка последних сообщений (-смс [N] / -смс @user [N] / от реплая до текущего)."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")
    reply_to = message.get("reply_to_message")
    if _is_topic_service_reply(reply_to, thread_id):
        reply_to = None

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_ADMIN:
        send_group_msg(chat_id, "⛔ Массовая чистка чата (<code>-смс</code>) доступна ⭐️ Админам и 👑 Создателю.", thread_id=thread_id, reply_to=message_id)
        return

    filter_uid = None
    has_text_mention = any(
        ent.get("type") == "text_mention"
        for ent in (list(message.get("entities", [])) + list(message.get("caption_entities", [])))
    )
    has_explicit_target = has_text_mention or any(
        _extract_target_token(a) is not None or (a.isdigit() and len(a) >= 5)
        for a in args
    )
    rem_args = list(args)
    if has_explicit_target:
        t_id, _, rem_args, err = resolve_command_target(message, args, chat_id)
        if not t_id:
            send_group_msg(chat_id, err or "⚠️ Не удалось определить пользователя для чистки.", thread_id=thread_id, reply_to=message_id)
            return
        filter_uid = str(t_id)

    count = next((max(1, min(99, int(a))) for a in rem_args if a.isdigit()), None)
    bucket = _RECENT_CHAT_MSGS.get(str(chat_id).strip(), [])
    same_topic = [m for m in bucket if m.get("thread_id") == thread_id and (not filter_uid or m.get("user_id") == filter_uid)]
    candidates = _collect_clean_candidates(same_topic, reply_to, filter_uid, thread_id, message_id, count)

    to_delete_ids = []
    skipped_higher = 0
    for item in candidates:
        mid = item["id"]
        if mid == message_id:
            continue
        uid = item.get("user_id")
        item_scid = item.get("sender_chat_id") or None
        if uid or item_scid:
            item_rank = get_user_chat_rank(chat_id, uid, item.get("username"), sender_chat_id=item_scid)
            if item_rank == RANK_CREATOR or (actor_rank < RANK_CREATOR and item_rank >= actor_rank):
                skipped_higher += 1
                continue
        to_delete_ids.append(mid)

    to_delete_ids = to_delete_ids[:99]
    if message_id and message_id not in to_delete_ids:
        to_delete_ids.append(message_id)

    deleted_count = 0
    if to_delete_ids:
        res = api("deleteMessages", chat_id=chat_id, message_ids=to_delete_ids)
        if res.get("ok"):
            deleted_count = len([x for x in to_delete_ids if x != message_id])
        else:
            deleted_count = sum(1 for mid in to_delete_ids if api("deleteMessage", chat_id=chat_id, message_id=mid).get("ok") and mid != message_id)
        del_set = set(to_delete_ids)
        _RECENT_CHAT_MSGS[str(chat_id).strip()] = [m for m in bucket if m["id"] not in del_set]

    if deleted_count == 0 and not skipped_higher and not reply_to and not filter_uid:
        send_group_msg(
            chat_id,
            "🧹 В памяти бота пока нет более ранних сообщений в этой ветке.\n<i>Ответьте командой <code>-смс</code> на сообщение, с которого нужно очистить историю.</i>",
            thread_id=thread_id,
        )
        return

    note = f"🧹 Удалено сообщений: <b>{deleted_count}</b>." + (f" (пропущено старших по рангу: {skipped_higher})" if skipped_higher else "")
    actor_disp = _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id)
    send_group_msg(chat_id, note, thread_id=thread_id)
    send_mod_log(chat_id, f"🧹 <b>Чистка чата:</b> удалено {deleted_count} сообщ.\nМодератор: {format_user_link(sender_id, actor_disp)}")


def handle_pin_command(message, action, args):
    """Закрепление (пин) и открепление (открепить / анпин) сообщений."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")
    reply_to = message.get("reply_to_message")
    if _is_topic_service_reply(reply_to, thread_id):
        reply_to = None

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)

    if action == "pin":
        if actor_rank < RANK_MODER:
            send_group_msg(chat_id, "⛔ Закрепление сообщений доступно от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
            return
        if not reply_to:
            send_group_msg(chat_id, "ℹ️ Ответьте на сообщение, которое нужно закрепить: <code>пин</code> (или <code>пин тихо</code>).", thread_id=thread_id, reply_to=message_id)
            return
        args_low = " ".join(args).lower()
        silent = any(a.lower() in ("тихо", "беззвучно", "silent") for a in args) or "без звука" in args_low
        res = api("pinChatMessage", chat_id=chat_id, message_id=reply_to["message_id"], disable_notification=silent)
        if res.get("ok"):
            send_group_msg(chat_id, f"📌 Сообщение закреплено{' (без уведомления)' if silent else ''}.", thread_id=thread_id, reply_to=reply_to["message_id"])
        else:
            send_group_msg(chat_id, f"⚠️ Не удалось закрепить: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)
        return

    if actor_rank < RANK_ADMIN:
        send_group_msg(chat_id, "⛔ Открепление сообщений доступно ⭐️ Админам и 👑 Создателю.", thread_id=thread_id, reply_to=message_id)
        return

    if action == "unpin_all" or (args and args[0].lower() in ("все", "всё", "all")):
        if thread_id:
            res = api("unpinAllForumTopicMessages", chat_id=chat_id, message_thread_id=thread_id)
            if not res.get("ok"):
                res = api("unpinAllChatMessages", chat_id=chat_id)
        else:
            res = api("unpinAllChatMessages", chat_id=chat_id)
        if res.get("ok"):
            send_group_msg(chat_id, "📌 Все закреплённые сообщения откреплены.", thread_id=thread_id, reply_to=message_id)
        else:
            send_group_msg(chat_id, f"⚠️ Ошибка открепления: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)
        return

    kwargs = {"chat_id": chat_id}
    if reply_to:
        kwargs["message_id"] = reply_to["message_id"]
    res = api("unpinChatMessage", **kwargs)
    if res.get("ok"):
        send_group_msg(chat_id, "📌 Сообщение откреплено.", thread_id=thread_id, reply_to=message_id)
    else:
        send_group_msg(chat_id, f"⚠️ Ошибка открепления: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)


def handle_chat_lock_command(message, lock_chat):
    """Тихий режим / закрытие и открытие чата для обычных участников."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_ADMIN:
        send_group_msg(chat_id, "⛔ Закрытие и открытие чата доступно ⭐️ Админам и 👑 Создателю.", thread_id=thread_id, reply_to=message_id)
        return

    mod_data = load_mod_data()
    cid_str = str(chat_id)
    actor_disp = _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id)
    actor_link = format_user_link(sender_id, actor_disp)

    if lock_chat:
        try:
            cinfo = api("getChat", chat_id=chat_id)
            if cinfo.get("ok") and isinstance(cinfo.get("result", {}).get("permissions"), dict):
                cur_perms = cinfo["result"]["permissions"]
                # Сохраняем исходные права, только если чат не уже закрыт
                if cur_perms.get("can_send_messages", True):
                    mod_data.setdefault("saved_chat_perms", {})[cid_str] = cur_perms
                    save_mod_data(mod_data)
        except Exception:
            pass

        res = api("setChatPermissions", chat_id=chat_id, permissions=_full_mute_permissions())
        if res.get("ok"):
            _CHAT_PERMS_CACHE.pop(cid_str, None)
            send_group_msg(
                chat_id,
                "🔒 <b>Чат закрыт для участников (тихий режим).</b>\nПисать могут только администраторы.\n<i>Открыть:</i> <code>открыть чат</code>",
                thread_id=thread_id,
                reply_to=message_id,
            )
            send_mod_log(chat_id, f"🔒 <b>Чат закрыт</b>\nАдминистратор: {actor_link}")
        else:
            send_group_msg(chat_id, f"⚠️ Не удалось закрыть чат: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)
    else:
        saved = None
        for cand in normalize_chat_candidates(chat_id) + [cid_str]:
            if cand in mod_data.get("saved_chat_perms", {}):
                saved = mod_data["saved_chat_perms"][cand]
                break

        perms = dict(saved) if isinstance(saved, dict) and saved else _full_unrestrict_permissions()
        perms["can_send_messages"] = True
        res = api("setChatPermissions", chat_id=chat_id, permissions=perms)
        if res.get("ok"):
            for cand in normalize_chat_candidates(chat_id) + [cid_str]:
                mod_data.get("saved_chat_perms", {}).pop(cand, None)
            save_mod_data(mod_data)
            _CHAT_PERMS_CACHE[cid_str] = (dict(perms), time.time())
            send_group_msg(
                chat_id,
                "🔓 <b>Чат открыт!</b> Ограничения для участников сняты.",
                thread_id=thread_id,
                reply_to=message_id,
            )
            send_mod_log(chat_id, f"🔓 <b>Чат открыт</b>\nАдминистратор: {actor_link}")
        else:
            send_group_msg(chat_id, f"⚠️ Не удалось открыть чат: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)


def handle_topic_lock_command(message, close_topic):
    """Закрывает или переоткрывает текущую тему форума (закрыть тему / открыть тему)."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_ADMIN:
        send_group_msg(chat_id, "⛔ Управление темами доступно ⭐️ Админам и 👑 Создателю.", thread_id=thread_id, reply_to=message_id)
        return

    if not thread_id or thread_id == 1:
        method = "closeGeneralForumTopic" if close_topic else "reopenGeneralForumTopic"
        res = api(method, chat_id=chat_id)
    else:
        method = "closeForumTopic" if close_topic else "reopenForumTopic"
        res = api(method, chat_id=chat_id, message_thread_id=thread_id)

    if res.get("ok"):
        txt = "🔒 Тема закрыта." if close_topic else "🔓 Тема открыта."
        send_group_msg(chat_id, txt, thread_id=thread_id, reply_to=message_id)
    else:
        send_group_msg(chat_id, f"⚠️ Не удалось изменить статус темы: {html_escape(res.get('description', 'нет прав'))}", thread_id=thread_id, reply_to=message_id)


def handle_mutelist_command(message):
    """Показывает список участников, находящихся в муте (по записям бота)."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_MODER:
        send_group_msg(chat_id, "⛔ Просмотр мутлиста доступен от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
        return

    mod_data = load_mod_data()
    now = int(time.time())
    mutes = {}
    changed = False
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
        bucket = mod_data.get("chat_mutes", {}).get(cand)
        if isinstance(bucket, dict):
            for uid, info in list(bucket.items()):
                until = int(info.get("until") or 0) if isinstance(info, dict) else 0
                if 0 < until <= now:
                    bucket.pop(uid, None)
                    changed = True
                else:
                    mutes[uid] = info
    if changed:
        save_mod_data(mod_data)

    if not mutes:
        net_note = ""
        if is_chat_in_network(chat_id, mod_data):
            net_bucket, net_ch = _prune_network_bucket("network_mutes", mod_data)
            if net_ch:
                save_mod_data(mod_data)
            if net_bucket:
                net_note = f"\n\n🕸 <i>В сетке чатов сейчас активны муты ({len(net_bucket)}) — </i><code>сетка муты</code>"
        send_group_msg(chat_id, f"📋 Активных мутов в этом чате нет.{net_note}", thread_id=thread_id, reply_to=message_id)
        return

    net_mutes_map = mod_data.get("network_mutes", {})
    lines = [f"🔇 <b>Мутлист чата ({len(mutes)}):</b>\n"]
    for uid, info in list(mutes.items())[:25]:
        name = info.get("name") or f"ID:{uid}"
        r_txt = html_escape(info.get("reason") or "Не указана")
        until = int(info.get("until") or 0)
        if until > now:
            rem_txt = format_duration(until - now)
            term = f"осталось {rem_txt}"
        else:
            term = "навсегда"
        net_tag = " [🕸 сетка]" if str(uid) in net_mutes_map and is_chat_in_network(chat_id, mod_data) else ""
        lines.append(f"• {format_user_link(uid, name)} (<code>{uid}</code>) — {term}{net_tag}\n  <i>Причина: {r_txt}</i>")
    lines.append("\n<i>Снять мут:</i> <code>размут @user</code> или <code>размут ID</code>")
    send_group_msg(chat_id, "\n".join(lines), thread_id=thread_id, reply_to=message_id)


def handle_rules_command(message, action, rules_body=""):
    """Просмотр и настройка правил чата (+правила / -правила / правила)."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")
    mod_data = load_mod_data()
    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)

    if action == "set":
        if actor_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Изменять правила чата могут ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return
        body = (rules_body or "").strip()
        if not body:
            send_group_msg(chat_id, "ℹ️ Укажите текст правил после команды:\n<code>+правила 1. Без спама...</code>", thread_id=thread_id, reply_to=message_id)
            return
        mod_data.setdefault("chat_rules", {})[str(chat_id)] = body
        save_mod_data(mod_data)
        send_group_msg(chat_id, f"📜 <b>Правила чата обновлены!</b>\n\n{html_escape(body)}", thread_id=thread_id, reply_to=message_id)
        return

    if action == "clear":
        if actor_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Удалять правила чата могут ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return
        removed = False
        for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
            if cand in mod_data.get("chat_rules", {}):
                del mod_data["chat_rules"][cand]
                removed = True
        if removed:
            save_mod_data(mod_data)
        send_group_msg(chat_id, "🗑 Правила чата очищены.", thread_id=thread_id, reply_to=message_id)
        return

    saved_rules = None
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
        if cand in mod_data.get("chat_rules", {}):
            saved_rules = mod_data["chat_rules"][cand]
            break

    help_kb = {"inline_keyboard": [[{"text": "📖 Команды бота", "callback_data": "h_main"}]]} if actor_rank >= RANK_MODER else None
    if saved_rules:
        send_group_msg(chat_id, f"📜 <b>Правила чата:</b>\n\n{html_escape(saved_rules)}", thread_id=thread_id, reply_to=message_id, keyboard=help_kb)
    elif actor_rank >= RANK_MODER:
        send_group_msg(chat_id, "📜 Правила чата пока не заданы.\n<i>Задать:</i> <code>+правила текст</code>", thread_id=thread_id, reply_to=message_id, keyboard=help_kb)
    else:
        send_group_msg(chat_id, "📜 Правила чата пока не заданы администрацией.", thread_id=thread_id, reply_to=message_id)


def handle_banlist_command(message):
    """Показывает список пользователей, заблокированных ботом в этом чате."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    if actor_rank < RANK_ADMIN:
        send_group_msg(chat_id, "⛔ Просмотр банлиста чата доступен ⭐️ Админам и 👑 Создателю.", thread_id=thread_id, reply_to=message_id)
        return

    mod_data = load_mod_data()
    now = int(time.time())
    bans = {}
    changed = False
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
        bucket = mod_data.get("chat_bans", {}).get(cand)
        if isinstance(bucket, dict):
            for uid, info in list(bucket.items()):
                until = int(info.get("until") or 0) if isinstance(info, dict) else 0
                if 0 < until <= now:
                    bucket.pop(uid, None)
                    changed = True
                else:
                    bans[uid] = info
    if changed:
        save_mod_data(mod_data)

    if not bans:
        net_note = ""
        if is_chat_in_network(chat_id, mod_data):
            net_bucket, net_ch = _prune_network_bucket("network_bans", mod_data)
            if net_ch:
                save_mod_data(mod_data)
            if net_bucket:
                net_note = f"\n\n🕸 <i>В ЧС сетки есть активные блокировки ({len(net_bucket)}) — </i><code>сетка баны</code>"
        send_group_msg(chat_id, f"📋 Банлист этого чата пока пуст.{net_note}", thread_id=thread_id, reply_to=message_id)
        return

    net_bans_map = mod_data.get("network_bans", {})
    lines = [f"⛔ <b>Банлист чата ({len(bans)}):</b>\n"]
    for uid, info in list(bans.items())[:25]:
        name = info.get("name") or f"ID:{uid}"
        r_txt = html_escape(info.get("reason") or "Не указана")
        until = info.get("until") or 0
        term = f"до {time.strftime('%d.%m %H:%M', time.localtime(until))}" if until > now else "навсегда"
        net_tag = " [🕸 сетка]" if str(uid) in net_bans_map and is_chat_in_network(chat_id, mod_data) else ""
        lines.append(f"• {format_user_link(uid, name)} (<code>{uid}</code>) — {term}{net_tag}\n  <i>Причина: {r_txt}</i>")
    lines.append("\n<i>Снять бан:</i> <code>разбан @user</code> или <code>разбан ID</code>")
    send_group_msg(chat_id, "\n".join(lines), thread_id=thread_id, reply_to=message_id)


def _lookup_display_name(mod_data, uid_str):
    """Возвращает сохранённое имя или @username пользователя по ID."""
    name = mod_data.get("known_users_by_id", {}).get(uid_str)
    if name:
        return name
    return next((f"@{u}" for u, (uid, _) in _KNOWN_USERS.items() if uid == uid_str), f"ID:{uid_str}")


def _handle_rank_query(message, args, chat_id, thread_id, sender, sender_chat_id, actor_disp, msg_reply):
    """Обрабатывает команды ранга (ранг / кто я / кто ты)."""
    reply_to_msg = message.get("reply_to_message")
    if _is_topic_service_reply(reply_to_msg, thread_id):
        reply_to_msg = None
    has_explicit_target = bool(args) or any(
        ent.get("type") == "text_mention"
        for ent in (list(message.get("entities", [])) + list(message.get("caption_entities", [])))
    )
    target_id, target_name, _, err = resolve_command_target(message, args, chat_id)
    if not target_id and (has_explicit_target or reply_to_msg is not None):
        msg_reply(err or "⚠️ Не удалось определить пользователя.")
        return

    sender_id = sender.get("id")
    check_uid = target_id if target_id else sender_id
    check_uname = _get_verified_username(target_id) if target_id else sender.get("username")
    check_disp = target_name if target_id else actor_disp
    check_rank = get_user_chat_rank(
        chat_id,
        check_uid,
        check_uname,
        sender_chat_id=None if target_id else sender_chat_id,
    )
    role_label = RANK_NAMES.get(check_rank, "👤 Участник")
    perms_desc = {
        RANK_CREATOR: "Полный доступ (вайтлист, назначение админов/модеров, бан, кик, мут, варн, чистка, настройки)",
        RANK_ADMIN: "Модерация, бан, разбан, чистка -смс, закрытие чата, правила, назначение модеров, топики",
        RANK_MODER: "Оперативная модерация (кик, мут, размут, варн, -варн, дел, пин, вызов капчи)",
        RANK_USER: "Базовые права (просмотр правил, рангов и состава администрации)",
    }.get(check_rank, "")

    mod_data_rank = load_mod_data()
    warn_count = mod_data_rank.get("warns", {}).get(f"{chat_id}_{check_uid}", 0)
    net_status_line = ""
    if is_chat_in_network(chat_id, mod_data_rank):
        if get_active_network_record("network_bans", check_uid, mod_data_rank):
            net_status_line = "\n• 🕸 Сетка: <b>⛔ в ЧС сетки</b>"
        elif get_active_network_record("network_mutes", check_uid, mod_data_rank):
            net_status_line = "\n• 🕸 Сетка: <b>🔇 в муте сетки</b>"
    msg_reply(
        f"👤 <b>Профиль участника:</b>\n"
        f"• Имя: {format_user_link(check_uid, check_disp)}\n"
        f"• Ранг: <b>{role_label}</b> (Уровень {check_rank})\n"
        f"• Варны в чате: <b>{warn_count}/3</b>{net_status_line}\n"
        f"• Доступ: <i>{html_escape(perms_desc)}</i>"
    )


def _handle_staff_query(message, chat_id, actor_rank, msg_reply):
    """Выводит состав администрации чата (состав / кто админ)."""
    mod_data = load_mod_data()
    saved_roles = {}
    for cand in normalize_chat_candidates(chat_id):
        if cand in mod_data.get("chat_roles", {}):
            saved_roles = mod_data["chat_roles"][cand]
            break

    chat_title = message.get("chat", {}).get("title", "")
    lines = [f"👥 <b>Администрация чата {html_escape(chat_title)}:</b>\n"]

    creator_uids = {str(CREATOR_ID)}
    creator_links = [format_user_link(CREATOR_ID, f"@{CREATOR_USERNAME}")]
    admins_dict = get_chat_admins_dict(chat_id)
    for u_key, val in admins_dict.items():
        if val == RANK_CREATOR and u_key.isdigit() and u_key not in creator_uids:
            creator_uids.add(u_key)
            creator_links.append(format_user_link(u_key, _lookup_display_name(mod_data, u_key)))
    lines.append(f"👑 <b>Создатель:</b> {', '.join(creator_links)}")

    admin_uids = set()
    moder_uids = set()
    for uid, r in saved_roles.items():
        role_val = r.get("role") if isinstance(r, dict) else r
        uid_s = str(uid)
        if role_val == "admin" and uid_s not in creator_uids:
            admin_uids.add(uid_s)
        elif role_val == "moder" and uid_s not in creator_uids:
            moder_uids.add(uid_s)

    for u_key, val in admins_dict.items():
        if val == RANK_ADMIN and u_key.isdigit() and u_key not in creator_uids:
            explicit = saved_roles.get(u_key)
            if isinstance(explicit, dict):
                explicit = explicit.get("role")
            if explicit not in ("user", "moder", "demoted", "none"):
                admin_uids.add(u_key)

    moder_uids -= admin_uids
    admin_names = [format_user_link(a, _lookup_display_name(mod_data, a)) for a in sorted(admin_uids)]
    moder_names = [format_user_link(m, _lookup_display_name(mod_data, m)) for m in sorted(moder_uids)]

    lines.append(f"⭐️ <b>Администраторы:</b> {', '.join(admin_names) if admin_names else 'нет назначенных'}")
    lines.append(f"🛡 <b>Модераторы:</b> {', '.join(moder_names) if moder_names else 'нет назначенных'}")
    if actor_rank >= RANK_ADMIN:
        lines.append("\n<i>Назначение:</i> <code>админ @user</code> (Создатель), <code>модер @user</code> (Админ+)")
    msg_reply("\n".join(lines))


def _apply_step_role_change(direction, chat_id, actor_rank, actor_link, sender_id, target_id, target_name, target_rank, target_link, msg_reply):
    """Обрабатывает повысить / понизить на одну ступень."""
    if direction == "promote":
        if target_rank >= RANK_ADMIN:
            msg_reply(f"⭐️ Пользователь {target_link} уже имеет высший ранг ({RANK_NAMES.get(target_rank, 'Администратор')}).")
            return
        if target_rank == RANK_MODER:
            if actor_rank < RANK_CREATOR:
                msg_reply("⛔ Повысить Модератора до Администратора может только 👑 Создатель.")
                return
            set_chat_role(chat_id, target_id, "admin", sender_id, target_name)
            msg_reply(f"⭐️ Пользователь {target_link} повышен до <b>Администратора</b>!")
            send_mod_log(chat_id, f"⭐️ <b>Повышение до Админа:</b> {target_link} (<code>{target_id}</code>)\nНазначил: {actor_link}")
            return
        if actor_rank < RANK_ADMIN:
            msg_reply("⛔ Повышать участников могут ⭐️ Администраторы и 👑 Создатель.")
            return
        set_chat_role(chat_id, target_id, "moder", sender_id, target_name)
        msg_reply(f"🛡 Пользователь {target_link} назначен <b>Модератором</b>!")
        send_mod_log(chat_id, f"🛡 <b>Назначен Модером:</b> {target_link} (<code>{target_id}</code>)\nНазначил: {actor_link}")
        return

    if target_rank == RANK_ADMIN:
        if actor_rank < RANK_CREATOR:
            msg_reply("⛔ Понизить Администратора может только 👑 Создатель.")
            return
        set_chat_role(chat_id, target_id, "moder", sender_id, target_name)
        msg_reply(f"🛡 Пользователь {target_link} понижен до <b>Модератора</b>.")
        send_mod_log(chat_id, f"🛡 <b>Понижение до Модера:</b> {target_link} (<code>{target_id}</code>)\nИзменил: {actor_link}")
    elif target_rank == RANK_MODER:
        if actor_rank < RANK_ADMIN:
            msg_reply("⛔ Понизить Модератора могут ⭐️ Администраторы и 👑 Создатель.")
            return
        set_chat_role(chat_id, target_id, "user", sender_id, target_name)
        msg_reply(f"👤 Пользователь {target_link} понижен до Участника.")
        send_mod_log(chat_id, f"👤 <b>Понижение до Участника:</b> {target_link} (<code>{target_id}</code>)\nИзменил: {actor_link}")
    else:
        msg_reply(f"ℹ️ У пользователя {target_link} нет особых рангов в боте.")


def _apply_explicit_role_change(action_kind, chat_id, actor_rank, actor_link, sender_id, target_id, target_name, target_rank, target_link, msg_reply):
    """Обрабатывает админ / снять админ / модер / снять модер / снять."""
    if action_kind == "set_admin":
        if actor_rank < RANK_CREATOR:
            msg_reply("⛔ Назначать Администраторов может только 👑 Создатель.")
            return
        set_chat_role(chat_id, target_id, "admin", sender_id, target_name)
        msg_reply(f"⭐️ Пользователю {target_link} присвоен ранг <b>Администратор</b>!")
        send_mod_log(chat_id, f"⭐️ <b>Назначен Админ:</b> {target_link} (<code>{target_id}</code>)\nНазначил: {actor_link}")
    elif action_kind == "unset_admin":
        if actor_rank < RANK_CREATOR:
            msg_reply("⛔ Снимать Администраторов может только 👑 Создатель.")
            return
        set_chat_role(chat_id, target_id, "user", sender_id, target_name)
        msg_reply(f"👤 Пользователь {target_link} разжалован из Администраторов.")
        send_mod_log(chat_id, f"👤 <b>Снят Админ:</b> {target_link} (<code>{target_id}</code>)\nСнял: {actor_link}")
    elif action_kind == "set_moder":
        if actor_rank < RANK_ADMIN:
            msg_reply("⛔ Назначать Модераторов могут ⭐️ Администраторы и 👑 Создатель.")
            return
        if target_rank >= RANK_ADMIN and actor_rank < RANK_CREATOR:
            msg_reply("⚠️ Нельзя изменить роль Администратора.")
            return
        set_chat_role(chat_id, target_id, "moder", sender_id, target_name)
        msg_reply(f"🛡 Пользователю {target_link} присвоен ранг <b>Модератор</b>!")
        send_mod_log(chat_id, f"🛡 <b>Назначен Модер:</b> {target_link} (<code>{target_id}</code>)\nНазначил: {actor_link}")
    elif action_kind == "unset_moder":
        if actor_rank < RANK_ADMIN:
            msg_reply("⛔ Снимать Модераторов могут ⭐️ Администраторы и 👑 Создатель.")
            return
        if target_rank >= RANK_ADMIN and actor_rank < RANK_CREATOR:
            msg_reply("⛔ Разжаловать Администратора может только 👑 Создатель.")
            return
        if target_rank != RANK_MODER:
            msg_reply(f"ℹ️ Пользователь {target_link} не является Модератором.")
            return
        set_chat_role(chat_id, target_id, "user", sender_id, target_name)
        msg_reply(f"👤 Пользователь {target_link} разжалован из Модераторов.")
        send_mod_log(chat_id, f"👤 <b>Снят Модер:</b> {target_link} (<code>{target_id}</code>)\nСнял: {actor_link}")
    elif action_kind == "demote":
        if target_rank == RANK_ADMIN:
            if actor_rank < RANK_CREATOR:
                msg_reply("⛔ Разжаловать Администратора может только 👑 Создатель.")
                return
            set_chat_role(chat_id, target_id, "user", sender_id, target_name)
            msg_reply(f"👤 С пользователя {target_link} сняты полномочия Администратора.")
            send_mod_log(chat_id, f"👤 <b>Разжалован Админ:</b> {target_link} (<code>{target_id}</code>)\nСнял: {actor_link}")
        elif target_rank == RANK_MODER:
            if actor_rank < RANK_ADMIN:
                msg_reply("⛔ Разжаловать Модератора могут ⭐️ Администраторы и 👑 Создатель.")
                return
            set_chat_role(chat_id, target_id, "user", sender_id, target_name)
            msg_reply(f"👤 С пользователя {target_link} сняты полномочия Модератора.")
            send_mod_log(chat_id, f"👤 <b>Разжалован Модер:</b> {target_link} (<code>{target_id}</code>)\nСнял: {actor_link}")
        else:
            msg_reply(f"ℹ️ У пользователя {target_link} нет особых рангов в боте.")


_ROLE_ACTION_ALIASES = {
    "promote": "promote", "повысить": "promote",
    "downgrade": "downgrade", "понизить": "downgrade",
    "set_admin": "set_admin", "админ": "set_admin", "+админ": "set_admin", "admin": "set_admin", "+admin": "set_admin",
    "назначить_админ": "set_admin", "сделать_админ": "set_admin", "setadmin": "set_admin",
    "unset_admin": "unset_admin", "unset_админ": "unset_admin", "unset_админа": "unset_admin", "-админ": "unset_admin",
    "-admin": "unset_admin", "снятьадмин": "unset_admin", "снять админ": "unset_admin", "снять админа": "unset_admin",
    "разжаловать админ": "unset_admin", "разжаловать админа": "unset_admin", "unsetadmin": "unset_admin",
    "set_moder": "set_moder", "модер": "set_moder", "+модер": "set_moder", "moder": "set_moder", "+moder": "set_moder",
    "назначить_модер": "set_moder", "сделать_модер": "set_moder", "setmoder": "set_moder",
    "unset_moder": "unset_moder", "unset_модер": "unset_moder", "unset_модера": "unset_moder", "-модер": "unset_moder",
    "-moder": "unset_moder", "снятьмодер": "unset_moder", "снять модер": "unset_moder", "снять модера": "unset_moder",
    "разжаловать модер": "unset_moder", "разжаловать модера": "unset_moder", "unsetmoder": "unset_moder",
    "demote": "demote", "снять": "demote", "разжаловать": "demote",
}


def handle_role_command(message, subcmd, args):
    """Обрабатывает команды управления системой 'создатель, админ, модер'."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    message_id = message.get("message_id")

    def msg_reply(text):
        return send_group_msg(chat_id, text, thread_id=thread_id, reply_to=message_id)

    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    actor_disp = _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id)

    if subcmd in ("my_rank", "ранг", "мой ранг", "мойранг", "кто я", "ктоя", "кто ты", "кто", "whoami", "rank", "статус"):
        _handle_rank_query(message, args, chat_id, thread_id, sender, sender_chat_id, actor_disp, msg_reply)
        return

    if subcmd in ("staff", "состав", "админы", "модеры", "персонал", "команда", "ранги", "admins", "moders"):
        _handle_staff_query(message, chat_id, actor_rank, msg_reply)
        return

    action_kind = _ROLE_ACTION_ALIASES.get(subcmd)
    if action_kind in ("set_admin", "unset_admin") and actor_rank < RANK_CREATOR:
        msg_reply("⛔ Управлять Администраторами может только 👑 Создатель.")
        return
    if action_kind and actor_rank < RANK_ADMIN:
        msg_reply("⛔ Управлять рангами могут ⭐️ Администраторы и 👑 Создатель.")
        return

    target_id, target_name, _, err = resolve_command_target(message, args, chat_id)
    if not target_id:
        msg_reply(err or "ℹ️ Ответьте на сообщение пользователя или укажите: <code>команда @username</code>")
        return

    bot_id = get_bot_info().get("id")
    if bot_id and str(target_id) == str(bot_id):
        msg_reply("🤖 Нельзя изменить ранг боту.")
        return

    target_uname = _get_verified_username(target_id)
    if is_creator_user(target_id, target_uname):
        msg_reply("👑 Нельзя изменить роль Создателя.")
        return

    target_rank = get_user_chat_rank(chat_id, target_id, target_uname)
    if target_rank == RANK_CREATOR:
        msg_reply("👑 Нельзя изменить роль Создателя.")
        return

    target_link = format_user_link(target_id, target_name)
    actor_link = format_user_link(sender_id, actor_disp)
    action_kind = _ROLE_ACTION_ALIASES.get(subcmd)
    if action_kind in ("promote", "downgrade"):
        _apply_step_role_change(action_kind, chat_id, actor_rank, actor_link, sender_id, target_id, target_name, target_rank, target_link, msg_reply)
    elif action_kind:
        _apply_explicit_role_change(action_kind, chat_id, actor_rank, actor_link, sender_id, target_id, target_name, target_rank, target_link, msg_reply)


HELP_MAIN_KB = {
    "inline_keyboard": [
        [
            {"text": "🛡 Наказания", "callback_data": "h_mod"},
            {"text": "🧹 Чат и Чистка", "callback_data": "h_clean"},
        ],
        [
            {"text": "👑 Ранги и Состав", "callback_data": "h_rank"},
            {"text": "⚙️ Защита и Настройки", "callback_data": "h_set"},
        ],
    ]
}

HELP_MAIN_TEXT = (
    "📖 <b>Справочник админ-команд (Iris Style)</b>\n\n"
    "💡 <i>Команды работают без знака ! (ответом, по @user, ссылке или ID)</i>\n\n"
    "• <code>мут [время] [причина]</code> / <code>размут</code> / <code>мутлист</code>\n"
    "• <code>бан [время] [причина]</code> / <code>разбан</code> / <code>банлист</code>\n"
    "• <code>кик [причина]</code>\n"
    "• <code>варн</code> / <code>-варн</code> / <code>анварн</code> / <code>варны</code>\n"
    "• <code>дел</code> / <code>-смс [N / @user]</code> — удаление и чистка чата\n"
    "• <code>пин</code> / <code>открепить</code> / <code>закрыть чат</code> / <code>открыть чат</code>\n"
    "• <code>правила</code> / <code>+правила [текст]</code> / <code>-правила</code>\n"
    "• <code>состав</code> / <code>ранг</code> / <code>повысить</code> / <code>понизить</code>\n"
    "• <code>капча</code> / <code>тест капча</code> / <code>приветствие</code> / <code>модлог</code>\n"
    "• <code>сетка</code> / <code>+сетка</code> / <code>-сетка</code> — единая синхронизация банов и мутов\n\n"
    "👉 Выберите раздел ниже для подробностей:"
)


def render_help_message(chat_id, thread_id=None, reply_to=None):
    """Отправляет структурированное Iris-style меню админ-команд с навигацией."""
    return send_group_msg(chat_id, HELP_MAIN_TEXT, thread_id=thread_id, reply_to=reply_to, keyboard=HELP_MAIN_KB)


# ------------------------------ Обработка ------------------------------
def _handle_symbol_captcha_callback(callback, data, chat_id, message_id, user_id, is_creator):
    """Обрабатывает нажатия кнопок символьной капчи (c_ok / c_no)."""
    is_ok = data.startswith("c_ok:")
    parts = data.split(":")
    if len(parts) < 3:
        return
    target_chat, target_user_id = parts[1], parts[2]

    if str(user_id) != str(target_user_id) and not is_creator:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Эта проверка для другого пользователя!", show_alert=True)
        return

    if not is_ok:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="❌ Неверный символ! Попробуйте ещё раз.", show_alert=True)
        new_text, new_kb, _ = generate_symbol_captcha(target_chat, target_user_id)
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text, reply_markup=new_kb, parse_mode="Markdown")
        return

    if target_chat != "test":
        try:
            target_chat_id = int(target_chat)
        except ValueError:
            target_chat_id = target_chat
        if not is_user_pending_captcha(target_chat_id, target_user_id):
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="ℹ️ Эта проверка уже неактуальна.", show_alert=True)
            api("editMessageText", chat_id=chat_id, message_id=message_id, text="ℹ️ Эта входная проверка уже завершена или устарела.")
            return
        if _check_captcha_network_block(callback, target_chat_id, target_user_id, chat_id, message_id):
            return
        res_unmute = api("restrictChatMember", chat_id=target_chat_id, user_id=int(target_user_id), permissions=get_chat_default_permissions(target_chat_id))
        if not res_unmute.get("ok"):
            desc_low = str(res_unmute.get("description", "")).lower()
            if "administrator" not in desc_low and "creator" not in desc_low and "chat_owner" not in desc_low:
                api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Бот не смог снять ограничения в группе (проверьте права бота).", show_alert=True)
                return
        clear_user_pending_captcha(target_chat_id, target_user_id)

    api("answerCallbackQuery", callback_query_id=callback.get("id"), text="✅ Проверка пройдена!")
    success_text = "✅ *Проверка успешно пройдена!*\n\nОграничения в группе сняты — добро пожаловать в чат!"
    res_edit = api("editMessageText", chat_id=chat_id, message_id=message_id, text=success_text, parse_mode="Markdown")
    if not res_edit.get("ok") and "can't parse entities" in res_edit.get("description", "").lower():
        api("editMessageText", chat_id=chat_id, message_id=message_id, text="✅ Проверка успешно пройдена!\n\nОграничения в группе сняты — добро пожаловать в чат!")


def _handle_mod_action_callback(callback, data, chat_id, message_id, cb_sender, user_id, user_name):
    """Быстрые inline-кнопки снятия мута/варна/бана в группе."""
    parts = data.split(":")
    if len(parts) < 3:
        return
    action, t_chat_raw, t_uid_raw = parts[0], parts[1], parts[2]
    try:
        t_chat = int(t_chat_raw)
    except ValueError:
        t_chat = t_chat_raw
    try:
        t_uid = int(t_uid_raw)
    except ValueError:
        t_uid = t_uid_raw

    actor_rank = get_user_chat_rank(t_chat, user_id, user_name)
    min_rank = RANK_ADMIN if action == "m_unban" else RANK_MODER
    if actor_rank < min_rank:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⛔ Недостаточно прав для этого действия.", show_alert=True)
        return

    target_rank = get_user_chat_rank(t_chat, t_uid, _get_verified_username(t_uid))
    if actor_rank <= target_rank and actor_rank < RANK_CREATOR:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Нельзя снять наказание с равного или старшего по рангу.", show_alert=True)
        return

    mod_data = load_mod_data()
    t_name = mod_data.get("known_users_by_id", {}).get(str(t_uid), f"ID:{t_uid}")
    t_link = format_user_link(t_uid, t_name)
    actor_link = format_user_link(user_id, format_user_display(cb_sender, user_id))

    if action == "m_unmute":
        res = api("restrictChatMember", chat_id=t_chat, user_id=t_uid, permissions=get_chat_default_permissions(t_chat))
        if res.get("ok"):
            clear_user_pending_captcha(t_chat, t_uid, mod_data)
            clear_chat_mute(t_chat, t_uid, mod_data)
            clear_info = propagate_network_clear("unmute", t_chat, t_uid, actor_rank, actor_link, mod_data=mod_data)
            net_note = ""
            if clear_info.get("was_in_net") or clear_info.get("cleared", 0) > 0:
                extra_c = f" (+{clear_info['cleared']} чатов)" if clear_info.get("cleared", 0) > 0 else ""
                net_note = f"\n🕸 Снято в сетке{extra_c}."
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="🔊 Участник размучен")
            api("editMessageText", chat_id=chat_id, message_id=message_id, text=f"🔊 С {t_link} снят мут (кнопка: {actor_link}).{net_note}", parse_mode="HTML")
            send_mod_log(t_chat, f"🔊 <b>Размут (кнопка):</b> {t_link} (<code>{t_uid}</code>)\nМодератор: {actor_link}")
        else:
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Не удалось размутить.", show_alert=True)
    elif action == "m_unwarn":
        warn_key = f"{t_chat}_{t_uid}"
        cur = mod_data.get("warns", {}).get(warn_key, 0)
        if cur <= 1:
            mod_data.get("warns", {}).pop(warn_key, None)
            mod_data.get("warn_history", {}).pop(warn_key, None)
            rem_txt = "все предупреждения сняты"
        else:
            mod_data["warns"][warn_key] = cur - 1
            hist = mod_data.get("warn_history", {}).get(warn_key)
            if isinstance(hist, list) and hist:
                hist.pop()
            rem_txt = f"снято 1 предупреждение (осталось {cur - 1}/3)"
        save_mod_data(mod_data)
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="✅ Варн снят")
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=f"✅ Для {t_link} {rem_txt} ({actor_link}).", parse_mode="HTML")
        send_mod_log(t_chat, f"✅ <b>Снятие варна (кнопка):</b> {t_link} (<code>{t_uid}</code>)\nМодератор: {actor_link}")
    elif action == "m_unban":
        res = api("unbanChatMember", chat_id=t_chat, user_id=t_uid, only_if_banned=True)
        if res.get("ok"):
            for cand in normalize_chat_candidates(t_chat) + [str(t_chat)]:
                if cand in mod_data.get("chat_bans", {}):
                    mod_data["chat_bans"][cand].pop(str(t_uid), None)
            save_mod_data(mod_data)
            clear_info = propagate_network_clear("unban", t_chat, t_uid, actor_rank, actor_link, mod_data=mod_data)
            net_note = ""
            if clear_info.get("was_in_net") or clear_info.get("cleared", 0) > 0:
                extra_c = f" (+{clear_info['cleared']} чатов)" if clear_info.get("cleared", 0) > 0 else ""
                net_note = f"\n🕸 Снято в сетке{extra_c}."
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="🔓 Пользователь разбанен")
            api("editMessageText", chat_id=chat_id, message_id=message_id, text=f"🔓 {t_link} разблокирован ({actor_link}).{net_note}", parse_mode="HTML")
            send_mod_log(t_chat, f"🔓 <b>Разбан (кнопка):</b> {t_link} (<code>{t_uid}</code>)\nМодератор: {actor_link}")
        else:
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Не удалось разбанить.", show_alert=True)


HELP_SECTION_TEXTS = {
    "h_mod": (
        "🛡 <b>Наказания и предупреждения:</b>\n\n"
        "• <code>мут [время] [причина]</code> (или <code>+мут</code>, <code>заткнуть</code>) — ограничить участника. "
        "Время: <code>30с</code>, <code>10м</code>, <code>60</code>, <code>час</code>, <code>1ч 30м</code>, <code>1д</code>, <code>1н</code>, <code>навсегда</code>. Причину можно с новой строки.\n"
        "• <code>размут</code> / <code>-мут</code> / <code>снять мут</code> — снять ограничения\n"
        "• <code>мутлист</code> — список замученных в чате (🛡 Модер+)\n"
        "• <code>бан [время] [причина]</code> / <code>чс</code> — вечный или временный бан (⭐️ Админ+)\n"
        "• <code>разбан</code> / <code>-бан</code> / <code>вернуть</code> — разблокировать (⭐️ Админ+)\n"
        "• <code>банлист</code> — список забаненных ботом в чате (⭐️ Админ+)\n"
        "• <code>кик [причина]</code> — исключить из чата с правом вернуться\n"
        "• <code>варн [причина]</code> / <code>пред</code> — выдать варн (3/3 = мут на 24ч)\n"
        "• <code>-варн</code> / <code>снять варн</code> — снять 1 варн; <code>анварн</code> — снять все\n"
        "• <code>варны [@user]</code> / <code>варнлист</code> — предупреждения и список варнов чата"
    ),
    "h_clean": (
        "🧹 <b>Чистка, закреп и режим чата:</b>\n\n"
        "• <code>дел</code> — удалить сообщение (ответом, с учётом рангов)\n"
        "• <code>-смс [N]</code> / <code>-смс @user [N]</code> / <code>чистка [N]</code> — удалить до 99 последних сообщений в ветке (или от ответа до текущего, ⭐️ Админ+)\n"
        "• <code>пин</code> / <code>пин тихо</code> — закрепить сообщение (ответом, 🛡 Модер+)\n"
        "• <code>открепить</code> / <code>анпин</code> — открепить сообщение; <code>открепить все</code> — снять все закрепы (⭐️ Админ+)\n"
        "• <code>закрыть чат</code> / <code>тишина</code> — запретить писать обычным участникам (⭐️ Админ+)\n"
        "• <code>открыть чат</code> — вернуть права участникам (⭐️ Админ+)\n"
        "• <code>закрыть тему</code> / <code>открыть тему</code> — управление текущей темой форума (⭐️ Админ+)\n"
        "• <code>+правила [текст]</code> / <code>правила</code> / <code>-правила</code> — правила чата"
    ),
    "h_rank": (
        "👑 <b>Иерархия и ранги участников:</b>\n\n"
        "• 👑 <b>Создатель (3)</b> — владелец бота / создатель группы.\n"
        "• ⭐️ <b>Админ (2)</b> — бан, чистка, тихий режим, правила, назначение модеров.\n"
        "• 🛡 <b>Модер (1)</b> — мут, кик, варн, дел, пин, вызов капчи.\n"
        "• 👤 <b>Участник (0)</b> — просмотр правил, рангов и состава.\n\n"
        "⚙️ <b>Команды управления:</b>\n"
        "• <code>админ @user</code> / <code>снять админ @user</code> — (Создатель)\n"
        "• <code>модер @user</code> / <code>снять модер @user</code> — (Админ+)\n"
        "• <code>повысить @user</code> / <code>понизить @user</code> / <code>снять @user</code>\n"
        "• <code>состав</code> / <code>кто админ</code> — список администрации чата\n"
        "• <code>ранг [@user]</code> / <code>кто ты</code> — ранг, права и варны"
    ),
    "h_set": (
        "⚙️ <b>Защита, Капча, Сетка и Вайтлист:</b>\n\n"
        "• <code>капча [@user]</code> — принудительная проверка участника (🛡 Модер+)\n"
        "• <code>тест капча</code> — прислать тестовую проверку в ЛС\n"
        "• <code>приветствие</code> / <code>топик</code> — закрепить ветку для приветствий и капчи (⭐️ Админ+)\n"
        "• <code>-приветствие</code> / <code>-топик</code> — отвязать ветку приветствий\n"
        "• <code>модлог</code> / <code>-модлог</code> — включить/выключить лог модерации в текущей ветке (⭐️ Админ+)\n"
        "• <code>сетка</code> / <code>сетка баны</code> / <code>сетка муты</code> — статус и списки единой сетки чатов\n"
        "• <code>+сетка</code> / <code>-сетка</code> / <code>сетка вкл|выкл</code> — настройка сетки (👑 Создатель)\n"
        "• <code>id [@user / ответ]</code> — узнать ID пользователя, чата и темы (🛡 Модер+)\n"
        "• <code>тест</code> / <code>статус</code> — диагностика прав бота и привязок\n"
        "• <code>вайтлист</code> / <code>+чат</code> / <code>-чат</code> — белый список групп (👑 Создатель)"
    ),
}


def _handle_help_nav_callback(callback, data, message, chat_id, message_id, user_id, user_name, is_creator):
    """Навигация по справочнику админ-команд (только для Модер+ / стаффа)."""
    chat_type = (message.get("chat") or {}).get("type", "")
    is_group_cb = chat_type in ("group", "supergroup") or (isinstance(chat_id, int) and chat_id < 0)
    if is_group_cb:
        allowed = is_creator or get_user_chat_rank(chat_id, user_id, user_name) >= RANK_MODER
    else:
        allowed = is_creator or is_any_chat_staff(user_id, user_name)

    if not allowed:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⛔ Справочник админ-команд доступен от ранга 🛡 Модер.", show_alert=True)
        return

    api("answerCallbackQuery", callback_query_id=callback.get("id"))
    if data == "h_main":
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=HELP_MAIN_TEXT, reply_markup=HELP_MAIN_KB, parse_mode="HTML")
        return
    section_text = HELP_SECTION_TEXTS.get(data)
    if section_text:
        back_kb = {"inline_keyboard": [[{"text": "◀ Назад к оглавлению", "callback_data": "h_main"}]]}
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=section_text, reply_markup=back_kb, parse_mode="HTML")


def _find_canonical_wl_chat(arg_text, mod_data):
    """Находит канонический ID и название чата в белом списке по аргументу."""
    canon_wl = _get_canonical_whitelist(mod_data)
    if not arg_text:
        return None, None
    cands = set(normalize_chat_candidates(arg_text) + [str(arg_text).strip()])
    for cid_str, info in canon_wl.items():
        if set(normalize_chat_candidates(cid_str)) & cands:
            return cid_str, str(info.get("title") or f"Чат {cid_str}")
    wl = mod_data.get("whitelisted_chats", {})
    for c in cands:
        entry = wl.get(c)
        if isinstance(entry, dict) and entry.get("target_id"):
            tid = str(entry["target_id"])
            if tid in canon_wl:
                return tid, str(canon_wl[tid].get("title") or f"Чат {tid}")
    return None, None


def _format_network_list_html(bucket_name, mod_data):
    """Форматирует HTML-список активных сетевых банов или мутов."""
    bucket, changed = _prune_network_bucket(bucket_name, mod_data)
    if changed:
        save_mod_data(mod_data)
    is_ban = (bucket_name == "network_bans")
    if not bucket:
        return "📋 Чёрный список сетки пока пуст." if is_ban else "📋 Активных мутов в сетке пока нет."

    now = int(time.time())
    title = f"⛔ <b>ЧС сетки чатов ({len(bucket)}):</b>\n" if is_ban else f"🔇 <b>Активные муты сетки ({len(bucket)}):</b>\n"
    lines = [title]
    for uid, rec in list(bucket.items())[:25]:
        name = rec.get("name") or _lookup_display_name(mod_data, uid)
        src = html_escape(rec.get("source_title") or "Сетка")
        r_txt = html_escape(rec.get("reason") or "Не указана")
        until = int(rec.get("until") or 0)
        if until > now:
            term = f"до {time.strftime('%d.%m %H:%M', time.localtime(until))}" if is_ban else f"осталось {format_duration(until - now)}"
        else:
            term = "навсегда"
        lines.append(
            f"• {format_user_link(uid, name)} (<code>{uid}</code>) — {term}\n"
            f"  <i>Чат: {src} | Причина: {r_txt}</i>"
        )
    cmd_hint = "разбан ID" if is_ban else "размут ID"
    lines.append(f"\n<i>Снять по всей сетке:</i> <code>{cmd_hint}</code> (в группе) или <code>сетка {cmd_hint}</code>")
    return "\n".join(lines)


def _render_network_status_payload(chat_id, mod_data, show_chat_list=True, with_pm_kb=False):
    """Формирует текст (и опционально клавиатуру для ЛС) со статусом сетки чатов."""
    bans_bucket, b_ch = _prune_network_bucket("network_bans", mod_data)
    mutes_bucket, m_ch = _prune_network_bucket("network_mutes", mod_data)
    if b_ch or m_ch:
        save_mod_data(mod_data)

    enabled = is_network_enabled(mod_data)
    canon_wl = _get_canonical_whitelist(mod_data)
    active_cids = get_network_chat_ids(mod_data)
    is_group = isinstance(chat_id, int) and chat_id < 0

    lines = [
        "🕸 <b>Сетка чатов (единая модерация)</b>\n",
        f"• Глобальный режим: <b>{'✅ Включена' if enabled else '⛔ Выключена'}</b>",
    ]
    if is_group:
        if is_chat_in_network(chat_id, mod_data):
            cur_st = "✅ Подключён к сетке"
        elif is_chat_excluded_from_network(chat_id, mod_data):
            cur_st = "⛔ Исключён (-сетка)"
        else:
            cur_st = "⛔ Отключена глобально"
        lines.append(f"• Текущий чат: <b>{cur_st}</b>")

    lines.append(f"• Чатов в сетке: <b>{len(active_cids)}</b> из <b>{len(canon_wl)}</b>")
    lines.append(f"• База сетки: ЧС — <b>{len(bans_bucket)}</b> | Муты — <b>{len(mutes_bucket)}</b>")

    buttons = []
    if with_pm_kb:
        toggle_lbl = "⛔ Выключить сетку" if enabled else "✅ Включить сетку"
        buttons.append([{"text": toggle_lbl, "callback_data": "net_toggle"}])

    if show_chat_list and canon_wl:
        lines.append("\n<b>Чаты белого списка:</b>")
        for cid_s, info in list(canon_wl.items())[:20]:
            title = str(info.get("title") or f"Чат {cid_s}")
            excl = is_chat_excluded_from_network(cid_s, mod_data)
            badge = "⛔ Исключён" if excl else ("✅ В сетке" if enabled else "⏸ Ожидание")
            lines.append(f"• <b>{html_escape(title)}</b> (<code>{cid_s}</code>) — {badge}")
            if with_pm_kb and len(buttons) < 12:
                btn_icon = "⛔" if excl else "✅"
                buttons.append([{"text": f"{btn_icon} {title[:22]}", "callback_data": f"net_chat:{cid_s}"}])
    elif not canon_wl:
        lines.append("\n<i>Белый список чатов пуст. Добавьте чаты через +чат.</i>")

    lines.append(
        "\n<i>Команды:</i> <code>сетка баны</code>, <code>сетка муты</code>"
        + ("\n<code>+сетка</code> / <code>-сетка</code>, <code>сетка вкл</code> / <code>сетка выкл</code>" if (with_pm_kb or is_group) else "")
    )

    kb = None
    if with_pm_kb:
        buttons.append([
            {"text": f"⛔ ЧС ({len(bans_bucket)})", "callback_data": "net_bans"},
            {"text": f"🔇 Муты ({len(mutes_bucket)})", "callback_data": "net_mutes"},
        ])
        buttons.append([{"text": "🔄 Обновить", "callback_data": "net_refresh"}])
        kb = {"inline_keyboard": buttons}
    return "\n".join(lines), kb


def _set_chat_network_membership(target_cid, target_title, include, actor_disp, mod_data):
    """Включает или исключает конкретный чат из сетки и сохраняет изменения."""
    excluded = mod_data.setdefault("network_settings", {}).setdefault("excluded_chats", {})
    cands = normalize_chat_candidates(target_cid) + [str(target_cid).strip()]
    if include:
        for cand in cands:
            excluded.pop(cand, None)
    else:
        for cand in cands:
            if cand != str(target_cid):
                excluded.pop(cand, None)
        excluded[str(target_cid)] = {"title": target_title, "by": actor_disp, "time": int(time.time())}
    save_mod_data(mod_data)


def _execute_network_creator_action(sub_action, chat_id, target_chat_arg, actor_id, actor_disp, mod_data, reply_fn):
    """Выполняет действия создателя по управлению сеткой (вкл/выкл чата, глобально, снятие по ID)."""
    if sub_action in ("global_on", "global_off"):
        en = (sub_action == "global_on")
        mod_data.setdefault("network_settings", {})["enabled"] = en
        save_mod_data(mod_data)
        reply_fn("🕸 Глобальная сетка чатов <b>включена</b>!" if en else "🕸 Глобальная сетка чатов <b>выключена</b>.")
        return

    if sub_action in ("chat_on", "chat_off"):
        if target_chat_arg:
            t_cid, t_title = _find_canonical_wl_chat(target_chat_arg, mod_data)
        else:
            t_cid, t_title = _find_canonical_wl_chat(chat_id, mod_data)
        if not t_cid:
            reply_fn("⚠️ Чат не найден в белом списке. Сначала добавьте его командой <code>+чат</code>.")
            return
        include = (sub_action == "chat_on")
        _set_chat_network_membership(t_cid, t_title, include, actor_disp, mod_data)
        if include:
            reply_fn(f"✅ Чат <b>{html_escape(t_title)}</b> (<code>{t_cid}</code>) подключён к сетке!")
        else:
            reply_fn(f"⛔ Чат <b>{html_escape(t_title)}</b> (<code>{t_cid}</code>) отключён от сетки.")
        return

    if sub_action in ("unban_net", "unmute_net"):
        raw_t = (target_chat_arg or "").strip()
        if not raw_t or not raw_t.lstrip("-").isdigit():
            uname_tok = raw_t.lstrip("@").lower()
            resolved = _KNOWN_USERS.get(uname_tok, (None, None))[0] if uname_tok else None
            raw_t = resolved or ""
        if not raw_t or not raw_t.isdigit():
            reply_fn("ℹ️ Укажите ID или @username участника: <code>сетка разбан ID</code> / <code>сетка размут ID</code>.")
            return
        uid = int(raw_t)
        uid_s = str(uid)
        act_kind = "unban" if sub_action == "unban_net" else "unmute"
        bucket_name = "network_bans" if act_kind == "unban" else "network_mutes"
        removed_net = mod_data.get(bucket_name, {}).pop(uid_s, None)
        u_name = (removed_net.get("name") if isinstance(removed_net, dict) else None) or _lookup_display_name(mod_data, uid_s)
        u_link = format_user_link(uid, u_name)
        actor_link = format_user_link(actor_id, actor_disp)
        cleared = 0
        for p_cid in get_network_chat_ids(mod_data):
            p_api_cid = _to_api_chat_id(p_cid)
            if act_kind == "unban":
                res = api("unbanChatMember", chat_id=p_api_cid, user_id=uid, only_if_banned=True)
                if res.get("ok"):
                    _clear_chat_entry_local(mod_data, p_api_cid, uid, remove_ban=True)
                    cleared += 1
                    send_mod_log(p_api_cid, f"🕸 <b>Сетка → Разбан:</b> {u_link} (<code>{uid_s}</code>)\nСоздатель: {actor_link}")
            else:
                if _has_chat_entry(mod_data, "chat_mutes", p_api_cid, uid):
                    res = api("restrictChatMember", chat_id=p_api_cid, user_id=uid, permissions=get_chat_default_permissions(p_api_cid))
                    if res.get("ok"):
                        _clear_chat_entry_local(mod_data, p_api_cid, uid, remove_captcha=True, remove_mute=True)
                        cleared += 1
                        send_mod_log(p_api_cid, f"🕸 <b>Сетка → Размут:</b> {u_link} (<code>{uid_s}</code>)\nСоздатель: {actor_link}")
        save_mod_data(mod_data)
        word = "разблокирован в сетке" if act_kind == "unban" else "размучен в сетке"
        reply_fn(f"✅ {u_link} {word} (затронуто чатов: <b>{cleared}</b>).")


def handle_network_command(message, sub_action, target_chat_arg=None):
    """Обрабатывает команды управления сеткой чатов внутри группы."""
    chat_id = message["chat"]["id"]
    thread_id = message.get("message_thread_id")
    message_id = message.get("message_id")
    sender = message.get("from", {})
    sender_id = sender.get("id")
    sender_uname = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    actor_rank = get_user_chat_rank(chat_id, sender_id, sender_uname, sender_chat_id=sender_chat_id)
    is_creator = is_creator_user(sender_id, sender_uname) or actor_rank >= RANK_CREATOR
    actor_disp = _actor_display_for_message(message, sender, sender_id, chat_id, sender_chat_id)

    def reply_fn(txt):
        return send_group_msg(chat_id, txt, thread_id=thread_id, reply_to=message_id)

    if sub_action in ("global_on", "global_off", "chat_on", "chat_off", "unban_net", "unmute_net"):
        if not is_creator:
            reply_fn("⛔ Управление настройками сетки доступно только 👑 Создателю.")
            return
        _execute_network_creator_action(sub_action, chat_id, target_chat_arg, sender_id, actor_disp, load_mod_data(), reply_fn)
        return

    if sub_action == "bans":
        if actor_rank < RANK_ADMIN:
            reply_fn("⛔ Просмотр ЧС сетки доступен ⭐️ Админам и 👑 Создателю.")
            return
        reply_fn(_format_network_list_html("network_bans", load_mod_data()))
        return

    if sub_action == "mutes":
        if actor_rank < RANK_MODER:
            reply_fn("⛔ Просмотр мутов сетки доступен от ранга 🛡 Модер.")
            return
        reply_fn(_format_network_list_html("network_mutes", load_mod_data()))
        return

    if actor_rank < RANK_MODER:
        reply_fn("⛔ Статус сетки доступен от ранга 🛡 Модер.")
        return
    txt, _ = _render_network_status_payload(chat_id, load_mod_data(), show_chat_list=(actor_rank >= RANK_ADMIN), with_pm_kb=False)
    reply_fn(txt)


def _handle_network_callback(callback, data, chat_id, message_id):
    """Inline-управление сеткой чатов в ЛС создателя."""
    mod_data = load_mod_data(force=True)
    if data == "net_toggle":
        new_en = not is_network_enabled(mod_data)
        mod_data.setdefault("network_settings", {})["enabled"] = new_en
        save_mod_data(mod_data)
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="✅ Сетка включена" if new_en else "⛔ Сетка выключена")
    elif data.startswith("net_chat:"):
        target_cid = data.split(":", 1)[1]
        canon_cid, title = _find_canonical_wl_chat(target_cid, mod_data)
        if not canon_cid:
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Чат не найден в белом списке.", show_alert=True)
            return
        was_excluded = is_chat_excluded_from_network(canon_cid, mod_data)
        _set_chat_network_membership(canon_cid, title, was_excluded, f"@{CREATOR_USERNAME}", mod_data)
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="✅ Подключён к сетке" if was_excluded else "⛔ Отключён от сетки")
    elif data in ("net_bans", "net_mutes"):
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
        b_name = "network_bans" if data == "net_bans" else "network_mutes"
        txt = _format_network_list_html(b_name, mod_data)
        kb = {"inline_keyboard": [[{"text": "◀ Назад к сетке", "callback_data": "net_refresh"}]]}
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=txt, reply_markup=kb, parse_mode="HTML")
        return
    else:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="🔄 Обновлено")

    txt, kb = _render_network_status_payload(chat_id, mod_data, show_chat_list=True, with_pm_kb=True)
    api("editMessageText", chat_id=chat_id, message_id=message_id, text=txt, reply_markup=kb, parse_mode="HTML")


def _handle_whitelist_callback(callback, data, chat_id, message_id, user_id):
    """Inline-управление белым списком чатов (только создатель)."""
    if data.startswith("add_chat:"):
        cid = data.split(":", 1)[1]
        real_id, real_title = add_whitelisted_chat(cid, added_by=user_id)
        if not real_id:
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Некорректный ID чата", show_alert=True)
            return
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="✅ Чат добавлен в белый список!")
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=f"✅ Чат <b>{html_escape(real_title)}</b> (<code>{real_id}</code>) добавлен в белый список бота.", parse_mode="HTML")
        return

    if data.startswith("del_chat:"):
        remove_whitelisted_chat(data.split(":", 1)[1])
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="❌ Чат удалён из белого списка!")
    else:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="🔄 Обновлено")

    wl = load_mod_data(force=True).get("whitelisted_chats", {})
    unique_chats = {
        c_k: info for c_k, info in wl.items()
        if str(c_k).lower() not in ("none", "null") and isinstance(info, dict) and "target_id" not in info
    }
    if not unique_chats:
        api("editMessageText", chat_id=chat_id, message_id=message_id, text="⚪ Белый список чатов пуст.")
        return

    lines = ["⚪ <b>Белый список разрешённых чатов:</b>\n"]
    buttons = []
    for c_id, info in unique_chats.items():
        title = info.get("title", f"Чат {c_id}")
        lines.append(f"• <b>{html_escape(title)}</b> (ID: <code>{c_id}</code>)")
        buttons.append([{"text": f"❌ Удалить {title[:20]}", "callback_data": f"del_chat:{c_id}"}])
    buttons.append([{"text": "🔄 Обновить", "callback_data": "wl_refresh"}])
    lines.append("\n<i>Управление:</i> <code>+чат ID [название]</code> или <code>-чат ID</code>")
    api("editMessageText", chat_id=chat_id, message_id=message_id, text="\n".join(lines), reply_markup={"inline_keyboard": buttons}, parse_mode="HTML")


def _handle_creator_admin_callback(callback, data, chat_id, message_id):
    """Inline-кнопки управления игроками в ЛС создателя."""
    def edit(text, keyboard):
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=keyboard)

    if data == "noop":
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
    elif data == "sr":
        search_pending[chat_id] = True
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
        edit("🔍 Отправь @username, ник или ID для поиска.", {"inline_keyboard": []})
    elif data.startswith("bt:"):
        _, mode, page, uid = data.split(":", 3)
        toggle_ban(uid)
        query = search_query.get(chat_id) if mode == "s" else None
        text, keyboard = render_users(int(page), mode, query)
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
        edit(text, keyboard)
    elif data.startswith(("pl:", "sp:")):
        mode = "a" if data.startswith("pl:") else "s"
        page = int(data.split(":", 1)[1])
        query = search_query.get(chat_id) if mode == "s" else None
        text, keyboard = render_users(page, mode, query)
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
        edit(text, keyboard)


def handle_callback(callback):
    """Нажатия на inline-кнопки."""
    data = callback.get("data", "")
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    cb_sender = callback.get("from", {})
    if cb_sender and not cb_sender.get("is_bot") and cb_sender.get("id"):
        register_known_user(cb_sender.get("id"), cb_sender.get("username"), format_user_display(cb_sender))
    user_id = str(cb_sender.get("id", ""))
    user_name = cb_sender.get("username")
    is_creator = is_creator_user(user_id, user_name)

    if data.startswith(("c_ok:", "c_no:")):
        _handle_symbol_captcha_callback(callback, data, chat_id, message_id, user_id, is_creator)
        return
    if data.startswith("verify_pass_"):
        handle_captcha_callback(callback)
        return
    if data.startswith(("m_unmute:", "m_unwarn:", "m_unban:")):
        _handle_mod_action_callback(callback, data, chat_id, message_id, cb_sender, user_id, user_name)
        return
    if data.startswith("h_"):
        _handle_help_nav_callback(callback, data, message, chat_id, message_id, user_id, user_name, is_creator)
        return
    if data == "toggle_hidden":
        new_value = toggle_hidden(user_id)
        if new_value is None:
            api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⚠️ Настройки временно недоступны.", show_alert=True)
            return
        api("answerCallbackQuery", callback_query_id=callback.get("id"))
        api("editMessageText", chat_id=chat_id, message_id=message_id, text=settings_text(user_id), reply_markup=settings_keyboard(user_id))
        return

    if not is_creator:
        api("answerCallbackQuery", callback_query_id=callback.get("id"), text="⛔ Доступно только создателю.", show_alert=True)
        return

    if data.startswith(("add_chat:", "del_chat:")) or data == "wl_refresh":
        _handle_whitelist_callback(callback, data, chat_id, message_id, user_id)
        return
    if data in ("net_toggle", "net_refresh", "net_bans", "net_mutes") or data.startswith("net_chat:"):
        _handle_network_callback(callback, data, chat_id, message_id)
        return

    _handle_creator_admin_callback(callback, data, chat_id, message_id)


def _is_creator_group_command(text, bot_name):
    """Определяет, является ли сообщение создателя командой для автоактивации чата."""
    if not text:
        return False
    t = text.strip()
    if t.startswith(("/", "!")):
        return True
    parts = t.split()
    if not parts:
        return False
    if len(parts) >= 2 and parts[0] in ("+", "-"):
        parts = [parts[0] + parts[1]] + parts[2:]
    first_raw = parts[0].lower().rstrip(":,!/")
    if first_raw in (f"@{bot_name}", "@sporetdbot", "бот", "bot"):
        return True
    first_w = parts[0].lower().lstrip("!/").split("@")[0]
    known_group_cmds = {
        "+чат", "добавитьчат", "вайтлист", "активировать", "addchat", "-чат", "удалитьчат", "delchat",
        "сетка", "+сетка", "-сетка", "net", "+net", "-net", "сеть",
        "помощь", "хелп", "help", "команды", "правила", "+правила", "-правила", "сетправила", "сбросправила",
        "тест", "чек", "test", "check", "статус",
        "приветствие", "сетприветствие", "топик", "сеттопик", "-приветствие", "-топик", "сбростопик", "сбросприветствие",
        "модлог", "сетлог", "лог", "-модлог", "сброслог", "-лог",
        "капча", "проверка", "captcha", "testcaptcha", "тесткапча", "ид", "id",
        "ранг", "мойранг", "ктоя", "whoami", "rank", "состав", "админы", "модеры", "персонал", "команда", "ранги", "staff",
        "админ", "+админ", "-админ", "модер", "+модер", "-модер", "повысить", "понизить", "снять", "разжаловать", "назначить", "сделать", "дать", "выдать",
        "-смс", "-sms", "чистка", "очистить", "пин", "закрепить", "закреп", "открепить", "анпин", "открепитьвсе",
        "тишина", "молчать", "размолчать", "закрыть", "открыть", "банлист", "забаненные", "мутлист", "муты", "варнлист", "анмут", "анбан", "+кик",
    }
    return first_w in known_group_cmds or first_w in MOD_MAP


def _find_pending_captcha_key(mod_data, chat_id, user_id):
    """Возвращает ключ активной капчи пользователя в чате или None."""
    pending_map = mod_data.get("pending_captcha", {})
    uid_str = str(user_id).strip()
    for cand in normalize_chat_candidates(chat_id) + [str(chat_id).strip()]:
        key = f"{cand}_{uid_str}"
        if key in pending_map:
            return key
    return None


def _handle_edited_message(edited_message):
    """Фиксирует автора и удаляет правки от пользователей, не прошедших капчу."""
    ed_chat = edited_message.get("chat", {})
    ed_cid = ed_chat.get("id")
    ed_sender = edited_message.get("from", {})
    ed_uid = str(ed_sender.get("id", ""))
    ed_uname = ed_sender.get("username")
    if ed_uid and not ed_sender.get("is_bot"):
        register_known_user(ed_uid, ed_uname, format_user_display(ed_sender, ed_uid))
    if ed_chat.get("type") in ("group", "supergroup") and is_chat_whitelisted(ed_cid) and ed_uid:
        mod_data = load_mod_data()
        if _find_pending_captcha_key(mod_data, ed_cid, ed_uid):
            if not (is_creator_user(ed_uid, ed_uname) or get_user_chat_rank(ed_cid, ed_uid, ed_uname) >= RANK_MODER):
                try:
                    api("deleteMessage", chat_id=ed_cid, message_id=edited_message.get("message_id"))
                except Exception:
                    pass


def _collect_known_users_from_message(message, thread_id):
    """Пакетно регистрирует всех участников из сообщения (отправитель, реплай, форвард, text_mention)."""
    users = []
    sender = message.get("from", {})
    if sender.get("id") and not sender.get("is_bot"):
        users.append(sender)

    reply_to = message.get("reply_to_message")
    if reply_to and not _is_topic_service_reply(reply_to, thread_id):
        rf = reply_to.get("from")
        if isinstance(rf, dict) and not rf.get("is_bot") and rf.get("id") != 777000:
            users.append(rf)

    fwd_origin = message.get("forward_origin") or {}
    fwd_u = fwd_origin.get("sender_user") if fwd_origin.get("type") == "user" else message.get("forward_from")
    if isinstance(fwd_u, dict):
        users.append(fwd_u)

    for ent in list(message.get("entities", [])) + list(message.get("caption_entities", [])):
        if ent.get("type") == "text_mention" and isinstance(ent.get("user"), dict):
            users.append(ent["user"])

    register_known_users_batch(users)


def _handle_group_unwhitelisted(message, chat, chat_id, thread_id, user_id, username, text, bot_name):
    """Обрабатывает сообщения в невайтлищенной группе. Возвращает True, если чат активирован и команду нужно выполнить."""
    parts = text.split() if text else []
    raw_first = parts[0].lower() if parts else ""
    if raw_first.startswith("/") and "@" in raw_first:
        target_bot = raw_first.split("@", 1)[1]
        if target_bot not in (bot_name, "sporetdbot"):
            return False
    first_w = raw_first.lstrip("!/").split("@")[0]

    if is_creator_user(user_id, username):
        if _is_creator_group_command(text, bot_name):
            add_whitelisted_chat(chat_id, chat.get("title"), user_id)
            if first_w in ("+чат", "добавитьчат", "вайтлист", "активировать", "addchat"):
                send_group_msg(
                    chat_id,
                    f"✅ Чат <b>{html_escape(chat.get('title', chat_id))}</b> успешно добавлен в белый список!\nБот активирован и готов к работе.",
                    thread_id=thread_id,
                    reply_to=message.get("message_id"),
                )
                return False
            return True
        return False

    explicit_attempt_words = (
        "помощь", "правила", "help", "rules", "команды",
        "ранг", "состав", "мут", "бан", "кик", "варн", "капча", "админ",
        "модер", "снять", "инфо", "справка", "-смс", "чистка", "пин",
    )
    if text.startswith(("/", "!")) or (len(parts) == 1 and first_w in explicit_attempt_words):
        send_group_msg(
            chat_id,
            "⚠️ Бот в этой группе ещё не активирован создателем.\n"
            "Для активации создатель бота должен написать команду <code>+чат</code> (или любую команду) в чате, либо добавить группу в белый список в ЛС.",
            thread_id=thread_id,
            reply_to=message.get("message_id"),
        )
    return False


def _handle_group_service_events(message, chat_id, thread_id):
    """Удаляет сервисные уведомления входа/выхода и запускает капчу. Возвращает True, если обработано."""
    new_members = message.get("new_chat_members") or ([message["new_chat_participant"]] if message.get("new_chat_participant") else None)
    if new_members:
        register_known_users_batch(new_members)
        mid = message.get("message_id")
        del_res = api("deleteMessage", chat_id=chat_id, message_id=mid)
        if not del_res.get("ok"):
            print(f"[WARN] deleteMessage failed for new_chat_members: {del_res}")
        handle_new_chat_members(chat_id, new_members, mid, thread_id)
        return True

    left_u = message.get("left_chat_member")
    if left_u:
        if left_u.get("id") and not left_u.get("is_bot"):
            register_known_user(left_u.get("id"), left_u.get("username"), format_user_display(left_u))
            clear_user_pending_captcha(chat_id, left_u["id"])
            clear_chat_mute(chat_id, left_u["id"])
        mid = message.get("message_id")
        del_res = api("deleteMessage", chat_id=chat_id, message_id=mid)
        if not del_res.get("ok"):
            print(f"[WARN] deleteMessage failed for left_chat_member: {del_res}")
        return True
    return False


def _check_pending_captcha_gate(message, chat_id, thread_id, sender, user_id, username, sender_chat_id):
    """Удаляет сообщения участников с непройденной капчей и шлёт редкое напоминание. Возвращает True если заблокировано."""
    mod_data = load_mod_data()
    pending_key = _find_pending_captcha_key(mod_data, chat_id, user_id)
    if not pending_key:
        return False
    if is_creator_user(user_id, username) or get_user_chat_rank(chat_id, user_id, username, sender_chat_id=sender_chat_id) >= RANK_MODER:
        mod_data["pending_captcha"].pop(pending_key, None)
        save_mod_data(mod_data)
        return False

    try:
        api("deleteMessage", chat_id=chat_id, message_id=message.get("message_id"))
    except Exception:
        pass
    entry_pc = mod_data["pending_captcha"][pending_key]
    if time.time() - entry_pc.get("last_remind", 0) > 15:
        old_rem_id = entry_pc.get("remind_msg_id")
        if old_rem_id:
            try:
                api("deleteMessage", chat_id=chat_id, message_id=old_rem_id)
            except Exception:
                pass
        verify_url = f"https://t.me/{get_bot_username()}?start=verify_{chat_id}"
        remind_kb = {"inline_keyboard": [[{"text": "🚪 Пройти капчу", "url": verify_url}]]}
        u_disp = html_escape(sender.get("first_name") or "Участник")
        rem_res = send_group_msg(
            chat_id,
            f"⚠️ <b>{u_disp}</b>, сообщения заблокированы до прохождения проверки!\nНажмите кнопку ниже:",
            thread_id=thread_id,
            keyboard=remind_kb,
        )
        entry_pc["last_remind"] = time.time()
        if rem_res.get("ok") and rem_res.get("result", {}).get("message_id"):
            entry_pc["remind_msg_id"] = rem_res["result"]["message_id"]
        save_mod_data(mod_data)
    return True


def _parse_group_command(text, bot_name):
    """Разбирает команду группы (снятие @bot/бот/!/, склейка '+ админ')."""
    lines_raw = text.splitlines()
    line1_text = lines_raw[0].strip() if lines_raw else ""
    extra_reason = "\n".join(lines_raw[1:]).strip()
    parts = line1_text.split() if line1_text else []

    while parts:
        tok_clean = parts[0].lower().rstrip(":,!/")
        if tok_clean in (f"@{bot_name}", "@sporetdbot", "бот", "bot") or parts[0] in ("!", "/"):
            parts = parts[1:]
        else:
            break

    if not parts and extra_reason:
        rest_lines = extra_reason.splitlines()
        parts = rest_lines[0].strip().split()
        extra_reason = "\n".join(rest_lines[1:]).strip()

    if len(parts) >= 2 and parts[0] in ("+", "-"):
        parts = [parts[0] + parts[1]] + parts[2:]
    if not parts:
        return None

    raw_token = parts[0].lower()
    if raw_token.startswith("/") and "@" in raw_token:
        target_bot = raw_token.split("@", 1)[1]
        if target_bot not in (bot_name, "sporetdbot"):
            return None

    first_token = raw_token.split("@")[0]
    clean_token = first_token.lstrip("!/").rstrip("?!.,:").lower()
    phrase_l1 = " ".join(parts).lower().lstrip("!/").rstrip("?!.,:")
    return first_token, clean_token, phrase_l1, parts, extra_reason


def _send_test_captcha_pm(chat_id, thread_id, message_id, user_id):
    """Удаляет команду из чата и отправляет тестовую капчу в ЛС."""
    try:
        api("deleteMessage", chat_id=chat_id, message_id=message_id)
    except Exception:
        pass
    captcha_text, captcha_kb, _ = generate_symbol_captcha("test", user_id)
    pm_res = send_message(user_id, f"🧪 *Тестовая проверка:*\n\n{captcha_text}", keyboard=captcha_kb)
    if not pm_res.get("ok"):
        send_group_msg(
            chat_id,
            "ℹ️ Откройте личку бота и нажмите <b>Start</b>, чтобы получать тестовую капчу.",
            thread_id=thread_id,
            keyboard={"inline_keyboard": [[{"text": "🤖 Открыть бота", "url": f"https://t.me/{get_bot_username()}?start=verify_test"}]]},
        )


def _handle_group_status_cmd(chat_id, thread_id, message_id):
    """Выводит диагностику прав бота и привязок чата (тест / статус)."""
    bot_me = get_bot_info() or api("getMe").get("result", {})
    bot_perms = api("getChatMember", chat_id=chat_id, user_id=bot_me.get("id")).get("result", {})
    mod_data = load_mod_data()
    is_pinned_top, pinned_tid = get_pinned_welcome_topic(mod_data, chat_id)
    pinned_disp = (str(pinned_tid) if pinned_tid else "General") if is_pinned_top else "не задан"
    cands = normalize_chat_candidates(chat_id)
    has_log = any(c in mod_data.get("mod_logs", {}) for c in cands)
    has_rules = any(c in mod_data.get("chat_rules", {}) for c in cands)
    is_locked = any(c in mod_data.get("saved_chat_perms", {}) for c in cands)
    in_net = is_chat_in_network(chat_id, mod_data)
    net_peers = len(get_network_chat_ids(mod_data))
    send_group_msg(
        chat_id,
        f"🤖 <b>SporeTD Bot активен в этой ветке!</b>\n\n"
        f"📍 <b>ID чата:</b> <code>{chat_id}</code>\n"
        f"🧵 <b>Топик:</b> <code>{thread_id or 'General'}</code> (капча: <code>{pinned_disp}</code>)\n"
        f"📋 <b>Модлог:</b> <b>{'включён' if has_log else 'выключен'}</b> | 📜 Правила: <b>{'есть' if has_rules else 'нет'}</b> | 🔒 Тишина: <b>{'да' if is_locked else 'нет'}</b>\n"
        f"🕸 <b>Сетка:</b> <b>{'включена' if in_net else 'отключена'}</b> (чатов в сетке: <b>{net_peers}</b>)\n"
        f"👑 <b>Статус бота:</b> <code>{html_escape(bot_perms.get('status', 'unknown'))}</code>\n"
        f"🗑 Удаление сообщений: <b>{'✅' if bot_perms.get('can_delete_messages', False) else '❌'}</b>\n"
        f"🔇 Ограничение/мут: <b>{'✅' if bot_perms.get('can_restrict_members', False) else '❌'}</b>\n"
        f"📌 Закрепление: <b>{'✅' if bot_perms.get('can_pin_messages', False) else '❌'}</b>\n"
        f"📂 Управление темами: <b>{'✅' if bot_perms.get('can_manage_topics', False) else '❌'}</b>",
        thread_id=thread_id,
        reply_to=message_id,
    )


def _handle_group_captcha_cmd(message, chat_id, thread_id, user_id, user_rank, reply_to, has_text_mention, parts, bot_info):
    """Обрабатывает вызов проверки участника (капча [@user]) или тест в ЛС."""
    message_id = message.get("message_id")
    if user_rank < RANK_MODER:
        send_group_msg(chat_id, "⛔ Вызов проверки доступен от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
        return
    if reply_to or has_text_mention or any(_extract_target_token(a) or a.isdigit() for a in parts[1:]):
        t_id, t_name, _, err = resolve_command_target(message, parts[1:], chat_id)
        if not t_id:
            send_group_msg(chat_id, err or "ℹ️ Ответьте на сообщение участника или укажите <code>капча @username</code>.", thread_id=thread_id, reply_to=message_id)
            return
        if bot_info.get("id") and str(t_id) == str(bot_info["id"]):
            send_group_msg(chat_id, "🤖 Нельзя вызвать проверку для бота.", thread_id=thread_id, reply_to=message_id)
            return
        t_uname = _get_verified_username(t_id)
        t_rank = get_user_chat_rank(chat_id, t_id, t_uname)
        if is_creator_user(t_id, t_uname) or t_rank == RANK_CREATOR:
            send_group_msg(chat_id, "👑 Нельзя вызвать проверку для Создателя.", thread_id=thread_id, reply_to=message_id)
            return
        if user_rank <= t_rank and user_rank < RANK_CREATOR:
            send_group_msg(chat_id, "⚠️ Нельзя вызвать проверку для равного или старшего по рангу.", thread_id=thread_id, reply_to=message_id)
            return
        t_dict = {"id": t_id, "first_name": t_name or f"ID:{t_id}", "username": t_uname}
        handle_new_chat_members(chat_id, [t_dict], message_id, thread_id, force=True)
    else:
        _send_test_captcha_pm(chat_id, thread_id, message_id, user_id)


def _handle_group_topic_or_log_cmd(chat_id, thread_id, message_id, user_rank, clean_token, parts):
    """Обрабатывает привязку топика приветствий и модлога. Возвращает True если команда распознана."""
    is_explicit_prefix = parts[0].startswith(("/", "!"))
    if clean_token in ("приветствие", "сетприветствие", "топик", "сеттопик", "settopic", "setwelcome") and (len(parts) == 1 or is_explicit_prefix):
        if user_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Настраивать тему приветствий могут только ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return True
        mod_data = load_mod_data()
        mod_data.setdefault("chat_topics", {})
        for cand in normalize_chat_candidates(chat_id):
            if cand != str(chat_id):
                mod_data["chat_topics"].pop(cand, None)
        mod_data["chat_topics"][str(chat_id)] = thread_id if thread_id is not None else 0
        save_mod_data(mod_data)
        send_group_msg(chat_id, f"✅ Тема закреплена для приветствий и капчи!\n🧵 <b>ID темы:</b> <code>{thread_id or 'General'}</code>\nБот будет писать приветствия только сюда.", thread_id=thread_id, reply_to=message_id)
        return True

    if clean_token in ("-приветствие", "-топик", "сбростопик", "сбросприветствие", "unsettopic", "unsetwelcome") and (len(parts) == 1 or is_explicit_prefix):
        if user_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Сбрасывать тему приветствий могут только ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return True
        mod_data = load_mod_data()
        for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
            mod_data.get("chat_topics", {}).pop(cand, None)
        save_mod_data(mod_data)
        send_group_msg(chat_id, "✅ Закрепление темы для приветствий снято.\nПриветствия будут приходить в тему по умолчанию.", thread_id=thread_id, reply_to=message_id)
        return True

    log_off_arg = len(parts) > 1 and parts[1].lower() in ("выкл", "откл", "off", "сброс", "удалить", "-")
    log_on_arg = len(parts) == 1 or (len(parts) == 2 and parts[1].lower() in ("вкл", "on", "+"))
    if clean_token in ("-модлог", "сброслог", "-лог", "unsetlog") or (clean_token in ("модлог", "лог", "modlog") and log_off_arg):
        if user_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Управлять модлогом могут ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return True
        mod_data = load_mod_data()
        for cand in normalize_chat_candidates(chat_id) + [str(chat_id)]:
            mod_data.get("mod_logs", {}).pop(cand, None)
        save_mod_data(mod_data)
        send_group_msg(chat_id, "📋 Модлог в этом чате отключён.", thread_id=thread_id, reply_to=message_id)
        return True

    if (clean_token in ("модлог", "сетлог", "modlog") and len(parts) <= 2) or (clean_token == "лог" and (log_on_arg or is_explicit_prefix)):
        if user_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Настраивать модлог могут ⭐️ Админы и 👑 Создатель.", thread_id=thread_id, reply_to=message_id)
            return True
        mod_data = load_mod_data()
        mod_data.setdefault("mod_logs", {})[str(chat_id)] = {"chat_id": chat_id, "thread_id": thread_id}
        save_mod_data(mod_data)
        send_group_msg(
            chat_id,
            f"📋 <b>Модлог включён!</b>\nВсе наказания и смены ролей будут дублироваться в эту ветку (<code>{thread_id or 'General'}</code>).\n<i>Отключить:</i> <code>-модлог</code>",
            thread_id=thread_id,
            reply_to=message_id,
        )
        return True
    return False


def _handle_id_query(message, chat_id, thread_id, user_id, user_rank, reply_to, has_text_mention, first_token, parts):
    """Показывает ID пользователя, чата и темы (id / ид / /id для Модер+)."""
    message_id = message.get("message_id")
    if user_rank < RANK_MODER:
        if first_token.startswith(("/", "!")) or reply_to is not None or has_text_mention or len(parts) > 1:
            send_group_msg(chat_id, "⛔ Команда доступна от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
        return
    has_target = reply_to is not None or has_text_mention or any(_extract_target_token(a) or a.isdigit() for a in parts[1:])
    if has_target:
        t_id, t_name, _, err = resolve_command_target(message, parts[1:], chat_id)
        if not t_id:
            send_group_msg(chat_id, err or "⚠️ Не удалось определить пользователя.", thread_id=thread_id, reply_to=message_id)
            return
        send_group_msg(
            chat_id,
            f"🆔 <b>Информация об ID:</b>\n"
            f"• Пользователь: {format_user_link(t_id, t_name)}\n"
            f"• User ID: <code>{t_id}</code>\n"
            f"• Chat ID: <code>{chat_id}</code>\n"
            f"• Топик: <code>{thread_id or 'General'}</code>",
            thread_id=thread_id,
            reply_to=message_id,
        )
        return
    send_group_msg(
        chat_id,
        f"🆔 <b>Текущие ID:</b>\n"
        f"• Ваш User ID: <code>{user_id}</code>\n"
        f"• Chat ID: <code>{chat_id}</code>\n"
        f"• Топик: <code>{thread_id or 'General'}</code>",
        thread_id=thread_id,
        reply_to=message_id,
    )


def _dispatch_network_group_command(message, user_rank, first_token, clean_token, phrase_l1, parts):
    """Разбирает и выполняет команды сетки в группе (без ложных срабатываний на речь)."""
    is_prefixed = first_token.startswith(("/", "!", "+", "-"))
    has_id_arg = len(parts) == 2 and (parts[1].lstrip("-").isdigit() or parts[1].startswith("@"))
    if clean_token in ("+сетка", "+net") and (len(parts) == 1 or is_prefixed or has_id_arg):
        handle_network_command(message, "chat_on", parts[1] if len(parts) > 1 else None)
        return True
    if clean_token in ("-сетка", "-net") and (len(parts) == 1 or is_prefixed or has_id_arg):
        handle_network_command(message, "chat_off", parts[1] if len(parts) > 1 else None)
        return True
    if phrase_l1 in ("включить сетку", "вкл сетку"):
        handle_network_command(message, "global_on")
        return True
    if phrase_l1 in ("выключить сетку", "отключить сетку", "выкл сетку"):
        handle_network_command(message, "global_off")
        return True
    if phrase_l1 in ("статус сетки", "сетка статус"):
        handle_network_command(message, "status")
        return True
    if clean_token not in ("сетка", "net", "сеть"):
        return False

    if len(parts) == 1:
        if user_rank < RANK_MODER and not first_token.startswith(("/", "!")):
            return False
        handle_network_command(message, "status")
        return True

    sub = parts[1].lower().rstrip("?!.,:")
    sub_arg = parts[2] if len(parts) > 2 else None
    sub_map = {
        "вкл": "global_on", "включить": "global_on", "on": "global_on",
        "выкл": "global_off", "выключить": "global_off", "отключить": "global_off", "off": "global_off",
        "баны": "bans", "банлист": "bans", "чс": "bans", "bans": "bans",
        "муты": "mutes", "мутлист": "mutes", "mutes": "mutes",
        "статус": "status", "чаты": "status", "инфо": "status", "status": "status",
        "+": "chat_on", "добавить": "chat_on",
        "-": "chat_off", "удалить": "chat_off", "убрать": "chat_off", "исключить": "chat_off",
        "разбан": "unban_net", "анбан": "unban_net", "unban": "unban_net",
        "размут": "unmute_net", "анмут": "unmute_net", "unmute": "unmute_net",
    }
    action = sub_map.get(sub)
    if action and (len(parts) == 2 or action in ("chat_on", "chat_off", "unban_net", "unmute_net") and len(parts) == 3):
        handle_network_command(message, action, sub_arg)
        return True
    if first_token.startswith(("/", "!")):
        handle_network_command(message, "status")
        return True
    return False


def _dispatch_group_admin_settings(message, chat, chat_id, thread_id, user_id, user_rank, is_creator, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason, bot_info):
    """Обрабатывает правила, админ-справку, капчу, статус, id, топик, модлог и +/-чат. Возвращает True если обработано."""
    message_id = message.get("message_id")

    if clean_token in ("id", "ид") and (
        len(parts) == 1 or first_token.startswith(("/", "!")) or reply_to is not None or has_text_mention or any(_extract_target_token(a) or a.isdigit() for a in parts[1:])
    ):
        _handle_id_query(message, chat_id, thread_id, user_id, user_rank, reply_to, has_text_mention, first_token, parts)
        return True

    if clean_token in ("+правила", "сетправила", "setrules") or (
        clean_token in ("добавить", "установить") and len(parts) > 1 and parts[1].lower().rstrip("!/") == "правила"
    ):
        body_l1 = " ".join(parts[2:] if clean_token in ("добавить", "установить") else parts[1:])
        handle_rules_command(message, "set", (body_l1 + ("\n" + extra_reason if extra_reason else "")).strip())
        return True

    if clean_token in ("-правила", "сбросправила", "delrules") or (
        clean_token in ("удалить", "сбросить", "убрать") and len(parts) > 1 and parts[1].lower().rstrip("!/") == "правила"
    ):
        handle_rules_command(message, "clear")
        return True

    if (clean_token in ("правила", "rules", "правило") and len(parts) == 1) or phrase_l1 in ("правила чата", "правила группы"):
        handle_rules_command(message, "show")
        return True

    if clean_token in ("помощь", "хелп", "help", "команды", "commands", "инфо", "справка") and (
        len(parts) == 1
        or first_token.startswith(("/", "!"))
        or (len(parts) == 2 and parts[1].lower().rstrip("?!.,:") in ("бот", "бота", "команд", "чата", "группы"))
    ):
        if user_rank < RANK_MODER:
            send_group_msg(chat_id, "⛔ Доступ к админ-командам разрешён от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
            return True
        render_help_message(chat_id, thread_id, message_id)
        return True

    if phrase_l1 in ("тест капча", "тест проверка", "test captcha") or clean_token in ("тесткапча", "testcaptcha"):
        if user_rank < RANK_MODER:
            send_group_msg(chat_id, "⛔ Проверка доступна от ранга 🛡 Модер.", thread_id=thread_id, reply_to=message_id)
            return True
        _send_test_captcha_pm(chat_id, thread_id, message_id, user_id)
        return True

    has_captcha_target = reply_to is not None or has_text_mention or any(_extract_target_token(a) or a.isdigit() for a in parts[1:])
    if clean_token in ("капча", "проверка", "captcha") and (len(parts) == 1 or first_token.startswith(("/", "!")) or has_captcha_target):
        _handle_group_captcha_cmd(message, chat_id, thread_id, user_id, user_rank, reply_to, has_text_mention, parts, bot_info)
        return True

    if clean_token in ("тест", "чек", "test", "check", "статус") and len(parts) == 1:
        if user_rank < RANK_ADMIN:
            send_group_msg(chat_id, "⛔ Команда доступна от ранга ⭐️ Админ.", thread_id=thread_id, reply_to=message_id)
            return True
        _handle_group_status_cmd(chat_id, thread_id, message_id)
        return True

    if _handle_group_topic_or_log_cmd(chat_id, thread_id, message_id, user_rank, clean_token, parts):
        return True

    if _dispatch_network_group_command(message, user_rank, first_token, clean_token, phrase_l1, parts):
        return True

    if clean_token in ("+чат", "добавитьчат", "вайтлист", "активировать", "addchat") and is_creator and (len(parts) == 1 or first_token.startswith(("/", "!", "+"))):
        add_whitelisted_chat(chat_id, chat.get("title"), user_id)
        send_group_msg(chat_id, f"✅ Чат <b>{html_escape(chat.get('title', chat_id))}</b> добавлен в белый список бота!", thread_id=thread_id, reply_to=message_id)
        return True

    if clean_token in ("-чат", "удалитьчат", "delchat") and is_creator and (len(parts) == 1 or first_token.startswith(("/", "!", "-"))):
        remove_whitelisted_chat(chat_id)
        send_group_msg(chat_id, "❌ Чат удалён из белого списка бота.", thread_id=thread_id, reply_to=message_id)
        return True

    return False


_TWO_WORD_ROLE_MAP = {
    ("снять", "админ"): "unset_admin", ("снять", "админа"): "unset_admin", ("снять", "admin"): "unset_admin",
    ("снять", "админку"): "unset_admin", ("снять", "администратора"): "unset_admin",
    ("разжаловать", "админ"): "unset_admin", ("разжаловать", "админа"): "unset_admin",
    ("снять", "модер"): "unset_moder", ("снять", "модера"): "unset_moder", ("снять", "moder"): "unset_moder",
    ("снять", "модерку"): "unset_moder", ("снять", "модератора"): "unset_moder",
    ("разжаловать", "модер"): "unset_moder", ("разжаловать", "модера"): "unset_moder",
    ("назначить", "админ"): "set_admin", ("назначить", "админа"): "set_admin", ("назначить", "админом"): "set_admin",
    ("назначить", "admin"): "set_admin", ("назначить", "админку"): "set_admin", ("назначить", "администратора"): "set_admin",
    ("сделать", "админ"): "set_admin", ("сделать", "админа"): "set_admin", ("сделать", "админом"): "set_admin",
    ("дать", "админ"): "set_admin", ("дать", "админку"): "set_admin", ("выдать", "админку"): "set_admin",
    ("назначить", "модер"): "set_moder", ("назначить", "модера"): "set_moder", ("назначить", "модером"): "set_moder",
    ("назначить", "moder"): "set_moder", ("назначить", "модерку"): "set_moder", ("назначить", "модератора"): "set_moder",
    ("сделать", "модер"): "set_moder", ("сделать", "модера"): "set_moder", ("сделать", "модером"): "set_moder",
    ("дать", "модер"): "set_moder", ("дать", "модерку"): "set_moder", ("выдать", "модерку"): "set_moder",
}

_SINGLE_WORD_ROLE_MAP = {
    "-админ": "unset_admin", "-admin": "unset_admin", "снятьадмин": "unset_admin",
    "снятьадмина": "unset_admin", "снятьadmin": "unset_admin", "снятьадминку": "unset_admin", "разжаловатьадмина": "unset_admin",
    "-модер": "unset_moder", "-moder": "unset_moder", "снятьмодер": "unset_moder",
    "снятьмодера": "unset_moder", "снятьmoder": "unset_moder", "снятьмодерку": "unset_moder", "разжаловатьмодера": "unset_moder",
    "+админ": "set_admin", "+admin": "set_admin", "админ": "set_admin", "admin": "set_admin",
    "администратор": "set_admin", "админка": "set_admin", "сделатьадмином": "set_admin", "назначитьадмина": "set_admin", "датьадминку": "set_admin",
    "+модер": "set_moder", "+moder": "set_moder", "модер": "set_moder", "moder": "set_moder",
    "модератор": "set_moder", "модерка": "set_moder", "сделатьмодером": "set_moder", "назначитьмодера": "set_moder", "датьмодерку": "set_moder",
    "повысить": "promote", "promote": "promote",
    "понизить": "downgrade", "downgrade": "downgrade",
    "снять": "demote", "разжаловать": "demote", "demote": "demote",
}


def _dispatch_warn_or_unpunish_phrases(message, reply_to, has_text_mention, is_prefixed, clean_token, phrase_l1, parts, extra_reason):
    """Обрабатывает варнлист и составные фразы снятия/выдачи наказаний."""
    has_target_arg = any(_extract_target_token(a) or a.isdigit() for a in parts[1:])
    if (clean_token == "варнлист" and reply_to is None and not has_text_mention and not has_target_arg and (len(parts) == 1 or is_prefixed)) or (
        phrase_l1 in ("список варнов", "преды список", "кто с варнами")
    ):
        handle_warnlist_command(message)
        return True

    if clean_token in ("снять", "разжаловать", "сбросить", "очистить") and len(parts) > 1:
        second_w = parts[1].lower().rstrip("!/")
        if second_w.isdigit() and len(parts) > 2 and parts[2].lower().rstrip("!/") in ("варн", "варна", "варнов", "пред", "преда", "предов"):
            cnt = max(1, min(10, int(second_w)))
            handle_moderation_command(message, "unwarn_one", parts[3:], max(0, len(parts) - 3), extra_reason, unwarn_count=cnt)
            return True
        two_word_map = {
            "мут": "unmute", "мьют": "unmute", "mute": "unmute", "ограничения": "unmute",
            "бан": "unban", "чс": "unban", "ban": "unban", "блокировку": "unban",
            "варн": "unwarn_one", "пред": "unwarn_one", "предупреждение": "unwarn_one",
        }
        if second_w in two_word_map and clean_token in ("снять", "разжаловать", "сбросить"):
            handle_moderation_command(message, two_word_map[second_w], parts[2:], max(0, len(parts) - 2), extra_reason)
            return True
        if second_w in ("варны", "преды", "предупреждения") or (second_w == "все" and len(parts) > 2 and parts[2].lower() in ("варны", "преды", "предупреждения")):
            offset_idx = 3 if second_w == "все" else 2
            handle_moderation_command(message, "unwarn", parts[offset_idx:], max(0, len(parts) - offset_idx), extra_reason)
            return True

    if phrase_l1 in ("мои варны", "мои преды", "мои предупреждения"):
        handle_moderation_command(message, "warns", [])
        return True

    if clean_token in ("дать", "выдать") and len(parts) > 1:
        sub_mod = MOD_MAP.get(parts[1].lower().rstrip("!/"))
        if sub_mod in ("mute", "ban", "kick", "warn"):
            handle_moderation_command(message, sub_mod, parts[2:], max(0, len(parts) - 2), extra_reason)
            return True
    return False


def _dispatch_group_chat_tools(message, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason):
    """Обрабатывает чистку, закреп, блокировку чата/темы, листы и многословные команды. Возвращает True если обработано."""
    is_prefixed = first_token.startswith(("/", "!"))
    if clean_token in ("-смс", "-sms", "чистка", "очистить", "clean", "clear", "purge") or (
        clean_token in ("дел", "удалить", "del") and len(parts) > 1 and parts[1].isdigit()
    ):
        handle_clean_messages(message, parts[1:])
        return True

    if clean_token in ("пин", "закрепить", "закреп", "pin") and (
        reply_to is not None or is_prefixed or len(parts) == 1 or parts[1].lower() in ("тихо", "без", "беззвучно", "silent")
    ):
        handle_pin_command(message, "pin", parts[1:])
        return True

    if clean_token in ("открепитьвсе", "анпинвсе", "unpinall") and (len(parts) == 1 or is_prefixed):
        handle_pin_command(message, "unpin_all", [])
        return True

    if clean_token in ("открепить", "анпин", "unpin") and (
        len(parts) == 1 or is_prefixed or parts[1].lower() in ("все", "всё", "all")
    ):
        handle_pin_command(message, "unpin", parts[1:])
        return True

    if phrase_l1 in ("закрыть чат", "чат стоп", "стоп чат", "мут чат", "мут чата", "замутить чат") or (
        clean_token in ("тишина", "молчать", "lock", "закрытьчат", "мутчат") and (len(parts) == 1 or is_prefixed)
    ):
        handle_chat_lock_command(message, True)
        return True

    if phrase_l1 in ("открыть чат", "чат старт", "размут чат", "размут чата", "размутить чат") or (
        clean_token in ("размолчать", "unlock", "открытьчат", "размутчат") and (len(parts) == 1 or is_prefixed)
    ):
        handle_chat_lock_command(message, False)
        return True

    if phrase_l1 in ("закрыть тему", "закрыть топик"):
        handle_topic_lock_command(message, True)
        return True

    if phrase_l1 in ("открыть тему", "открыть топик"):
        handle_topic_lock_command(message, False)
        return True

    if (clean_token in ("мутлист", "муты", "mutelist") and (len(parts) == 1 or is_prefixed)) or phrase_l1 in ("список мутов", "кто в муте"):
        handle_mutelist_command(message)
        return True

    if (clean_token in ("банлист", "banlist", "забаненные") and (len(parts) == 1 or is_prefixed)) or phrase_l1 in ("чс список", "список банов", "черный список", "чёрный список"):
        handle_banlist_command(message)
        return True

    return _dispatch_warn_or_unpunish_phrases(message, reply_to, has_text_mention, is_prefixed, clean_token, phrase_l1, parts, extra_reason)


def _dispatch_group_roles_and_mod(message, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason):
    """Обрабатывает ранги, состав и базовые команды модерации (MOD_MAP)."""
    is_prefixed = first_token.startswith(("/", "!"))
    has_arg_target = any(_extract_target_token(a) or a.isdigit() for a in parts[1:])
    has_p2_target = reply_to is not None or has_text_mention or any(_extract_target_token(a) or a.isdigit() for a in parts[2:])

    is_rank_query = (
        phrase_l1 in ("мой ранг", "мойранг", "кто я", "ктоя", "кто ты", "whoami", "my rank")
        or (phrase_l1.startswith(("мой ранг ", "кто я ", "кто ты ")) and has_p2_target)
        or (clean_token in ("ранг", "мойранг", "ктоя", "whoami", "rank") and (len(parts) == 1 or is_prefixed or reply_to is not None or has_text_mention or has_arg_target))
    )
    if is_rank_query:
        r_args = parts[2:] if phrase_l1.startswith(("мой ранг", "кто я", "кто ты")) else parts[1:]
        handle_role_command(message, "my_rank", r_args)
        return

    staff_phrases = ("состав", "админы", "модеры", "персонал", "команда", "ранги", "кто админ", "кто модер", "список админов", "список модеров", "список модераторов", "список администрации", "администрация", "staff", "admins", "moders")
    staff_tokens = ("состав", "админы", "модеры", "персонал", "команда", "ранги", "staff", "admins", "moders")
    if phrase_l1 in staff_phrases or (clean_token in staff_tokens and (len(parts) == 1 or is_prefixed)):
        handle_role_command(message, "staff", [])
        return

    second_w = parts[1].lower().rstrip("!/") if len(parts) > 1 else ""
    role_subcmd = _TWO_WORD_ROLE_MAP.get((clean_token, second_w))
    if role_subcmd:
        role_args = parts[2:]
    else:
        role_subcmd = _SINGLE_WORD_ROLE_MAP.get(clean_token)
        role_args = parts[1:]

    if role_subcmd:
        if clean_token in ("снять", "разжаловать") and any(
            p.lower().rstrip("!/") in ("мут", "мьют", "бан", "чс", "варн", "варна", "варнов", "варны", "пред", "преда", "предов", "преды")
            for p in parts[1:3]
        ):
            return
        role_has_target = (
            first_token.startswith(("/", "!", "+", "-"))
            or (reply_to is not None)
            or has_text_mention
            or len(role_args) == 0
            or any(_extract_target_token(a) or a.isdigit() for a in role_args)
        )
        if role_has_target:
            handle_role_command(message, role_subcmd, role_args)
            return

    cmd = MOD_MAP.get(first_token) or MOD_MAP.get(clean_token)
    if cmd:
        has_arg_target_or_time = any(_extract_target_token(a) is not None or a.isdigit() or parse_time_str(a) is not None for a in parts[1:])
        warns_ok = cmd == "warns" and (len(parts) == 1 or is_prefixed or reply_to is not None or has_text_mention or has_arg_target)
        is_explicit_cmd = (
            first_token.startswith(("/", "!", "+", "-"))
            or (reply_to is not None)
            or has_text_mention
            or warns_ok
            or (cmd != "warns" and (len(parts) == 1 or has_arg_target_or_time))
        )
        if is_explicit_cmd:
            handle_moderation_command(message, cmd, parts[1:], len(parts) - 1, extra_reason)


def _check_network_message_enforcement(message, chat_id, thread_id, sender, user_id, username, sender_chat_id):
    """Удаляет сообщение и применяет сетевой бан/мут, если пользователь активен в сетке."""
    if not user_id or sender_chat_id is not None:
        return False
    mod_data = load_mod_data()
    uid_str = str(user_id).strip()
    has_net_ban = uid_str in mod_data.get("network_bans", {})
    has_net_mute = uid_str in mod_data.get("network_mutes", {})
    if not has_net_ban and not has_net_mute:
        return False
    if not has_net_ban and _has_chat_entry(mod_data, "chat_mutes", chat_id, user_id):
        return False
    net_act = enforce_network_punishment_for_user(
        chat_id,
        user_id,
        username,
        sender.get("first_name"),
        thread_id=thread_id,
        mod_data=mod_data,
        announce=True,
    )
    if not net_act:
        return False
    try:
        api("deleteMessage", chat_id=chat_id, message_id=message.get("message_id"))
    except Exception:
        pass
    return True


def _handle_group_message(message, text):
    """Обработчик входящего группового сообщения (вайтлист, сервис, капча, команды)."""
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    user_id = str(sender.get("id", ""))
    username = sender.get("username")
    sender_chat_id = (message.get("sender_chat") or {}).get("id")
    reply_to = message.get("reply_to_message")
    if _is_topic_service_reply(reply_to, thread_id):
        reply_to = None

    bot_info = get_bot_info()
    bot_name = get_bot_username().lower()

    if not is_chat_whitelisted(chat_id):
        if not _handle_group_unwhitelisted(message, chat, chat_id, thread_id, user_id, username, text, bot_name):
            return

    if _handle_group_service_events(message, chat_id, thread_id):
        return

    track_chat_message(chat_id, message.get("message_id"), thread_id, user_id, username, sender_chat_id=sender_chat_id)
    is_anon_admin = sender_chat_id is not None and str(sender_chat_id) == str(chat_id)
    if sender.get("is_bot") and not is_anon_admin:
        return
    if _check_network_message_enforcement(message, chat_id, thread_id, sender, user_id, username, sender_chat_id):
        return
    if _check_pending_captcha_gate(message, chat_id, thread_id, sender, user_id, username, sender_chat_id):
        return

    is_forwarded = bool(message.get("forward_origin") or message.get("forward_from") or message.get("forward_from_chat"))
    if not text or is_forwarded:
        return

    parsed = _parse_group_command(text, bot_name)
    if not parsed:
        return
    first_token, clean_token, phrase_l1, parts, extra_reason = parsed

    user_rank = get_user_chat_rank(chat_id, user_id, username, sender_chat_id=sender_chat_id)
    is_creator = is_creator_user(user_id, username)
    has_text_mention = any(
        ent.get("type") == "text_mention"
        for ent in (list(message.get("entities", [])) + list(message.get("caption_entities", [])))
    )

    if _dispatch_group_admin_settings(message, chat, chat_id, thread_id, user_id, user_rank, is_creator, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason, bot_info):
        return
    if _dispatch_group_chat_tools(message, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason):
        return
    _dispatch_group_roles_and_mod(message, reply_to, has_text_mention, first_token, clean_token, phrase_l1, parts, extra_reason)


def _handle_pm_forwarded(chat_id, message):
    """Обработка пересланных сообщений в ЛС создателя (добавление чата в вайтлист / ID юзера)."""
    origin = message.get("forward_origin") or {}
    fwd_chat = message.get("forward_from_chat") or origin.get("chat") or origin.get("sender_chat")
    if fwd_chat and fwd_chat.get("id"):
        fc_id = fwd_chat["id"]
        fc_title = fwd_chat.get("title") or fwd_chat.get("username") or str(fc_id)
        send_message(
            chat_id,
            f"📍 <b>Обнаружен пересланный чат:</b>\n"
            f"• Название: <b>{html_escape(fc_title)}</b>\n"
            f"• ID: <code>{fc_id}</code>\n\n"
            f"➕ Добавить этот чат в белый список?",
            html=True,
            keyboard={"inline_keyboard": [[{"text": f"➕ Добавить {fc_title[:20]} в вайтлист", "callback_data": f"add_chat:{fc_id}"}]]},
        )
        return
    forwarded = origin.get("sender_user") if origin.get("type") == "user" else message.get("forward_from")
    if forwarded and forwarded.get("id"):
        fwd_id = forwarded["id"]
        fwd_username = forwarded.get("username")
        fwd_name = " ".join(filter(None, [forwarded.get("first_name"), forwarded.get("last_name")])) or "без имени"
        uname_line = f"\n@{fwd_username}" if fwd_username else ""
        send_message(chat_id, f"🆔 ID: {fwd_id}{uname_line}\n{fwd_name}\n\nЗабанить: /ban {fwd_id}\nРазбанить: /unban {fwd_id}", markdown=False)
        return
    if origin.get("type") == "hidden_user" or message.get("forward_sender_name"):
        send_message(chat_id, "Автор пересланного сообщения скрыл аккаунт — ID недоступен.", markdown=False)


def _handle_pm_whitelist(chat_id, user_id, text, parts):
    """Управление белым списком чатов в ЛС создателя. Возвращает True если обработано."""
    norm_text = text.lower().strip()
    clean_pm_cmd = text.split()[0].lower().lstrip("!/")

    if norm_text in ("whitelist", "вайтлист", "белый список", "белыйсписок", "chats", "чаты", "список чатов", "/whitelist", "/chats") or (
        clean_pm_cmd in ("whitelist", "вайтлист", "чаты", "chats") and len(parts) == 1
    ):
        wl = load_mod_data().get("whitelisted_chats", {})
        unique_chats = {
            cid: info for cid, info in wl.items()
            if str(cid).lower() not in ("none", "null") and isinstance(info, dict) and "target_id" not in info
        }
        if not unique_chats:
            send_message(
                chat_id,
                "⚪ <b>Белый список разрешённых чатов пуст.</b>\n\n"
                "Чтобы активировать работу бота в группе, отправьте:\n<code>+чат ID_ЧАТА [Название]</code>\n\n"
                "<i>Или просто перешлите сюда любое сообщение из нужной группы!</i>",
                html=True,
            )
        else:
            lines = ["⚪ <b>Белый список разрешённых чатов:</b>\n"]
            buttons = []
            for cid, info in unique_chats.items():
                title = info.get("title", f"Чат {cid}")
                lines.append(f"• <b>{html_escape(title)}</b> (ID: <code>{cid}</code>)")
                buttons.append([{"text": f"❌ Удалить {title[:20]}", "callback_data": f"del_chat:{cid}"}])
            buttons.append([{"text": "🔄 Обновить", "callback_data": "wl_refresh"}])
            lines.append("\n<i>Управление:</i> <code>+чат ID [название]</code> или <code>-чат ID</code>")
            send_message(chat_id, "\n".join(lines), html=True, keyboard={"inline_keyboard": buttons})
        return True

    add_args = None
    if clean_pm_cmd in ("+чат", "добавитьчат", "addchat"):
        add_args = parts[1:]
    elif len(parts) >= 2 and parts[0] in ("+", "добавить", "разрешить") and parts[1].lower() in ("чат", "группу"):
        add_args = parts[2:]
    elif len(parts) >= 3 and clean_pm_cmd in ("вайтлист", "белыйсписок", "whitelist") and parts[1] == "+":
        add_args = parts[2:]

    if add_args is not None:
        if not add_args:
            send_message(chat_id, "ℹ️ Использование: <code>+чат ID_ЧАТА [Название]</code>\nПример: <code>+чат -1003979980916 Основной чат</code>\n<i>Также можно указать @username публичной группы.</i>", html=True)
            return True
        target_chat_id = add_args[0].strip()
        title = " ".join(add_args[1:]).strip() if len(add_args) > 1 else None
        real_id, real_title = add_whitelisted_chat(target_chat_id, title=title, added_by=user_id)
        if not real_id:
            send_message(chat_id, "⚠️ Не удалось распознать ID или @username чата.", html=True)
        else:
            send_message(chat_id, f"✅ Чат <b>{html_escape(real_title)}</b> (ID: <code>{real_id}</code>) добавлен в белый список!\nБот готов работать в этой группе.", html=True)
        return True

    del_args = None
    if clean_pm_cmd in ("-чат", "удалитьчат", "delchat"):
        del_args = parts[1:]
    elif len(parts) >= 2 and parts[0] in ("-", "удалить", "запретить") and parts[1].lower() in ("чат", "группу"):
        del_args = parts[2:]
    elif len(parts) >= 3 and clean_pm_cmd in ("вайтлист", "белыйсписок", "whitelist") and parts[1] == "-":
        del_args = parts[2:]

    if del_args is not None:
        if not del_args:
            send_message(chat_id, "ℹ️ Использование: <code>-чат ID_ЧАТА</code>", html=True)
            return True
        target_chat_id = del_args[0].strip()
        if remove_whitelisted_chat(target_chat_id):
            send_message(chat_id, f"✅ Чат <code>{html_escape(target_chat_id)}</code> удалён из белого списка.", html=True)
        else:
            send_message(chat_id, f"⚠️ Чат <code>{html_escape(target_chat_id)}</code> не найден в белом списке.", html=True)
        return True
    return False


def _handle_pm_network(chat_id, user_id, text, parts):
    """Управление сеткой чатов в ЛС создателя. Возвращает True если обработано."""
    p_norm = list(parts)
    if len(p_norm) >= 2 and p_norm[0] in ("+", "-"):
        p_norm = [p_norm[0] + p_norm[1]] + p_norm[2:]
    if not p_norm:
        return False

    first_clean = p_norm[0].lower().lstrip("!/").split("@")[0]
    phrase = " ".join(p_norm).lower().lstrip("!/").rstrip("?!.,:")
    mod_data = load_mod_data()
    actor_disp = f"@{CREATOR_USERNAME}"

    def reply_pm(txt, kb=None):
        send_message(chat_id, txt, html=True, keyboard=kb)

    if first_clean in ("+сетка", "+net", "-сетка", "-net"):
        if len(p_norm) < 2:
            reply_pm("ℹ️ Укажите ID чата в ЛС: <code>+сетка ID</code> или <code>-сетка ID</code>.")
            return True
        act = "chat_on" if first_clean.startswith("+") else "chat_off"
        _execute_network_creator_action(act, chat_id, p_norm[1], user_id, actor_disp, mod_data, reply_pm)
        return True

    if phrase in ("включить сетку", "вкл сетку"):
        _execute_network_creator_action("global_on", chat_id, None, user_id, actor_disp, mod_data, reply_pm)
        return True
    if phrase in ("выключить сетку", "отключить сетку", "выкл сетку"):
        _execute_network_creator_action("global_off", chat_id, None, user_id, actor_disp, mod_data, reply_pm)
        return True

    if first_clean not in ("сетка", "net", "сеть"):
        return False

    if len(p_norm) == 1 or p_norm[1].lower() in ("статус", "чаты", "инфо", "status"):
        txt, kb = _render_network_status_payload(chat_id, mod_data, show_chat_list=True, with_pm_kb=True)
        reply_pm(txt, kb=kb)
        return True

    sub = p_norm[1].lower().rstrip("?!.,:")
    arg = p_norm[2] if len(p_norm) > 2 else None
    if sub in ("вкл", "включить", "on"):
        _execute_network_creator_action("global_on", chat_id, None, user_id, actor_disp, mod_data, reply_pm)
    elif sub in ("выкл", "выключить", "отключить", "off"):
        _execute_network_creator_action("global_off", chat_id, None, user_id, actor_disp, mod_data, reply_pm)
    elif sub in ("баны", "банлист", "чс", "bans"):
        reply_pm(_format_network_list_html("network_bans", mod_data), kb={"inline_keyboard": [[{"text": "◀ Назад к сетке", "callback_data": "net_refresh"}]]})
    elif sub in ("муты", "мутлист", "mutes"):
        reply_pm(_format_network_list_html("network_mutes", mod_data), kb={"inline_keyboard": [[{"text": "◀ Назад к сетке", "callback_data": "net_refresh"}]]})
    elif sub in ("+", "добавить") and arg:
        _execute_network_creator_action("chat_on", chat_id, arg, user_id, actor_disp, mod_data, reply_pm)
    elif sub in ("-", "удалить", "убрать", "исключить") and arg:
        _execute_network_creator_action("chat_off", chat_id, arg, user_id, actor_disp, mod_data, reply_pm)
    elif sub in ("разбан", "анбан", "unban"):
        _execute_network_creator_action("unban_net", chat_id, arg, user_id, actor_disp, mod_data, reply_pm)
    elif sub in ("размут", "анмут", "unmute"):
        _execute_network_creator_action("unmute_net", chat_id, arg, user_id, actor_disp, mod_data, reply_pm)
    else:
        txt, kb = _render_network_status_payload(chat_id, mod_data, show_chat_list=True, with_pm_kb=True)
        reply_pm(txt, kb=kb)
    return True


def _handle_pm_info_hints(chat_id, user_id, role, is_staff_fn, text):
    """Информационные подсказки в ЛС (помощь без /, правила, модерация). Возвращает True если обработано."""
    clean_pm_cmd = text.split()[0].lower().lstrip("!/").split("@")[0] if text else ""
    pm_phrase = text.lower().strip().lstrip("!/")
    pm_parts = text.split() if text else []

    if clean_pm_cmd in ("помощь", "хелп", "help", "команды", "инфо", "справка") and not text.startswith("/"):
        if is_staff_fn():
            render_help_message(chat_id)
        else:
            send_message(chat_id, commands_text(role, is_staff=False))
        return True

    if clean_pm_cmd in ("правила", "rules", "правило") and not text.startswith("/"):
        send_message(chat_id, "📜 Правила устанавливаются отдельно для каждой группы. Напишите `правила` в нужном чате.")
        return True

    if clean_pm_cmd in ("ранг", "мойранг", "rank") or (len(pm_parts) > 1 and pm_parts[0].lower().lstrip("!/") in ("мой", "my") and pm_parts[1].lower().startswith("ранг")):
        user_role_label = ROLE_LABELS.get(role, role) or "игрок"
        send_message(
            chat_id,
            f"👤 *Ваш профиль в боте:*\n• ID: `{user_id}`\n• Глобальная роль: *{user_role_label}*\n\n"
            f"💡 _Ранги модерации (`создатель`, `админ`, `модер`) действуют внутри групп Telegram из белого списка._",
        )
        return True

    if clean_pm_cmd in ("состав", "админы", "модеры", "staff", "admins", "moders"):
        send_message(chat_id, "👥 *Состав администрации:*\nФормируется отдельно для каждой группы Telegram. Используйте `состав` внутри нужной группы!")
        return True

    if clean_pm_cmd in ("админ", "модер", "admin", "moder", "снять", "разжаловать", "повысить", "понизить"):
        msg = (
            "👑 *Управление администрацией:*\nНазначение и разжалование участников (`админ @user`, `модер @user`, `повысить`, `понизить`, `снять @user`) выполняется внутри групп Telegram."
            if is_staff_fn() else "⛔ Команды управления администрацией доступны только внутри групп для ⭐️ Админов и 👑 Создателя."
        )
        send_message(chat_id, msg)
        return True

    if clean_pm_cmd in (
        "мут", "бан", "кик", "варн", "анварн", "-варн", "варны", "варнлист",
        "дел", "размут", "анмут", "разбан", "анбан", "-смс", "чистка",
        "пин", "открепить", "банлист", "мутлист", "муты", "id", "ид",
        "сетка", "+сетка", "-сетка", "net", "сеть",
    ):
        msg = (
            "🛡 *Модерация:*\nКоманды управления участниками и чатом (`мут`, `кик`, `бан`, `варн`, `дел`, `-смс`, `пин`, `закрыть чат`) применяются внутри групп Telegram."
            if is_staff_fn() else "⛔ Команды модерации доступны только модераторам и администраторам внутри групп."
        )
        send_message(chat_id, msg)
        return True

    if clean_pm_cmd in ("testcaptcha", "captcha", "капча", "тесткапча") or pm_phrase in ("тест капча", "test captcha"):
        if is_staff_fn():
            captcha_text, captcha_kb, _ = generate_symbol_captcha("test", user_id)
            send_message(chat_id, captcha_text, keyboard=captcha_kb)
        else:
            send_message(chat_id, "🛡 Входная проверка запускается по кнопке в приветственном сообщении группы.")
        return True
    return False


def _handle_pm_creator_admin_cmd(chat_id, cmd_word, text):
    """Глобальные команды создателя в ЛС (/vip, /tester, /players, /banlist, /ban)."""
    if cmd_word in ("/vip", "/unvip", "/tester", "/untester"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            send_message(chat_id, f"Укажи пользователя: `{cmd_word} @username` или `{cmd_word} 123456789`")
            return
        target = parts[1].strip()
        if cmd_word == "/vip":
            new_role = "vip"
        elif cmd_word == "/tester":
            new_role = "tester"
        else:
            new_role = "player"
        doc_id, error = resolve_target(target)
        if error:
            send_message(chat_id, f"⚠️ {error}")
            return
        if set_role(doc_id, new_role):
            send_message(chat_id, f"✅ `{target}` — роль: *{ROLE_LABELS.get(new_role) or 'player'}*")
        else:
            send_message(chat_id, "⚠️ Не удалось сохранить роль.")
        return

    if cmd_word == "/players":
        if db is None:
            send_message(chat_id, "⚠️ Роли недоступны.")
            return
        result_text, keyboard = render_users(0, "a")
        send_message(chat_id, result_text, markdown=False, keyboard=keyboard)
        return

    if cmd_word == "/banlist":
        send_message(chat_id, render_banlist(), markdown=False)
        return

    if cmd_word in ("/ban", "/unban"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            send_message(chat_id, "Укажи: `/ban @username` или `/ban 123456789`")
            return
        target = parts[1].strip()
        want_ban = cmd_word == "/ban"
        verb = "🚫 Забанен" if want_ban else "✅ Разбанен"
        if target.isdigit():
            send_message(chat_id, f"{verb}: `{target}`" if set_ban(target, want_ban) else "⚠️ Не удалось сохранить.")
            return
        set_username_ban(target, want_ban)
        doc_id, error = resolve_target(target)
        if not error:
            set_ban(doc_id, want_ban)
        send_message(chat_id, f"{verb}: `@{target.lstrip('@')}` — сработает и до первого входа.")


def _handle_pm_game_cmd(chat_id, user_id, role, is_staff_fn, text, cmd_word):
    """Игровые команды и меню в ЛС бота."""
    if cmd_word in ("/start", "/menu"):
        send_message(
            chat_id,
            "🏰 *Spore Tower Defense (Alpha)*\n\n"
            "Строй башни и не пусти врагов до конца дороги.\n\n"
            "Личный рекорд и место в топе автоматически сохраняются.\n\n"
            "🎮 Нажми «Играть» слева, чтобы начать.",
        )
    elif text in ("/help", "/commands", HELP_BUTTON) or cmd_word in ("/help", "/commands"):
        send_message(chat_id, commands_text(role, is_staff=is_staff_fn()))
    elif cmd_word == "/settings" or text == SETTINGS_BUTTON:
        send_message(chat_id, settings_text(user_id), markdown=False, keyboard=settings_keyboard(user_id))
    elif text == TOP_BUTTON:
        try:
            send_message(chat_id, format_top(load_leaderboard()), markdown=False)
        except Exception as error:
            print("Ошибка чтения Firebase:", error)
            send_message(chat_id, "⚠️ Не удалось загрузить рекорды. Попробуй позже.")
    elif cmd_word in ("/me", "/stats") or text == ME_BUTTON:
        try:
            if user_id in load_hidden_ids():
                send_message(chat_id, "🙈 Ты скрыт из списка. Вернуть можно кнопкой ⚙ Настройки.", markdown=False)
            else:
                send_message(chat_id, format_player(user_id, load_leaderboard()))
        except Exception as error:
            print("Ошибка чтения Firebase:", error)
            send_message(chat_id, "⚠️ Не удалось загрузить рекорд. Попробуй позже.")
    elif cmd_word in ("/unity", "/unitytest"):
        if role not in ("creator", "tester"):
            send_message(chat_id, "⛔ Версия Unity сейчас доступна только создателю и тестерам.")
            return
        send_message(
            chat_id,
            "🎮 *Spore TD (Unity WebGL)*\n\nНажми кнопку ниже для запуска тестовой Unity-версии:",
            keyboard={"inline_keyboard": [[{"text": "🚀 Запустить Unity WebGL", "web_app": {"url": UNITY_URL}}]]},
        )
    elif cmd_word == "/whoami":
        send_message(chat_id, f"Твой ID: `{user_id}`\nРоль: *{role}*")


def _handle_pm_message(message, text, parts):
    """Обработчик входящего личного сообщения."""
    global CURRENT_KEYBOARD
    chat_id = message["chat"]["id"]
    sender = message.get("from", {})
    user_id = str(sender.get("id", ""))
    username = sender.get("username")
    is_creator = is_creator_user(user_id, username)

    ensure_user(user_id, user_nick(message), username)
    role = "creator" if is_creator else (get_user_data(user_id).get("role") or "player")
    CURRENT_KEYBOARD = menu_keyboard(role)

    if not is_creator:
        banned = bool(get_user_data(user_id).get("banned")) or is_username_banned(username) or (str(user_id) in load_banned_ids())
        if banned:
            if username:
                set_ban(user_id, True)
            send_message(chat_id, "🚫 Доступ к боту закрыт.", markdown=False)
            return

    start_verify_match = re.match(r"^/start\s+verify_([-\w]+)", text)
    if start_verify_match:
        target_chat = start_verify_match.group(1).strip()
        if target_chat != "test" and not is_creator and not is_user_pending_captcha(target_chat, user_id):
            send_message(chat_id, "ℹ️ У вас нет активной входной проверки для этого чата.", markdown=False)
            return
        captcha_text, captcha_kb, _ = generate_symbol_captcha(target_chat, user_id)
        send_message(chat_id, captcha_text, keyboard=captcha_kb)
        return

    if is_creator and (message.get("forward_origin") or message.get("forward_from_chat") or message.get("forward_from") or message.get("forward_sender_name")):
        _handle_pm_forwarded(chat_id, message)
        return

    if is_creator and text and _handle_pm_whitelist(chat_id, user_id, text, parts):
        return
    if is_creator and text and _handle_pm_network(chat_id, user_id, text, parts):
        return

    _staff_cache = [None]
    def is_staff_fn():
        if _staff_cache[0] is None:
            _staff_cache[0] = is_creator or is_any_chat_staff(user_id, username)
        return _staff_cache[0]

    if _handle_pm_info_hints(chat_id, user_id, role, is_staff_fn, text):
        return

    if is_creator and search_pending.get(chat_id) and text:
        search_pending[chat_id] = False
        search_query[chat_id] = text
        result_text, keyboard = render_users(0, "s", text)
        send_message(chat_id, result_text, markdown=False, keyboard=keyboard)
        return

    cmd_word = text.split()[0].lower().split("@")[0] if text else ""
    if cmd_word in ("/vip", "/unvip", "/tester", "/untester", "/players", "/banlist", "/ban", "/unban"):
        if not is_creator:
            send_message(chat_id, "⛔ Команда только для создателя.")
            return
        _handle_pm_creator_admin_cmd(chat_id, cmd_word, text)
        return

    _handle_pm_game_cmd(chat_id, user_id, role, is_staff_fn, text, cmd_word)


def handle_update(update):
    """Единая точка маршрутизации всех обновлений Telegram Bot API."""
    if update.get("my_chat_member"):
        handle_my_chat_member_update(update["my_chat_member"])
        return
    if update.get("chat_member"):
        handle_chat_member_update(update["chat_member"])
        return
    join_req = update.get("chat_join_request")
    if join_req:
        jr_u = join_req.get("from", {})
        jr_chat = join_req.get("chat", {})
        jr_cid = jr_chat.get("id")
        if jr_u and not jr_u.get("is_bot") and jr_u.get("id"):
            register_known_user(jr_u.get("id"), jr_u.get("username"), format_user_display(jr_u))
            if jr_cid and is_chat_in_network(jr_cid):
                net_ban = get_active_network_record("network_bans", jr_u["id"])
                if net_ban and _can_punish_in_peer_chat(jr_cid, jr_u["id"], jr_u.get("username"), net_ban.get("actor_rank", RANK_ADMIN)):
                    res_decl = api("declineChatJoinRequest", chat_id=jr_cid, user_id=jr_u["id"])
                    if res_decl.get("ok"):
                        u_link = format_user_link(jr_u["id"], format_user_display(jr_u))
                        send_mod_log(
                            jr_cid,
                            f"🕸 <b>Сетка → Отклонена заявка на вступление:</b> {u_link} (<code>{jr_u['id']}</code>)\n"
                            f"Источник: {html_escape(net_ban.get('source_title') or 'сетка')}\n"
                            f"Причина: {html_escape(net_ban.get('reason') or 'ЧС сетки')}",
                        )
        return
    if update.get("callback_query"):
        handle_callback(update["callback_query"])
        return
    if update.get("edited_message"):
        _handle_edited_message(update["edited_message"])
        return

    message = update.get("message")
    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")
    thread_id = message.get("message_thread_id")
    sender = message.get("from", {})
    user_id = str(sender.get("id", ""))
    text = (message.get("text") or message.get("caption") or "").strip()
    parts = text.split() if text else []
    if text:
        print(f"[MSG] chat={chat_id} ({chat_type}) from={user_id}: {text}")

    _collect_known_users_from_message(message, thread_id)

    if chat_type in ("group", "supergroup"):
        _handle_group_message(message, text)
    else:
        _handle_pm_message(message, text, parts)


def main():
    print("Бот запущен. Нажми Ctrl+C, чтобы остановить.")

    init_firebase()

    me = api("getMe")
    if not me.get("ok"):
        print("Ошибка авторизации бота:", me)
        return
    print("Бот:", me["result"]["username"])

    api("deleteWebhook", drop_pending_updates=False)

    try:
        api("setChatMenuButton", menu_button={"type": "web_app", "text": "Играть", "web_app": {"url": GAME_URL}})
        api(
            "setMyCommands",
            commands=[
                {"command": "start", "description": "Запуск и меню игры"},
                {"command": "me", "description": "Мой рекорд в топе"},
                {"command": "settings", "description": "Настройки профиля"},
                {"command": "help", "description": "Справка и команды модерации"},
            ],
            scope={"type": "all_private_chats"},
        )
    except Exception as e:
        print("Ошибка настройки меню бота:", e)

    offset = 0
    last_captcha_cleanup = 0.0
    while True:
        try:
            now = time.time()
            if now - last_captcha_cleanup >= 60:
                last_captcha_cleanup = now
                try:
                    cleanup_expired_captchas(1800)
                except Exception as clean_err:
                    print("[WARN] cleanup_expired_captchas:", clean_err)

            res = api(
                "getUpdates",
                offset=offset,
                timeout=15,
                allowed_updates=["message", "edited_message", "callback_query", "chat_member", "my_chat_member", "chat_join_request"],
            )
            if not res.get("ok"):
                time.sleep(2)
                continue
            updates = res.get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception as err:
                    import traceback
                    print(f"[ERROR] handle_update exception for update_id={update.get('update_id')}: {err}")
                    traceback.print_exc()
        except KeyboardInterrupt:
            print("Остановлено.")
            break
        except Exception as error:
            print("Ошибка в основном цикле, повтор через 3 сек:", error)
            time.sleep(3)


if __name__ == "__main__":
    main()

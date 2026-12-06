# -*- coding: utf-8 -*-
"""Изолированный комплексный набор тестов для Telegram-бота SporeTD (Iris-style admin & captcha).

Гарантированно НЕ обращается к реальному Telegram API, реальному Firestore или боевому moderation_data.json.
"""
import copy
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot

# Глобальная изоляция на время тестов
_TEMP_DIR = tempfile.TemporaryDirectory()
bot.MODERATION_FILE = os.path.join(_TEMP_DIR.name, "test_moderation_data.json")
bot.db = None


class MockApiRecorder:
    def __init__(self, chat_member_status="restricted", chat_member_is_member=True):
        self.calls = []
        self.chat_member_status = chat_member_status
        self.chat_member_is_member = chat_member_is_member
        self.chat_perms = {"can_send_messages": True, "can_send_photos": True}
        self.get_chat_users = {}

    def __call__(self, method, **kwargs):
        self.calls.append((method, copy.deepcopy(kwargs)))
        if method == "getMe":
            return {"ok": True, "result": {"id": 8919848238, "username": "SporeTDBot"}}
        if method == "getChatAdministrators":
            return {"ok": True, "result": []}
        if method == "getChatMember":
            uid = str(kwargs.get("user_id"))
            if uid == str(bot.CREATOR_ID):
                return {"ok": True, "result": {"status": "creator", "can_delete_messages": True, "can_restrict_members": True, "can_pin_messages": True, "can_manage_topics": True}}
            return {
                "ok": True,
                "result": {
                    "status": self.chat_member_status,
                    "is_member": self.chat_member_is_member,
                    "can_delete_messages": True,
                    "can_restrict_members": True,
                    "can_pin_messages": True,
                    "can_manage_topics": True,
                },
            }
        if method == "getChat":
            cid = str(kwargs.get("chat_id", ""))
            if cid.startswith("@") and cid.lstrip("@").lower() in self.get_chat_users:
                return {"ok": True, "result": self.get_chat_users[cid.lstrip("@").lower()]}
            if cid.lstrip("-").isdigit():
                return {"ok": True, "result": {"id": int(cid), "title": "Mock Group", "permissions": dict(self.chat_perms)}}
            return {"ok": False, "description": "Bad Request: chat not found"}
        if method in ("sendMessage", "editMessageText"):
            return {"ok": True, "result": {"message_id": 5000 + len(self.calls)}}
        return {"ok": True, "result": True}


def reset_state(recorder=None):
    if os.path.exists(bot.MODERATION_FILE):
        os.remove(bot.MODERATION_FILE)
    bot._MOD_DATA_CACHE = None
    bot._MOD_DATA_CACHE_TIME = 0
    bot._MOD_DATA_FROM_DB = False
    bot._BOT_INFO = None
    bot.BOT_USERNAME = "SporeTDBot"
    bot._KNOWN_USERS.clear()
    bot._CHAT_ADMINS_CACHE.clear()
    bot._CHAT_PERMS_CACHE.clear()
    bot._ADMIN_CACHE.clear()
    bot._RECENT_CHAT_MSGS.clear()
    bot.db = None
    rec = recorder or MockApiRecorder()
    bot.api = rec
    return rec


def test_whitelist_and_sanitization():
    print("[TEST] 1. Whitelist, 'None' guard, PM listing & creator command-only activation...")
    reset_state()

    # Отклоняем None / пустое
    rid, rtitle = bot.add_whitelisted_chat(None, "Bad")
    assert rid is None and rtitle is None
    rid2, _ = bot.add_whitelisted_chat("None", "Bad")
    assert rid2 is None

    # Добавляем реальный чат, t.me/c и @username
    cid = "-1003979980916"
    bot.add_whitelisted_chat(cid, "Spore TD Chat", "1802519292")
    assert bot.is_chat_whitelisted(cid)

    # Проверяем в ЛС вайтлист — без дублей alias и без 'None'
    pm_msgs = []
    orig_sm = bot.send_message
    bot.send_message = lambda c, t, **kw: (pm_msgs.append((t, kw)), {"ok": True, "result": {"message_id": 1}})[1]
    try:
        bot.handle_update({
            "message": {
                "message_id": 10,
                "chat": {"id": 1802519292, "type": "private"},
                "from": {"id": 1802519292, "username": "gyviii"},
                "text": "вайтлист",
            }
        })
        last_txt, last_kw = pm_msgs[-1]
        assert last_txt.count(cid) == 1, f"Duplicate chat entries in PM whitelist: {last_txt}"
        assert "None" not in last_txt
        assert len(last_kw["keyboard"]["inline_keyboard"]) == 2  # delete + refresh
    finally:
        bot.send_message = orig_sm

    # Обычный разговор создателя в НЕвайтлищенном чате не должен активировать чат
    rand_cid = -100777666555
    bot.handle_update({
        "message": {
            "message_id": 11,
            "chat": {"id": rand_cid, "type": "supergroup", "title": "Random Chat"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "text": "привет всем",
        }
    })
    assert not bot.is_chat_whitelisted(rand_cid), "Casual chat by creator must NOT auto-whitelist!"

    # Команда создателя в невайтлищенном чате ДОЛЖНА активировать чат
    bot.handle_update({
        "message": {
            "message_id": 12,
            "chat": {"id": rand_cid, "type": "supergroup", "title": "Official Chat"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "text": "+чат",
        }
    })
    assert bot.is_chat_whitelisted(rand_cid)
    print(" -> Whitelist & sanitization OK")


def test_firestore_full_overwrite_persistence():
    print("[TEST] 2. Firestore full-overwrite persistence (no merge=True zombie keys)...")
    reset_state()

    class MockDoc:
        def __init__(self, store):
            self.store = store
            self.set_calls = []

        def get(self, timeout=5):
            class Snap:
                def __init__(self, d):
                    self._d = d
                    self.exists = d is not None
                def to_dict(self):
                    return copy.deepcopy(self._d)
            return Snap(self.store.get("doc"))

        def set(self, data, **kwargs):
            # Проверяем, что merge=True НЕ используется!
            assert "merge" not in kwargs or not kwargs["merge"], "save_mod_data MUST NOT use merge=True!"
            self.set_calls.append((copy.deepcopy(data), kwargs))
            self.store["doc"] = copy.deepcopy(data)

    store = {"doc": {"pending_captcha": {"-1001_999": {"user_id": 999, "time": time.time()}}, "warns": {"-1001_999": 2}}}
    mock_doc = MockDoc(store)

    class MockDB:
        def collection(self, name):
            class Col:
                def document(self, dname):
                    return mock_doc
            return Col()

    bot.db = MockDB()
    try:
        data = bot.load_mod_data(force=True)
        assert "-1001_999" in data["pending_captcha"]
        data["pending_captcha"].pop("-1001_999")
        data["warns"].pop("-1001_999")
        bot.save_mod_data(data)

        # Сбрасываем кэш памяти и загружаем заново из mock Firestore
        reloaded = bot.load_mod_data(force=True)
        assert "-1001_999" not in reloaded["pending_captcha"], "Deleted pending_captcha resurrected!"
        assert "-1001_999" not in reloaded["warns"], "Deleted warns resurrected!"
    finally:
        bot.db = None
    print(" -> Firestore full-overwrite persistence OK")


def test_captcha_and_chat_member_fixes():
    print("[TEST] 3. Captcha fixes: mute does NOT trigger captcha, dedup, rejoin, 30m expiry & test captcha...")
    rec = reset_state()
    cid = -1003979980916
    uid = 555111222
    bot.add_whitelisted_chat(cid, "Spore Chat", 1802519292)

    # 3.1 КРИТИЧЕСКИЙ БАГ: обычный мут (member -> restricted) НЕ должен запускать капчу!
    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "old_chat_member": {"status": "member", "user": {"id": uid, "first_name": "Alex"}},
            "new_chat_member": {"status": "restricted", "is_member": True, "user": {"id": uid, "first_name": "Alex"}},
        }
    })
    assert f"{cid}_{uid}" not in bot.load_mod_data()["pending_captcha"], "Muting an existing member MUST NOT trigger captcha!"
    assert not any(c[0] == "sendMessage" for c in rec.calls)

    # 3.2 Дедупликация: new_chat_members + chat_member подряд -> ровно ОДНО приветствие
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 20,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": uid, "first_name": "Alex"},
            "new_chat_members": [{"id": uid, "first_name": "Alex"}],
        }
    })
    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": uid, "first_name": "Alex"},
            "old_chat_member": {"status": "left", "user": {"id": uid, "first_name": "Alex"}},
            "new_chat_member": {"status": "member", "user": {"id": uid, "first_name": "Alex"}},
        }
    })
    welcomes = [c for c in rec.calls if c[0] == "sendMessage" and "Добро пожаловать" in c[1].get("text", "")]
    assert len(welcomes) == 1, f"Expected 1 welcome message, got {len(welcomes)}"
    assert f"{cid}_{uid}" in bot.load_mod_data()["pending_captcha"]

    # 3.3 Проверка удаления edited_message у непрошедшего капчу
    rec.calls.clear()
    bot.handle_update({
        "edited_message": {
            "message_id": 25,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": uid, "first_name": "Alex"},
            "text": "скрытый спам",
        }
    })
    assert any(c[0] == "deleteMessage" and c[1]["message_id"] == 25 for c in rec.calls)

    # 3.4 Выход и повторный вход (даже если был restricted(is_member=False) -> restricted(is_member=True))
    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": uid, "first_name": "Alex"},
            "old_chat_member": {"status": "restricted", "is_member": True, "user": {"id": uid, "first_name": "Alex"}},
            "new_chat_member": {"status": "left", "user": {"id": uid, "first_name": "Alex"}},
        }
    })
    assert f"{cid}_{uid}" not in bot.load_mod_data()["pending_captcha"]

    rec.calls.clear()
    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": uid, "first_name": "Alex"},
            "old_chat_member": {"status": "restricted", "is_member": False, "user": {"id": uid, "first_name": "Alex"}},
            "new_chat_member": {"status": "restricted", "is_member": True, "user": {"id": uid, "first_name": "Alex"}},
        }
    })
    assert f"{cid}_{uid}" in bot.load_mod_data()["pending_captcha"]
    assert any(c[0] == "sendMessage" and "Добро пожаловать" in c[1].get("text", "") for c in rec.calls)

    # 3.5 Истечение 30 минут: если пользователь всё ещё restricted — кик и удаление приветствия
    md = bot.load_mod_data()
    md["pending_captcha"][f"{cid}_{uid}"]["time"] = time.time() - 2000
    bot.save_mod_data(md)
    rec.calls.clear()
    rec.chat_member_status = "restricted"
    rec.chat_member_is_member = True
    cleaned = bot.cleanup_expired_captchas(1800)
    assert cleaned == 1
    assert f"{cid}_{uid}" not in bot.load_mod_data()["pending_captcha"]
    assert any(c[0] == "banChatMember" and c[1]["user_id"] == uid for c in rec.calls)
    assert any(c[0] == "unbanChatMember" and c[1]["user_id"] == uid for c in rec.calls)

    # 3.6 Истечение 30 минут, но админ уже размутил вручную (status == member) -> НЕ кикать!
    md = bot.load_mod_data()
    md["pending_captcha"][f"{cid}_{uid}"] = {"chat_id": cid, "user_id": uid, "first_name": "Alex", "greet_msg_id": 999, "time": time.time() - 2000}
    bot.save_mod_data(md)
    rec.calls.clear()
    rec.chat_member_status = "member"
    bot.cleanup_expired_captchas(1800)
    assert not any(c[0] == "banChatMember" for c in rec.calls), "Manually unmuted member must NOT be kicked!"

    # 3.7 Команда 'тест капча' не должна перехватываться командой 'тест'!
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 30,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "text": "тест капча",
        }
    })
    pm_cap = [c for c in rec.calls if c[0] == "sendMessage" and c[1]["chat_id"] == "1802519292"]
    assert len(pm_cap) == 1 and "Тестовая проверка" in pm_cap[0][1]["text"]
    assert any(c[0] == "deleteMessage" and c[1]["message_id"] == 30 for c in rec.calls)
    print(" -> Captcha & chat_member OK")


def test_target_resolution_and_formatting():
    print("[TEST] 4. Target resolution (UTF-16 emoji, links, topic anchors, multiline reason, HTML escape)...")
    rec = reset_state()
    cid = -1003979980916
    bot.add_whitelisted_chat(cid, "Spore Chat", 1802519292)

    # 4.1 Игнорируем якорь топика (thread_id == reply_to.message_id) и forum_topic_closed
    msg_topic = {
        "message_id": 50,
        "message_thread_id": 7,
        "chat": {"id": cid, "type": "supergroup"},
        "from": {"id": 1802519292, "username": "gyviii"},
        "text": "мут",
        "reply_to_message": {"message_id": 7, "from": {"id": 1802519292, "username": "gyviii"}},
    }
    tid, _, _, err = bot.resolve_command_target(msg_topic, [], cid)
    assert tid is None and err is not None, "Topic anchor reply must be ignored!"

    # 4.2 text_mention с эмодзи перед именем (UTF-16!) и двойным именем "Иван Петров"
    txt_em = "⚠️ мут Иван Петров 15м флуд"
    # "⚠️ " = 2 + 1 = 3 UTF-16 units, "мут " = 4 -> offset = 7, "Иван Петров" length = 11
    off = len("⚠️ мут ".encode("utf-16-le")) // 2
    lng = len("Иван Петров".encode("utf-16-le")) // 2
    bot.handle_update({
        "message": {
            "message_id": 51,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "text": txt_em,
            "entities": [{"type": "text_mention", "offset": off, "length": lng, "user": {"id": 333444555, "first_name": "Иван", "last_name": "Петров"}}],
        }
    })
    # Проверяем, что 'мут' после '⚠️' не сработал бы (у нас первый токен '⚠️', так что проверим прямой вызов и чистый 'мут ⚠️ Иван Петров 15м')
    txt_em2 = "мут ⚠️ Иван Петров 15м спам"
    off2 = len("мут ⚠️ ".encode("utf-16-le")) // 2
    lng2 = len("Иван Петров".encode("utf-16-le")) // 2
    tid2, tname2, rem2, err2 = bot.resolve_command_target({
        "text": txt_em2,
        "entities": [{"type": "text_mention", "offset": off2, "length": lng2, "user": {"id": 333444555, "first_name": "Иван", "last_name": "Петров"}}],
    }, ["⚠️", "Иван", "Петров", "15м", "спам"], cid)
    assert tid2 == 333444555
    assert "Иван" not in rem2 and "Петров" not in rem2

    # 4.3 Многострочная причина с цифрами + подчёркивания в @username + t.me ссылка + HTML спецсимволы
    rec.get_chat_users["ivan_123"] = {"id": 777111333, "type": "private", "username": "ivan_123"}
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 52,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": 1802519292, "username": "gyviii"},
            "text": "мут https://t.me/ivan_123 1ч 30м\nспам 10 раз <script>",
        }
    })
    mute_calls = [c for c in rec.calls if c[0] == "restrictChatMember"]
    assert len(mute_calls) == 1 and mute_calls[0][1]["user_id"] == 777111333
    sent = [c for c in rec.calls if c[0] == "sendMessage"][-1][1]
    assert sent["parse_mode"] == "HTML"
    assert "1 ч. 30 мин." in sent["text"]
    assert "@ivan_123" in sent["text"]
    assert "спам 10 раз &lt;script&gt;" in sent["text"]
    assert "10 мин" not in sent["text"], "Number on line 2 MUST NOT be parsed as mute duration!"

    # 4.4 Голый ID (10 цифр) не должен парситься как минуты
    assert bot.parse_time_str("1802519292") is None
    assert bot.parse_time_str("60") == 3600
    assert bot.parse_time_str("1н") == 604800
    assert bot.parse_time_str("2 дня") == 172800
    print(" -> Target resolution & HTML formatting OK")


def test_iris_admin_commands_and_subordination():
    print("[TEST] 5. Iris Admin commands: roles, mute/ban/warn/-смс/pin/lock/rules/modlog & inline buttons...")
    rec = reset_state()
    cid = -1003979980916
    creator_id = 1802519292
    admin_id = 111222333
    moder_id = 444555666
    user_id = 777888999

    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["adm_u"] = (str(admin_id), "@adm_u")
    bot._KNOWN_USERS["mod_u"] = (str(moder_id), "@mod_u")
    bot._KNOWN_USERS["usr_u"] = (str(user_id), "@usr_u")

    # Включаем модлог
    bot.handle_update({"message": {"message_id": 100, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "модлог"}})

    # Повышение и понижение: usr_u (0 -> 1 -> 2 -> 1 -> 0)
    bot.handle_update({"message": {"message_id": 101, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "повысить @usr_u"}})
    assert bot.get_user_chat_rank(cid, user_id) == bot.RANK_MODER
    bot.handle_update({"message": {"message_id": 102, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "повысить @usr_u"}})
    assert bot.get_user_chat_rank(cid, user_id) == bot.RANK_ADMIN
    bot.handle_update({"message": {"message_id": 103, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "понизить @usr_u"}})
    assert bot.get_user_chat_rank(cid, user_id) == bot.RANK_MODER
    bot.handle_update({"message": {"message_id": 104, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "понизить @usr_u"}})
    assert bot.get_user_chat_rank(cid, user_id) == bot.RANK_USER

    bot.set_chat_role(cid, admin_id, "admin", creator_id, "@adm_u")
    bot.set_chat_role(cid, moder_id, "moder", creator_id, "@mod_u")

    # Временный бан 'бан @usr_u 1д рейдер' + банлист + снять бан
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 105, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "бан @usr_u 1д рейдер"}})
    ban_calls = [c for c in rec.calls if c[0] == "banChatMember"]
    assert len(ban_calls) == 1 and "until_date" in ban_calls[0][1]
    assert str(user_id) in bot.load_mod_data()["chat_bans"][str(cid)]

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 106, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "банлист"}})
    assert any(c[0] == "sendMessage" and "рейдер" in c[1].get("text", "") for c in rec.calls)

    # 'снять бан @usr_u' НЕ должен перехватываться как 'снять' (demote)!
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 107, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "снять бан @usr_u"}})
    assert any(c[0] == "unbanChatMember" and c[1]["user_id"] == user_id for c in rec.calls)
    assert str(user_id) not in bot.load_mod_data()["chat_bans"][str(cid)]

    # Варны: 2 варна -> -варн (остаётся 1) -> анварн (0) -> 3 варна = автомут 24ч
    bot.handle_update({"message": {"message_id": 108, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "варн @usr_u капс"}})
    bot.handle_update({"message": {"message_id": 109, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "варн @usr_u флуд"}})
    assert bot.load_mod_data()["warns"][f"{cid}_{user_id}"] == 2

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 110, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "-варн @usr_u"}})
    assert bot.load_mod_data()["warns"][f"{cid}_{user_id}"] == 1
    assert any(c[0] == "sendMessage" and "осталось <b>1/3</b>" in c[1].get("text", "") for c in rec.calls)

    # Inline-кнопка m_unwarn от обычного игрока должна отклоняться, от модера — срабатывать
    rec.calls.clear()
    bot.handle_update({
        "callback_query": {
            "id": "cb_bad",
            "from": {"id": user_id, "username": "usr_u"},
            "data": f"m_unwarn:{cid}:{user_id}",
            "message": {"chat": {"id": cid}, "message_id": 110},
        }
    })
    assert any(c[0] == "answerCallbackQuery" and "Недостаточно прав" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({
        "callback_query": {
            "id": "cb_ok",
            "from": {"id": moder_id, "username": "mod_u"},
            "data": f"m_unwarn:{cid}:{user_id}",
            "message": {"chat": {"id": cid}, "message_id": 110},
        }
    })
    assert f"{cid}_{user_id}" not in bot.load_mod_data()["warns"]

    # -смс чистка с субординацией (сообщение создателя не удаляется админом)
    bot.handle_update({"message": {"message_id": 200, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "важный пост"}})
    bot.handle_update({"message": {"message_id": 201, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": user_id, "username": "usr_u"}, "text": "спам 1"}})
    bot.handle_update({"message": {"message_id": 202, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": user_id, "username": "usr_u"}, "text": "спам 2"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 203, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "-смс 5"}})
    del_batch = [c for c in rec.calls if c[0] == "deleteMessages"]
    assert len(del_batch) == 1
    del_ids = del_batch[0][1]["message_ids"]
    assert 201 in del_ids and 202 in del_ids and 200 not in del_ids

    # Пин / Открепить / Закрыть чат / Открыть чат / Правила
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 204,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": moder_id, "username": "mod_u"},
            "text": "пин тихо",
            "reply_to_message": {"message_id": 200, "from": {"id": creator_id, "username": "gyviii"}},
        }
    })
    assert any(c[0] == "pinChatMessage" and c[1]["disable_notification"] is True for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 205, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "закрыть чат"}})
    assert any(c[0] == "setChatPermissions" and c[1]["permissions"]["can_send_messages"] is False for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 206, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "открыть чат"}})
    assert any(c[0] == "setChatPermissions" and c[1]["permissions"]["can_send_messages"] is True for c in rec.calls)

    bot.handle_update({"message": {"message_id": 207, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "+правила 1. Без спама\n2. Уважать игроков"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 208, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": user_id, "username": "usr_u"}, "text": "правила"}})
    assert any(c[0] == "sendMessage" and "Без спама" in c[1].get("text", "") for c in rec.calls)

    # Анонимный админ группы (GroupAnonymousBot, sender_chat.id == chat_id)
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 209,
            "chat": {"id": cid, "type": "supergroup"},
            "sender_chat": {"id": cid, "type": "supergroup"},
            "from": {"id": 1087968824, "is_bot": True, "username": "GroupAnonymousBot"},
            "text": "мут @usr_u 10м тест анонима",
        }
    })
    assert any(c[0] == "restrictChatMember" and c[1]["user_id"] == user_id for c in rec.calls)

    # Проверка отсутствия ложных срабатываний на разговорную речь админа
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 210, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "бан в игре странный"}})
    bot.handle_update({"message": {"message_id": 211, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "админ в сети?"}})
    assert not any(c[0] == "sendMessage" for c in rec.calls), f"Conversational false positive triggered: {rec.calls}"

    # Проверка удаления галлюцинированных /goal, /boost и /ref
    assert "цель" not in bot.commands_text("creator").lower()
    assert "/goal" not in bot.commands_text("creator").lower()
    assert "/boost" not in bot.commands_text("creator").lower()
    assert "/goal" not in bot.HELP_MAIN_TEXT.lower()
    assert "/boost" not in bot.HELP_MAIN_TEXT.lower()

    # 3/3 варна -> автомут 24ч и сброс счётчика
    for i in range(3):
        rec.calls.clear()
        bot.handle_update({"message": {"message_id": 220 + i, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": f"варн @usr_u тест {i+1}"}})
    assert bot.load_mod_data()["warns"].get(f"{cid}_{user_id}", 0) == 0
    assert any(c[0] == "restrictChatMember" and c[1]["user_id"] == user_id for c in rec.calls)

    # Приветствие (General = 0 -> отображается General, а не "не задан") и -приветствие
    bot.handle_update({"message": {"message_id": 230, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "приветствие"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 231, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "тест"}})
    assert any(c[0] == "sendMessage" and "капча: <code>General</code>" in c[1].get("text", "") for c in rec.calls)
    bot.handle_update({"message": {"message_id": 232, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "-приветствие"}})
    assert str(cid) not in bot.load_mod_data()["chat_topics"]

    # Состав и ранг @user
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 233, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": user_id, "username": "usr_u"}, "text": "состав"}})
    staff_txt = [c[1]["text"] for c in rec.calls if c[0] == "sendMessage"][-1]
    assert staff_txt.count("@gyviii") == 1
    assert "@adm_u" in staff_txt and "@mod_u" in staff_txt

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 234, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": user_id, "username": "usr_u"}, "text": "ранг @mod_u"}})
    assert any(c[0] == "sendMessage" and "Модер" in c[1].get("text", "") for c in rec.calls)

    # Дел субординация: модер не может удалить сообщение админа
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 235,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": moder_id, "username": "mod_u"},
            "text": "дел",
            "reply_to_message": {"message_id": 231, "from": {"id": admin_id, "username": "adm_u"}},
        }
    })
    assert not any(c[0] == "deleteMessage" for c in rec.calls)

    # Открепить все и капча @usr_u (а модер не может вызвать капчу админу)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 236, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": admin_id, "username": "adm_u"}, "text": "открепить все"}})
    assert any(c[0] == "unpinAllChatMessages" for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 237, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "капча @adm_u"}})
    assert not any(c[0] == "restrictChatMember" for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 238, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "капча @usr_u"}})
    assert f"{cid}_{user_id}" in bot.load_mod_data()["pending_captcha"]

    # Размут очищает pending_captcha и удаляет приветствие
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 239, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": moder_id, "username": "mod_u"}, "text": "размут @usr_u"}})
    assert f"{cid}_{user_id}" not in bot.load_mod_data()["pending_captcha"]

    # Навигация по справке (h_mod, h_clean, h_rank, h_set, h_main):
    # обычный участник (RANK_USER) блокируется, а Модер+ (mod_u) свободно навигирует
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_h_denied", "from": {"id": user_id, "username": "usr_u"}, "data": "h_mod", "message": {"chat": {"id": cid, "type": "supergroup"}, "message_id": 240}}})
    assert any(c[0] == "answerCallbackQuery" and c[1].get("show_alert") is True for c in rec.calls)
    assert not any(c[0] == "editMessageText" for c in rec.calls)

    for cb_key in ("h_mod", "h_clean", "h_rank", "h_set", "h_main"):
        rec.calls.clear()
        bot.handle_update({"callback_query": {"id": f"cb_{cb_key}", "from": {"id": moder_id, "username": "mod_u"}, "data": cb_key, "message": {"chat": {"id": cid, "type": "supergroup"}, "message_id": 240}}})
        assert any(c[0] == "editMessageText" for c in rec.calls)

    # Символьная капча c_no / c_ok callbacks (без рекламы и кнопок после прохождения)
    bot.handle_new_chat_members(cid, [{"id": 666777888, "first_name": "Newbie"}], force=True)
    assert f"{cid}_666777888" in bot.load_mod_data()["pending_captcha"]
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_wrong", "from": {"id": 666777888}, "data": f"c_no:{cid}:666777888:●", "message": {"chat": {"id": 666777888}, "message_id": 401}}})
    assert any(c[0] == "answerCallbackQuery" and "Неверный символ" in c[1]["text"] for c in rec.calls)
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_right", "from": {"id": 666777888}, "data": f"c_ok:{cid}:666777888:◆", "message": {"chat": {"id": 666777888}, "message_id": 401}}})
    assert f"{cid}_666777888" not in bot.load_mod_data()["pending_captcha"]
    edit_ok = [c[1] for c in rec.calls if c[0] == "editMessageText"][-1]
    assert "Проверка успешно пройдена" in edit_ok["text"]
    assert "reply_markup" not in edit_ok and "а пока" not in edit_ok["text"].lower()
    print(" -> Iris Admin commands & subordination OK")


def test_pm_game_flows():
    print("[TEST] 6. PM Game Launcher & Creator tools...")
    rec = reset_state()
    creator_id = 1802519292
    player_id = 777888999

    for txt, expected in [
        ("/start", "Spore Tower Defense"),
        ("/help", "Справочник команд"),
        ("/whoami", str(player_id)),
    ]:
        rec.calls.clear()
        bot.handle_update({"message": {"message_id": 300, "chat": {"id": player_id, "type": "private"}, "from": {"id": player_id, "username": "pl"}, "text": txt}})
        assert any(c[0] == "sendMessage" and expected in c[1].get("text", "") for c in rec.calls), f"Failed PM check for {txt}"

    # Пересланный канал/чат в ЛС создателя предлагает кнопку добавления в вайтлист
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 301,
            "chat": {"id": creator_id, "type": "private"},
            "from": {"id": creator_id, "username": "gyviii"},
            "forward_origin": {"type": "chat", "chat": {"id": -100555666777, "title": "Forwarded Chat"}},
        }
    })
    assert any(c[0] == "sendMessage" and "add_chat:-100555666777" in str(c[1].get("reply_markup", "")) for c in rec.calls)
    print(" -> PM Game Launcher & Creator tools OK")


def test_adversarial_fixes_and_new_iris_features():
    print("[TEST] 7. Adversarial edge cases, security guards & new Iris admin features...")
    rec = reset_state()
    rec.chat_perms = {"can_send_messages": True, "can_invite_users": True, "can_send_photos": True}
    cid = -1003979980916
    creator_id = 1802519292
    adm1_id = 111222333
    adm2_id = 111222444
    mod_id = 444555666
    alice_id = 777888999
    bob_id = 777888111

    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["adm1"] = (str(adm1_id), "@adm1")
    bot._KNOWN_USERS["adm2"] = (str(adm2_id), "@adm2")
    bot._KNOWN_USERS["mod1"] = (str(mod_id), "@mod1")
    bot._KNOWN_USERS["alice"] = (str(alice_id), "@alice")
    bot._KNOWN_USERS["bob"] = (str(bob_id), "@bob")
    bot.set_chat_role(cid, adm1_id, "admin", creator_id, "@adm1")
    bot.set_chat_role(cid, adm2_id, "admin", creator_id, "@adm2")
    bot.set_chat_role(cid, mod_id, "moder", creator_id, "@mod1")

    # 7.1 Whitelist deletion MUST NOT resurrect when chat_topics is non-empty!
    md = bot.load_mod_data()
    md["chat_topics"][str(cid)] = 7
    bot.save_mod_data(md)
    assert bot.remove_whitelisted_chat(cid) is True
    assert not bot.is_chat_whitelisted(cid), "Deleted last whitelisted chat resurrected from chat_topics!"
    assert bot.load_mod_data(force=True)["whitelisted_chats"] == {}
    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)

    # 7.2 Security: muted user NOT in pending_captcha CANNOT self-unmute via /start verify_ or stale c_ok!
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 400,
            "chat": {"id": alice_id, "type": "private"},
            "from": {"id": alice_id, "username": "alice"},
            "text": f"/start verify_{cid}",
        }
    })
    assert any(c[0] == "sendMessage" and "нет активной входной проверки" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({
        "callback_query": {
            "id": "cb_exploit",
            "from": {"id": alice_id, "username": "alice"},
            "data": f"c_ok:{cid}:{alice_id}:◆",
            "message": {"chat": {"id": alice_id}, "message_id": 401},
        }
    })
    assert not any(c[0] == "restrictChatMember" for c in rec.calls), "Non-pending user bypassed mute via c_ok!"

    # 7.3 Manual unmute via Telegram UI (chat_member restricted -> member) clears pending_captcha!
    bot.handle_new_chat_members(cid, [{"id": bob_id, "first_name": "Bob", "username": "bob"}], force=True)
    assert bot.is_user_pending_captcha(cid, bob_id)
    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": adm1_id, "username": "adm1"},
            "old_chat_member": {"status": "restricted", "is_member": True, "can_send_messages": False, "user": {"id": bob_id, "first_name": "Bob", "username": "bob"}},
            "new_chat_member": {"status": "member", "user": {"id": bob_id, "first_name": "Bob", "username": "bob"}},
        }
    })
    assert not bot.is_user_pending_captcha(cid, bob_id), "Manual Telegram UI unmute must clear pending_captcha!"
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 402, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": bob_id, "username": "bob"}, "text": "привет всем"}})
    assert not any(c[0] == "deleteMessage" and c[1]["message_id"] == 402 for c in rec.calls)

    # 7.4 Duration parsing fixes: 30s skew guard, bare units ('час', 'день'), and no mid-reason number-eating!
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 403, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мут @alice 30с флуд"}})
    mute_30 = [c[1] for c in rec.calls if c[0] == "restrictChatMember"][-1]
    assert mute_30["until_date"] >= int(time.time()) + 33, "30s mute must pad until_date >= 35s against Telegram skew!"

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 404, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мут час @bob проверка"}})
    assert any(c[0] == "sendMessage" and "1 ч." in c[1].get("text", "") and "проверка" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 405, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "бан @alice правило 3"}})
    ban_perm = [c[1] for c in rec.calls if c[0] == "banChatMember"][-1]
    assert "until_date" not in ban_perm, "'бан @alice правило 3' MUST be permanent, not 3-minute ban!"
    assert any(c[0] == "sendMessage" and "правило 3" in c[1].get("text", "") for c in rec.calls)
    bot.handle_update({"message": {"message_id": 406, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "разбан @alice"}})

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 407, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "варн @bob 2 раза капсил"}})
    assert any(c[0] == "sendMessage" and "2 раза капсил" in c[1].get("text", "") for c in rec.calls)

    # 7.5 Subordination: Admin CANNOT demote peer Admin via 'снять модер @adm2'!
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 408, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "снять модер @adm2"}})
    assert bot.get_user_chat_rank(cid, adm2_id) == bot.RANK_ADMIN, "Peer admin bypassed subordination via 'снять модер'!"

    # 7.6 Unknown @user in 'варны' and 'ранг' returns error instead of caller's own data!
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 409, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "варны @nonexistent_xyz"}})
    assert any(c[0] == "sendMessage" and "не зафиксирован" in c[1].get("text", "") for c in rec.calls)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 410, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "ранг @nonexistent_xyz"}})
    assert any(c[0] == "sendMessage" and "не зафиксирован" in c[1].get("text", "") for c in rec.calls)

    # 7.7 False positive guards & spaced '+ ' / '- ' commands
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 411, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": alice_id, "username": "alice"}, "text": "кто ты вообще такой?"}})
    bot.handle_update({"message": {"message_id": 412, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": alice_id, "username": "alice"}, "text": "помощь нужна"}})
    assert not any(c[0] == "sendMessage" for c in rec.calls), f"Casual phrase triggered bot: {rec.calls}"

    bot.handle_update({"message": {"message_id": 413, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "- варн @bob"}})
    assert bot.load_mod_data()["warns"].get(f"{cid}_{bob_id}", 0) == 0

    # 7.8 Reply override & anonymous admin reply protection
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 414,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": mod_id, "username": "mod1"},
            "text": "мут @bob 10м",
            "reply_to_message": {"message_id": 402, "from": {"id": alice_id, "username": "alice"}},
        }
    })
    assert [c[1] for c in rec.calls if c[0] == "restrictChatMember"][-1]["user_id"] == bob_id

    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 415,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": mod_id, "username": "mod1"},
            "text": "мут 10м",
            "reply_to_message": {"message_id": 209, "sender_chat": {"id": cid, "type": "supergroup"}, "from": {"id": 1087968824, "is_bot": True, "username": "GroupAnonymousBot"}},
        }
    })
    assert not any(c[0] == "restrictChatMember" for c in rec.calls)

    # 7.9 Мутлист + unrestrict restores chat default permissions (can_invite_users=True)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 416, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мутлист"}})
    assert any(c[0] == "sendMessage" and "@bob" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 417, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "размут @bob"}})
    unmute_call = [c[1] for c in rec.calls if c[0] == "restrictChatMember"][-1]
    assert unmute_call["permissions"].get("can_invite_users") is True
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 418, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мутлист"}})
    assert any(c[0] == "sendMessage" and "@bob" not in c[1].get("text", "") for c in rec.calls)

    # 7.10 '-смс @user [N]' selective clean + topic lock/unlock + topic unpinAll + chat_join_request
    bot.handle_update({"message": {"message_id": 420, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": alice_id, "username": "alice"}, "text": "alice spam 1"}})
    bot.handle_update({"message": {"message_id": 421, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": bob_id, "username": "bob"}, "text": "bob keep"}})
    bot.handle_update({"message": {"message_id": 422, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": alice_id, "username": "alice"}, "text": "alice spam 2"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 423, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "-смс @alice 5"}})
    del_ids = [c[1]["message_ids"] for c in rec.calls if c[0] == "deleteMessages"][0]
    assert 420 in del_ids and 422 in del_ids and 423 in del_ids and 421 not in del_ids

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 424, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "закрыть тему"}})
    assert any(c[0] == "closeForumTopic" and c[1]["message_thread_id"] == 7 for c in rec.calls)
    bot.handle_update({"message": {"message_id": 425, "message_thread_id": 7, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "открепить все"}})
    assert any(c[0] == "unpinAllForumTopicMessages" and c[1]["message_thread_id"] == 7 for c in rec.calls)

    bot.handle_update({"chat_join_request": {"chat": {"id": cid, "type": "supergroup"}, "from": {"id": 999000111, "username": "jr_user", "first_name": "JR"}}})
    tid_jr, _, _, _ = bot.resolve_command_target({}, ["@jr_user"], cid)
    assert tid_jr == 999000111

    # 7.11 PM forward priority with sender_chat & text 'правила'
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 430,
            "chat": {"id": creator_id, "type": "private"},
            "from": {"id": creator_id, "username": "gyviii"},
            "text": "правила",
            "forward_origin": {"type": "chat", "sender_chat": {"id": -100999888777, "title": "Secret Group"}},
        }
    })
    assert any(c[0] == "sendMessage" and "add_chat:-100999888777" in str(c[1].get("reply_markup", "")) for c in rec.calls)

    # 7.12 register_known_user: preserves real display_name against ID fallback & cleans old alias on rename
    bot.register_known_user(888111222, None, "Real Name")
    bot.register_known_user(888111222, None, "ID:888111222")
    assert bot.load_mod_data()["known_users_by_id"]["888111222"] == "Real Name"
    bot.register_known_user(888111222, "old_nick", "@old_nick")
    bot.register_known_user(888111222, "new_nick", "@new_nick")
    assert "old_nick" not in bot._KNOWN_USERS and "new_nick" in bot._KNOWN_USERS

    # 7.13 Warn 3/3 failure honesty + chat unlock failure preserves saved_chat_perms
    orig_api = bot.api
    def failing_restrict(method, **kw):
        if method in ("restrictChatMember", "setChatPermissions"):
            rec.calls.append((method, copy.deepcopy(kw)))
            return {"ok": False, "description": "Bad Request: not enough rights"}
        return orig_api(method, **kw)

    bot.handle_update({"message": {"message_id": 431, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "закрыть чат"}})
    assert str(cid) in bot.load_mod_data()["saved_chat_perms"]

    bot.api = failing_restrict
    try:
        bot.handle_update({"message": {"message_id": 432, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm1_id, "username": "adm1"}, "text": "открыть чат"}})
        assert str(cid) in bot.load_mod_data()["saved_chat_perms"], "Failed unlock must NOT delete saved_chat_perms!"

        for i in range(3):
            rec.calls.clear()
            bot.handle_update({"message": {"message_id": 433 + i, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": f"варн @alice w{i+1}"}})
        assert bot.load_mod_data()["warns"].get(f"{cid}_{alice_id}") == 3
        assert any(c[0] == "sendMessage" and "не удалось" in c[1].get("text", "").lower() for c in rec.calls)
    finally:
        bot.api = orig_api

    print(" -> Adversarial fixes & new Iris features OK")


def test_non_creator_settings_and_admin_only_help():
    print("[TEST] 8. Non-creator toggle_hidden & admin-only help/command enforcement...")
    rec = reset_state()
    cid = -1003979980916
    creator_id = 1802519292
    mod_id = 444555666
    player_id = 777888999
    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["mod1"] = (str(mod_id), "@mod1")
    bot._KNOWN_USERS["alice"] = (str(player_id), "@alice")
    bot.set_chat_role(cid, mod_id, "moder", creator_id, "@mod1")

    # 8.1 toggle_hidden в ЛС должен работать для обычного игрока (не создателя)!
    user_store = {str(player_id): {"nick": "@alice", "role": "player", "hidden": False}}
    mod_doc_store = {}

    class MockUserDoc:
        def __init__(self, col_name, uid):
            self.col_name = col_name
            self.uid = str(uid)

        def get(self, timeout=5):
            class Snap:
                def __init__(self, d):
                    self._d = d
                    self.exists = d is not None
                def to_dict(self):
                    return copy.deepcopy(self._d)
            if self.col_name == "settings":
                return Snap(mod_doc_store.get(self.uid))
            return Snap(user_store.get(self.uid))

        def set(self, payload, **kwargs):
            if self.col_name == "settings":
                mod_doc_store[self.uid] = copy.deepcopy(payload)
                return
            cur = dict(user_store.get(self.uid, {})) if kwargs.get("merge") else {}
            cur.update(copy.deepcopy(payload))
            user_store[self.uid] = cur

    class MockUserDB:
        def collection(self, name):
            class Col:
                def __init__(self, cname):
                    self.cname = cname
                def document(self, did):
                    return MockUserDoc(self.cname, did)
                def where(self, *a, **kw):
                    class Q:
                        def limit(self, n):
                            return self
                        def stream(self):
                            return []
                    return Q()
            return Col(name)

    bot.db = MockUserDB()
    try:
        rec.calls.clear()
        bot.handle_update({"message": {"message_id": 500, "chat": {"id": player_id, "type": "private"}, "from": {"id": player_id, "username": "alice"}, "text": "/settings"}})
        assert any(c[0] == "sendMessage" and "Скрыт из списка: Нет" in c[1].get("text", "") for c in rec.calls)

        rec.calls.clear()
        bot.handle_update({"callback_query": {"id": "cb_hide", "from": {"id": player_id, "username": "alice"}, "data": "toggle_hidden", "message": {"chat": {"id": player_id, "type": "private"}, "message_id": 501}}})
        assert user_store[str(player_id)]["hidden"] is True, "Non-creator failed to toggle_hidden!"
        assert not any(c[0] == "answerCallbackQuery" and "только создателю" in c[1].get("text", "").lower() for c in rec.calls)
        assert any(c[0] == "editMessageText" and "Скрыт из списка: Да" in c[1].get("text", "") for c in rec.calls)

        rec.calls.clear()
        bot.handle_update({"callback_query": {"id": "cb_show", "from": {"id": player_id, "username": "alice"}, "data": "toggle_hidden", "message": {"chat": {"id": player_id, "type": "private"}, "message_id": 501}}})
        assert user_store[str(player_id)]["hidden"] is False
    finally:
        bot.db = None

    # 8.2 "нужны ток админские команды": обычный участник в группе не может открыть админ-справку
    for help_txt in ("помощь", "хелп", "команды", "инфо", "справка", "/help", "правила"):
        rec.calls.clear()
        bot.handle_update({"message": {"message_id": 510, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": player_id, "username": "alice"}, "text": help_txt}})
        sent_texts = [c[1].get("text", "") for c in rec.calls if c[0] == "sendMessage"]
        assert len(sent_texts) == 1
        assert "Справочник админ-команд" not in sent_texts[0], f"Ordinary member leaked admin help via {help_txt}!"
        assert "выберите раздел" not in sent_texts[0].lower()
        assert "мут [время]" not in sent_texts[0].lower()
        assert not any("h_main" in str(c[1].get("reply_markup", "")) for c in rec.calls if c[0] == "sendMessage")

    # Когда правила заданы, обычный участник видит правила БЕЗ кнопки h_main, а Модер+ — с кнопкой h_main
    bot.handle_update({"message": {"message_id": 511, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "+правила 1. Без спама"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 512, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": player_id, "username": "alice"}, "text": "правила"}})
    assert any(c[0] == "sendMessage" and "Без спама" in c[1].get("text", "") and "reply_markup" not in c[1] for c in rec.calls)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 513, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "правила"}})
    assert any(c[0] == "sendMessage" and "Без спама" in c[1].get("text", "") and "h_main" in str(c[1].get("reply_markup", "")) for c in rec.calls)

    # В ЛС обычный игрок НЕ видит документацию админ-команд ни по /help, ни по "помощь", ни по h_*
    assert "мут [время]" not in bot.commands_text("player").lower()
    for pm_txt in ("/help", "помощь", "команды", bot.HELP_BUTTON):
        rec.calls.clear()
        bot.handle_update({"message": {"message_id": 514, "chat": {"id": player_id, "type": "private"}, "from": {"id": player_id, "username": "alice"}, "text": pm_txt}})
        sent_pm = [c[1].get("text", "") for c in rec.calls if c[0] == "sendMessage"]
        assert len(sent_pm) == 1 and "мут [время]" not in sent_pm[0].lower() and "Модерация чата" not in sent_pm[0]

    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_pm_h_bad", "from": {"id": player_id, "username": "alice"}, "data": "h_mod", "message": {"chat": {"id": player_id, "type": "private"}, "message_id": 515}}})
    assert any(c[0] == "answerCallbackQuery" and c[1].get("show_alert") is True for c in rec.calls)
    assert not any(c[0] == "editMessageText" for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_pm_h_ok", "from": {"id": mod_id, "username": "mod1"}, "data": "h_mod", "message": {"chat": {"id": mod_id, "type": "private"}, "message_id": 516}}})
    assert any(c[0] == "editMessageText" for c in rec.calls)
    print(" -> Non-creator settings & admin-only help OK")


def test_dynamic_bot_closed_topic_and_bounded_cache():
    print("[TEST] 9. Dynamic bot username, closed-topic fallback, bounded known_users & spoof/ergonomics guards...")
    rec = reset_state()
    cid = -1003979980916
    creator_id = 1802519292
    mod_id = 444555666
    player_id = 777888999
    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["mod1"] = (str(mod_id), "@mod1")
    bot._KNOWN_USERS["alice"] = (str(player_id), "@alice")
    bot.set_chat_role(cid, mod_id, "moder", creator_id, "@mod1")

    # 9.1 Динамический BOT_USERNAME из getMe и фоллбэк send_group_msg на TOPIC_CLOSED
    orig_api = bot.api
    def custom_bot_and_closed_topic_api(method, **kwargs):
        if method == "getMe":
            rec.calls.append((method, copy.deepcopy(kwargs)))
            return {"ok": True, "result": {"id": 999111222, "username": "CustomSporeBot"}}
        if method == "sendMessage" and kwargs.get("message_thread_id") == 99:
            rec.calls.append((method, copy.deepcopy(kwargs)))
            return {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_CLOSED"}
        return orig_api(method, **kwargs)

    bot._BOT_INFO = None
    bot.api = custom_bot_and_closed_topic_api
    try:
        rec.calls.clear()
        bot.handle_new_chat_members(cid, [{"id": 333111000, "first_name": "TopicUser"}], message_thread_id=99, force=True)
        root_sends = [c[1] for c in rec.calls if c[0] == "sendMessage" and "message_thread_id" not in c[1]]
        assert len(root_sends) == 1, "Expected fallback send to General on TOPIC_CLOSED!"
        assert "https://t.me/CustomSporeBot?start=verify_" in str(root_sends[0].get("reply_markup", ""))
    finally:
        bot.api = orig_api

    # Игнорируем команды для другого бота (/help@OtherBot)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 520, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "/help@SomeOtherBot"}})
    assert not any(c[0] == "sendMessage" for c in rec.calls)

    # 9.2 Отсутствие write amplification в get_chat_admins_dict и ограничение роста known_users
    save_calls = []
    orig_save = bot.save_mod_data
    def counting_save(d):
        save_calls.append(1)
        return orig_save(d)

    def multi_admin_api(method, **kwargs):
        if method == "getChatAdministrators":
            rec.calls.append((method, copy.deepcopy(kwargs)))
            return {
                "ok": True,
                "result": [
                    {"status": "administrator", "user": {"id": 8100000 + i, "username": f"adm_batch_{i}", "first_name": f"Adm{i}"}}
                    for i in range(5)
                ],
            }
        return orig_api(method, **kwargs)

    bot.save_mod_data = counting_save
    bot.api = multi_admin_api
    try:
        save_calls.clear()
        bot.get_chat_admins_dict(cid, force=True)
        assert len(save_calls) <= 1, f"Write amplification! Expected <= 1 save, got {len(save_calls)}"
    finally:
        bot.save_mod_data = orig_save
        bot.api = orig_api

    # Bounded growth known_users с сохранением защищённых UID
    big_data = bot.load_mod_data()
    big_data["chat_mutes"][str(cid)] = {"7000001": {"name": "MutedUser", "reason": "test", "until": int(time.time()) + 3600}}
    for i in range(bot.MAX_KNOWN_USERS + 50):
        uid_s = str(6000000 + i)
        un_s = f"bulk_user_{i}"
        big_data["known_users"][un_s] = [uid_s, f"@{un_s}"]
        big_data["known_users_by_id"][uid_s] = f"@{un_s}"
    big_data["known_users"]["protected_muted"] = ["7000001", "@protected_muted"]
    big_data["known_users_by_id"]["7000001"] = "@protected_muted"
    sanitized = bot.sanitize_mod_data(big_data)
    assert len(sanitized["known_users_by_id"]) <= bot.MAX_KNOWN_USERS
    assert len(sanitized["known_users"]) <= bot.MAX_KNOWN_USERS
    assert "7000001" in sanitized["known_users_by_id"], "Protected muted user was evicted!"
    assert "bulk_user_0" not in sanitized["known_users"], "Oldest non-protected entry was not evicted!"

    # 9.3 Безопасность first_name spoofing ('@gyviii' в имени) + 'на <время>' + анти-ложные срабатывания
    spoof_id = 999888777
    bot.register_known_user(spoof_id, None, "@gyviii")
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 530, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": f"мут {spoof_id} на 10м тест спуфа"}})
    assert any(c[0] == "restrictChatMember" and c[1]["user_id"] == spoof_id for c in rec.calls), "First-name spoofing bypassed moderation!"
    assert any(c[0] == "sendMessage" and "10 мин." in c[1].get("text", "") and "тест спуфа" in c[1].get("text", "") for c in rec.calls)

    # 'варн @alice на зло' НЕ должно терять 'на'
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 531, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "варн @alice на зло"}})
    assert any(c[0] == "sendMessage" and "на зло" in c[1].get("text", "") for c in rec.calls)

    # Разговорные фразы НЕ должны срабатывать
    rec.calls.clear()
    for casual in ("лог сломался", "приветствие топ", "проверка связи", "админы спят", "ранг высокий нужен", "варны работают?"):
        bot.handle_update({"message": {"message_id": 532, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": casual}})
    assert not any(c[0] == "sendMessage" for c in rec.calls), f"Casual phrase triggered bot: {rec.calls}"

    print(" -> Dynamic bot username, closed topic & bounded cache OK")


def test_reply_reason_whitelist_and_expiry():
    print("[TEST] 10. Reply-reason target safety, auto-whitelist execution, ban expiry & zombie aliases...")
    rec = reset_state()
    cid = -1003979980916
    creator_id = 1802519292
    adm_id = 111222333
    alice_id = 777888999
    bob_id = 777888111

    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["adm1"] = (str(adm_id), "@adm1")
    bot._KNOWN_USERS["alice"] = (str(alice_id), "@alice")
    bot._KNOWN_USERS["bob"] = (str(bob_id), "@bob")
    bot.set_chat_role(cid, adm_id, "admin", creator_id, "@adm1")

    # 10.1 Reply target NOT hijacked by t.me/ link or @mention inside reason text!
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 600,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": adm_id, "username": "adm1"},
            "text": "бан 1д реклама t.me/scam_group",
            "reply_to_message": {"message_id": 599, "from": {"id": alice_id, "username": "alice"}},
        }
    })
    ban_c = [c[1] for c in rec.calls if c[0] == "banChatMember"]
    assert len(ban_c) == 1 and ban_c[0]["user_id"] == alice_id, f"Wrong target banned: {ban_c}"
    assert any(c[0] == "sendMessage" and "t.me/scam_group" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 601,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": adm_id, "username": "adm1"},
            "text": "варн пинганул @gyviii",
            "reply_to_message": {"message_id": 599, "from": {"id": alice_id, "username": "alice"}},
        }
    })
    assert bot.load_mod_data()["warns"].get(f"{cid}_{alice_id}") == 1
    assert any(c[0] == "sendMessage" and "пинганул @gyviii" in c[1].get("text", "") for c in rec.calls)

    # Leading target after duration STILL overrides reply
    rec.calls.clear()
    bot.handle_update({
        "message": {
            "message_id": 602,
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": adm_id, "username": "adm1"},
            "text": "мут 10м @bob спам",
            "reply_to_message": {"message_id": 599, "from": {"id": alice_id, "username": "alice"}},
        }
    })
    assert [c[1] for c in rec.calls if c[0] == "restrictChatMember"][-1]["user_id"] == bob_id

    # 10.2 Creator's first command in unwhitelisted group whitelists AND executes!
    new_cid = -100888777666
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 603, "chat": {"id": new_cid, "type": "supergroup", "title": "New"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "тест"}})
    assert bot.is_chat_whitelisted(new_cid)
    assert any(c[0] == "sendMessage" and "SporeTD Bot активен" in c[1].get("text", "") for c in rec.calls)

    # 10.3 Expired temporary bans cleaned from банлист + manual Telegram UI unban clears chat_bans
    md = bot.load_mod_data()
    md["chat_bans"][str(cid)] = {
        str(alice_id): {"name": "@alice", "reason": "old temp", "by": "@adm1", "until": int(time.time()) - 60, "time": 1},
        str(bob_id): {"name": "@bob", "reason": "perm", "by": "@adm1", "until": 0, "time": 1},
    }
    bot.save_mod_data(md)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 604, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": adm_id, "username": "adm1"}, "text": "банлист"}})
    bl_txt = [c[1]["text"] for c in rec.calls if c[0] == "sendMessage"][-1]
    assert "@bob" in bl_txt and "@alice" not in bl_txt
    assert str(alice_id) not in bot.load_mod_data()["chat_bans"][str(cid)]

    bot.handle_update({
        "chat_member": {
            "chat": {"id": cid, "type": "supergroup"},
            "from": {"id": adm_id, "username": "adm1"},
            "old_chat_member": {"status": "kicked", "user": {"id": bob_id, "username": "bob"}},
            "new_chat_member": {"status": "left", "user": {"id": bob_id, "username": "bob"}},
        }
    })
    assert str(bob_id) not in bot.load_mod_data()["chat_bans"][str(cid)]

    # 10.4 Removing whitelisted chat by @username removes ALL numeric aliases too
    pub_id = -10011223344
    rec.get_chat_users["pub_chat"] = {"id": pub_id, "type": "supergroup", "title": "Pub", "username": "pub_chat"}
    bot.add_whitelisted_chat("@pub_chat", added_by=creator_id)
    assert bot.is_chat_whitelisted(pub_id)
    assert bot.remove_whitelisted_chat("@pub_chat") is True
    assert not bot.is_chat_whitelisted(pub_id), "Zombie numeric aliases remained after @username removal!"
    print(" -> Reply-reason target safety, auto-whitelist, ban expiry & alias cleanup OK")


def test_iris_ergonomics_durations_warnlist_and_guards():
    print("[TEST] 11. Durations, warnlist, multi-unwarn, captcha failure honesty & bot/API guards...")
    rec = reset_state()
    cid = -1003979980916
    creator_id = 1802519292
    mod_id = 444555666
    alice_id = 777888999
    bob_id = 777888111

    bot.add_whitelisted_chat(cid, "Spore Chat", creator_id)
    bot._KNOWN_USERS["mod1"] = (str(mod_id), "@mod1")
    bot._KNOWN_USERS["alice"] = (str(alice_id), "@alice")
    bot._KNOWN_USERS["bob"] = (str(bob_id), "@bob")
    bot.set_chat_role(cid, mod_id, "moder", creator_id, "@mod1")

    # 11.1 Compound durations, trailing punctuation, 'пол часа', English units, numbered lists
    assert bot.parse_time_str("1ч30м") == 5400
    assert bot.parse_time_str("10м,") == 600
    assert bot.parse_time_str("2hours") == 7200
    assert bot.parse_time_str("1.") is None

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 700, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мут @alice 1ч30м флуд"}})
    assert any(c[0] == "sendMessage" and "1 ч. 30 мин." in c[1].get("text", "") and "флуд" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 701, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "мут @bob пол часа спам"}})
    assert any(c[0] == "sendMessage" and "30 мин." in c[1].get("text", "") and "спам" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 702, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "анмут @alice"}})
    assert any(c[0] == "sendMessage" and "размут" in c[1].get("text", "").lower() for c in rec.calls)

    # 11.2 Варнлист, приватность чужих варнов, 'снять 2 варна', '-варн' при 0 варнов
    bot.handle_update({"message": {"message_id": 703, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "варн @alice w1"}})
    bot.handle_update({"message": {"message_id": 704, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "варн @alice w2"}})

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 705, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "варнлист"}})
    assert any(c[0] == "sendMessage" and "@alice" in c[1].get("text", "") and "2/3" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 706, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": bob_id, "username": "bob"}, "text": "варны @alice"}})
    assert any(c[0] == "sendMessage" and "Модер" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 707, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "снять 2 варна @alice"}})
    assert bot.load_mod_data()["warns"].get(f"{cid}_{alice_id}", 0) == 0

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 708, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "-варн @alice"}})
    assert any(c[0] == "sendMessage" and "нет активных предупреждений" in c[1].get("text", "") for c in rec.calls)

    # 11.3 Игнорируем других ботов, проверяем права роли до поиска цели, без лишнего getChatMember, id, General=1
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 709, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": 999888, "is_bot": True, "username": "OtherBot"}, "text": "помощь"}})
    assert not any(c[0] == "sendMessage" for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 710, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": alice_id, "username": "alice"}, "text": "админ @unknown_xyz"}})
    assert any(c[0] == "sendMessage" and "Создатель" in c[1].get("text", "") and "не зафиксирован" not in c[1].get("text", "") for c in rec.calls)

    bot._CHAT_ADMINS_CACHE.pop(str(cid), None)
    rec.calls.clear()
    bot.get_user_chat_rank(cid, bob_id, "bob")
    assert sum(1 for c in rec.calls if c[0] == "getChatMember") == 0, "Redundant getChatMember after getChatAdministrators!"

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 711, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": mod_id, "username": "mod1"}, "text": "id @alice"}})
    assert any(c[0] == "sendMessage" and str(alice_id) in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 712, "message_thread_id": 1, "chat": {"id": cid, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "закрыть тему"}})
    assert any(c[0] == "closeGeneralForumTopic" for c in rec.calls)

    # 11.4 Captcha c_ok НЕ врёт об успехе и не удаляет pending_captcha если restrictChatMember упал
    bot.handle_new_chat_members(cid, [{"id": 555666777, "first_name": "CapFail"}], force=True)
    orig_api = bot.api
    def fail_unmute(method, **kw):
        if method == "restrictChatMember":
            rec.calls.append((method, copy.deepcopy(kw)))
            return {"ok": False, "description": "Bad Request: not enough rights"}
        return orig_api(method, **kw)
    bot.api = fail_unmute
    try:
        rec.calls.clear()
        bot.handle_update({"callback_query": {"id": "cb_cap_fail", "from": {"id": 555666777}, "data": f"c_ok:{cid}:555666777:●", "message": {"chat": {"id": 555666777}, "message_id": 800}}})
        assert bot.is_user_pending_captcha(cid, 555666777)
        assert any(c[0] == "answerCallbackQuery" and c[1].get("show_alert") is True for c in rec.calls)
    finally:
        bot.api = orig_api

    print(" -> Durations, warnlist, multi-unwarn, captcha honesty & guards OK")


def test_network_grid_propagation():
    print("[TEST] 12. Network grid ('сетка'): cross-chat bans/mutes, join/message guards, unban/unmute sync & toggles...")
    rec = reset_state()
    chat_a = -100111222333
    chat_b = -100444555666
    chat_c = -100777888999
    creator_id = 1802519292
    adm_a = 111000111
    mod_a = 111000222
    adm_beta_uid = 222000333
    spammer_id = 333000444
    fluder_id = 555000666
    warn_u_id = 666000777

    bot.add_whitelisted_chat(chat_a, "Alpha Chat", creator_id)
    bot.add_whitelisted_chat(chat_b, "Beta Chat", creator_id)
    bot.add_whitelisted_chat(chat_c, "Gamma Chat", creator_id)

    bot._KNOWN_USERS["adm_a"] = (str(adm_a), "@adm_a")
    bot._KNOWN_USERS["mod_a"] = (str(mod_a), "@mod_a")
    bot._KNOWN_USERS["adm_beta"] = (str(adm_beta_uid), "@adm_beta")
    bot._KNOWN_USERS["spammer"] = (str(spammer_id), "@spammer")
    bot._KNOWN_USERS["fluder"] = (str(fluder_id), "@fluder")
    bot._KNOWN_USERS["warnu"] = (str(warn_u_id), "@warnu")

    bot.set_chat_role(chat_a, adm_a, "admin", creator_id, "@adm_a")
    bot.set_chat_role(chat_a, mod_a, "moder", creator_id, "@mod_a")
    bot.set_chat_role(chat_b, adm_beta_uid, "admin", creator_id, "@adm_beta")

    # 12.1 Бан в Alpha: Админ Beta защищён от бана в Beta, а в Alpha и Gamma банится
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 800, "chat": {"id": chat_a, "type": "supergroup", "title": "Alpha Chat"}, "from": {"id": adm_a, "username": "adm_a"}, "text": "бан @adm_beta тест ранга"}})
    banned_chats = {c[1]["chat_id"] for c in rec.calls if c[0] == "banChatMember" and c[1]["user_id"] == adm_beta_uid}
    assert chat_a in banned_chats and chat_c in banned_chats and chat_b not in banned_chats, f"Peer-chat admin immunity failed: {banned_chats}"
    # Очищаем, чтобы не мешал дальше
    bot.handle_update({"message": {"message_id": 801, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "разбан @adm_beta"}})

    # 12.2 Сетевой бан распространяется на все 3 чата + по кд ловит вход, заявку, сообщение и капчу
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 802, "chat": {"id": chat_a, "type": "supergroup", "title": "Alpha Chat"}, "from": {"id": adm_a, "username": "adm_a"}, "text": "бан @spammer рейд"}})
    ban_chats_sp = {c[1]["chat_id"] for c in rec.calls if c[0] == "banChatMember" and c[1]["user_id"] == spammer_id}
    assert ban_chats_sp == {chat_a, chat_b, chat_c}, f"Expected ban across all 3 chats, got {ban_chats_sp}"
    assert str(spammer_id) in bot.load_mod_data()["network_bans"]

    # chat_join_request в Beta -> авто-отклонён
    rec.calls.clear()
    bot.handle_update({"chat_join_request": {"chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": spammer_id, "username": "spammer", "first_name": "Spam"}}})
    assert any(c[0] == "declineChatJoinRequest" and c[1]["chat_id"] == chat_b and c[1]["user_id"] == spammer_id for c in rec.calls)

    # Перезаход (new_chat_members) в Beta -> мгновенный бан БЕЗ капчи
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 803, "chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": adm_a}, "new_chat_members": [{"id": spammer_id, "username": "spammer", "first_name": "Spam"}]}})
    assert any(c[0] == "banChatMember" and c[1]["chat_id"] == chat_b and c[1]["user_id"] == spammer_id for c in rec.calls)
    assert not bot.is_user_pending_captcha(chat_b, spammer_id)

    # Сообщение в Gamma от забаненного -> deleteMessage + banChatMember
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 804, "chat": {"id": chat_c, "type": "supergroup"}, "from": {"id": spammer_id, "username": "spammer", "first_name": "Spam"}, "text": "привет"}})
    assert any(c[0] == "deleteMessage" and c[1]["chat_id"] == chat_c and c[1]["message_id"] == 804 for c in rec.calls)
    assert any(c[0] == "banChatMember" and c[1]["chat_id"] == chat_c and c[1]["user_id"] == spammer_id for c in rec.calls)

    # Попытка обойти бан старой капчей в Beta -> отклонена, unmute не вызван
    md = bot.load_mod_data()
    md["pending_captcha"][f"{chat_b}_{spammer_id}"] = {"chat_id": chat_b, "user_id": spammer_id, "first_name": "Spam", "time": time.time()}
    bot.save_mod_data(md)
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_cap_ban", "from": {"id": spammer_id, "username": "spammer", "first_name": "Spam"}, "data": f"c_ok:{chat_b}:{spammer_id}:★", "message": {"chat": {"id": spammer_id, "type": "private"}, "message_id": 805}}})
    assert not any(c[0] == "restrictChatMember" and c[1].get("permissions", {}).get("can_send_messages") is True for c in rec.calls)
    assert not bot.is_user_pending_captcha(chat_b, spammer_id)

    # 12.3 Разбан в Beta снимает сетевой бан и разбанивает в Alpha и Gamma
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 806, "chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "разбан @spammer"}})
    unban_chats = {c[1]["chat_id"] for c in rec.calls if c[0] == "unbanChatMember" and c[1]["user_id"] == spammer_id}
    assert unban_chats == {chat_a, chat_b, chat_c}, f"Expected unban across all 3 chats, got {unban_chats}"
    assert str(spammer_id) not in bot.load_mod_data()["network_bans"]

    # 12.4 Мут, авто-мут на входе, авто-мут за 3/3 варна и размут кнопкой
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 807, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": mod_a, "username": "mod_a"}, "text": "мут 10м @fluder спам"}})
    mute_chats = {c[1]["chat_id"] for c in rec.calls if c[0] == "restrictChatMember" and c[1]["user_id"] == fluder_id}
    assert mute_chats == {chat_a, chat_b, chat_c}
    assert str(fluder_id) in bot.load_mod_data()["network_mutes"]

    # Вход замученного в сетке в Beta -> мут вместо капчи
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 808, "chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": adm_a}, "new_chat_members": [{"id": fluder_id, "username": "fluder", "first_name": "Fluder"}]}})
    assert any(c[0] == "restrictChatMember" and c[1]["chat_id"] == chat_b and c[1]["user_id"] == fluder_id and c[1]["permissions"]["can_send_messages"] is False for c in rec.calls)
    assert not bot.is_user_pending_captcha(chat_b, fluder_id)

    # Не-мут (только капча) у другого юзера в Gamma не должен сниматься при чужом размуте
    md = bot.load_mod_data()
    pend_u = 888999111
    md["pending_captcha"][f"{chat_c}_{pend_u}"] = {"chat_id": chat_c, "user_id": pend_u, "first_name": "Pend", "time": time.time()}
    bot.save_mod_data(md)

    # Снятие мута кнопкой m_unmute -> снимает мут по всей сетке
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_unmute_net", "from": {"id": mod_a, "username": "mod_a", "first_name": "ModA"}, "data": f"m_unmute:{chat_a}:{fluder_id}", "message": {"chat": {"id": chat_a, "type": "supergroup"}, "message_id": 809}}})
    unmute_chats = {c[1]["chat_id"] for c in rec.calls if c[0] == "restrictChatMember" and c[1]["user_id"] == fluder_id and c[1].get("permissions", {}).get("can_send_messages") is True}
    assert unmute_chats == {chat_a, chat_b, chat_c}, f"Expected m_unmute across all 3 chats, got {unmute_chats}"
    assert str(fluder_id) not in bot.load_mod_data()["network_mutes"]
    assert bot.is_user_pending_captcha(chat_c, pend_u)

    # 3/3 варна в Alpha -> автомут по всей сетке
    for i in range(2):
        bot.handle_update({"message": {"message_id": 810 + i, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": mod_a, "username": "mod_a"}, "text": f"варн @warnu w{i}"}})
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 812, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": mod_a, "username": "mod_a"}, "text": "варн @warnu w3"}})
    assert {c[1]["chat_id"] for c in rec.calls if c[0] == "restrictChatMember" and c[1]["user_id"] == warn_u_id} == {chat_a, chat_b, chat_c}
    assert str(warn_u_id) in bot.load_mod_data()["network_mutes"]

    # 12.5 Управление -сетка / +сетка / сетка выкл / сетка вкл, антиспам речи и срок действия
    # Модер не может выключить сетку
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 813, "chat": {"id": chat_c, "type": "supergroup"}, "from": {"id": mod_a, "username": "mod_a"}, "text": "-сетка"}})
    assert any(c[0] == "sendMessage" and "только" in c[1].get("text", "").lower() for c in rec.calls)

    # Создатель исключает Gamma из сетки
    bot.handle_update({"message": {"message_id": 814, "chat": {"id": chat_c, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "-сетка"}})
    assert not bot.is_chat_in_network(chat_c) and bot.is_chat_in_network(chat_a)

    # Бан нового юзера в Alpha НЕ трогает отключённую Gamma, и при входе туда даёт капчу вместо бана
    iso_u = 777111222
    bot._KNOWN_USERS["isou"] = (str(iso_u), "@isou")
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 815, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "бан @isou изолирован"}})
    iso_ban_chats = {c[1]["chat_id"] for c in rec.calls if c[0] == "banChatMember" and c[1]["user_id"] == iso_u}
    assert iso_ban_chats == {chat_a, chat_b}, f"Excluded chat Gamma should not receive net ban: {iso_ban_chats}"
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 816, "chat": {"id": chat_c, "type": "supergroup"}, "from": {"id": creator_id}, "new_chat_members": [{"id": iso_u, "username": "isou", "first_name": "Iso"}]}})
    assert not any(c[0] == "banChatMember" and c[1]["chat_id"] == chat_c for c in rec.calls)
    assert bot.is_user_pending_captcha(chat_c, iso_u)

    # Разговорная фраза с 'сетка' НЕ срабатывает; 'сетка' и 'сетка баны' работают; ЛС кнопки работают
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 817, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": adm_a, "username": "adm_a"}, "text": "сетка в телефоне пропала"}})
    assert not any(c[0] == "sendMessage" for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 818, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": adm_a, "username": "adm_a"}, "text": "сетка баны"}})
    assert any(c[0] == "sendMessage" and "@isou" in c[1].get("text", "") for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 819, "chat": {"id": creator_id, "type": "private"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "сетка"}})
    assert any(c[0] == "sendMessage" and "net_toggle" in str(c[1].get("reply_markup", "")) for c in rec.calls)

    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 820, "chat": {"id": creator_id, "type": "private"}, "from": {"id": creator_id, "username": "gyviii"}, "text": f"сетка разбан {iso_u}"}})
    assert str(iso_u) not in bot.load_mod_data()["network_bans"]

    # Сообщение от сетевого мута в другом чате (где ещё нет локального chat_mutes) -> deleteMessage + restrictChatMember; капча не снимает мут
    md = bot.load_mod_data()
    md["chat_mutes"].get(str(chat_b), {}).pop(str(warn_u_id), None)
    md["pending_captcha"][f"{chat_b}_{warn_u_id}"] = {"chat_id": chat_b, "user_id": warn_u_id, "first_name": "WarnU", "time": time.time()}
    bot.save_mod_data(md)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 8201, "chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": warn_u_id, "username": "warnu", "first_name": "WarnU"}, "text": "обойду мут"}})
    assert any(c[0] == "deleteMessage" and c[1]["chat_id"] == chat_b and c[1]["message_id"] == 8201 for c in rec.calls)
    assert any(c[0] == "restrictChatMember" and c[1]["chat_id"] == chat_b and c[1]["user_id"] == warn_u_id and c[1]["permissions"]["can_send_messages"] is False for c in rec.calls)

    md = bot.load_mod_data()
    md["pending_captcha"][f"{chat_b}_{warn_u_id}"] = {"chat_id": chat_b, "user_id": warn_u_id, "first_name": "WarnU", "time": time.time()}
    bot.save_mod_data(md)
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_cap_mute", "from": {"id": warn_u_id, "username": "warnu", "first_name": "WarnU"}, "data": f"c_ok:{chat_b}:{warn_u_id}:◆", "message": {"chat": {"id": warn_u_id, "type": "private"}, "message_id": 8202}}})
    assert not any(c[0] == "restrictChatMember" and c[1].get("permissions", {}).get("can_send_messages") is True for c in rec.calls)

    # Возвращаем Gamma через net_chat callback, проверяем net_toggle и сетка вкл/выкл + ручной UI разбан
    rec.calls.clear()
    bot.handle_update({"callback_query": {"id": "cb_net_c", "from": {"id": creator_id, "username": "gyviii"}, "data": f"net_chat:{chat_c}", "message": {"chat": {"id": creator_id, "type": "private"}, "message_id": 8203}}})
    assert bot.is_chat_in_network(chat_c)

    bot.handle_update({"callback_query": {"id": "cb_net_tog", "from": {"id": creator_id, "username": "gyviii"}, "data": "net_toggle", "message": {"chat": {"id": creator_id, "type": "private"}, "message_id": 8203}}})
    assert not bot.is_network_enabled()
    bot.handle_update({"message": {"message_id": 8204, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "сетка вкл"}})
    assert bot.is_network_enabled()

    # Ручной разбан админом в интерфейсе TG (chat_member kicked -> left) снимает бан по всей сетке
    bot.handle_update({"message": {"message_id": 8205, "chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": creator_id, "username": "gyviii"}, "text": "бан @spammer рейд2"}})
    assert str(spammer_id) in bot.load_mod_data()["network_bans"]
    rec.calls.clear()
    bot.handle_update({"chat_member": {"chat": {"id": chat_a, "type": "supergroup"}, "from": {"id": adm_a, "username": "adm_a", "first_name": "AdmA"}, "old_chat_member": {"status": "kicked", "user": {"id": spammer_id, "username": "spammer"}}, "new_chat_member": {"status": "left", "user": {"id": spammer_id, "username": "spammer"}}}})
    assert str(spammer_id) not in bot.load_mod_data()["network_bans"]
    assert {c[1]["chat_id"] for c in rec.calls if c[0] == "unbanChatMember" and c[1]["user_id"] == spammer_id} == {chat_b, chat_c}

    # Просроченный временный бан сетки сам очищается и не банит при входе
    md = bot.load_mod_data()
    exp_u = 999000111
    md["network_bans"][str(exp_u)] = {"name": "@expired", "reason": "old", "by": "adm", "actor_rank": bot.RANK_ADMIN, "until": int(time.time()) - 10, "time": 1}
    bot.save_mod_data(md)
    rec.calls.clear()
    bot.handle_update({"message": {"message_id": 821, "chat": {"id": chat_b, "type": "supergroup"}, "from": {"id": creator_id}, "new_chat_members": [{"id": exp_u, "first_name": "Exp"}]}})
    assert not any(c[0] == "banChatMember" and c[1]["user_id"] == exp_u for c in rec.calls)
    assert str(exp_u) not in bot.load_mod_data()["network_bans"]

    print(" -> Network grid ('сетка') OK")


if __name__ == "__main__":
    try:
        test_whitelist_and_sanitization()
        test_firestore_full_overwrite_persistence()
        test_captcha_and_chat_member_fixes()
        test_target_resolution_and_formatting()
        test_iris_admin_commands_and_subordination()
        test_pm_game_flows()
        test_adversarial_fixes_and_new_iris_features()
        test_non_creator_settings_and_admin_only_help()
        test_dynamic_bot_closed_topic_and_bounded_cache()
        test_reply_reason_whitelist_and_expiry()
        test_iris_ergonomics_durations_warnlist_and_guards()
        test_network_grid_propagation()
        print("\n🎉 ALL ISOLATED BOT TESTS PASSED SUCCESSFULLY!")
    finally:
        _TEMP_DIR.cleanup()

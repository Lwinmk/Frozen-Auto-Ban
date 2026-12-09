import json
import os
import random
import re
import sqlite3
import threading
from datetime import datetime
from flask import Flask
import telebot

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN environment variable is missing. Add BOT_TOKEN in Render Environment and redeploy."
    )

DB_PATH = os.getenv("DB_PATH", "bot_memory.db")
WORDS_FILE = "banned_words.json"
SETTINGS_FILE = "bot_settings.json"
PORT = int(os.getenv("PORT", "10000"))

DEFAULT_WORDS = ["frozen"]
DEFAULT_SETTINGS = {
    "auto_ban_enabled": True,
    "ban_custom_emoji": True,
    "check_messages_ban": True,
    "delete_join_msg": True,
    "delete_links": True,
    "ban_on_links": False,
    "delete_forwards": True,
    "ban_on_forwards": False,
    "auto_reply_enabled": True,
    "ban_count": 0,
}

URL_REGEX = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+)",
    re.IGNORECASE,
)

bot = telebot.TeleBot(BOT_TOKEN)
BOT_ID = bot.get_me().id
db_lock = threading.Lock()

app = Flask(__name__)


@app.route("/")
def health_check():
    return "Bot is running!", 200


def run_flask():
    app.run(host="0.0.0.0", port=PORT, use_reloader=False)


# ================= DATABASE (AUTO-REPLY MEMORY) =================

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_key TEXT NOT NULL,
                reply_type TEXT NOT NULL,
                reply_content TEXT NOT NULL,
                weight INTEGER DEFAULT 1,
                created_by INTEGER,
                UNIQUE(trigger_key, reply_type, reply_content)
            )
        """)
        conn.commit()
        conn.close()


def normalize_text(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def add_memory(trigger_key: str, reply_type: str, reply_content: str, user_id: int = 0, boost: int = 1):
    key = normalize_text(trigger_key)
    if not key or not reply_content:
        return

    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO replies (trigger_key, reply_type, reply_content, weight, created_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(trigger_key, reply_type, reply_content)
            DO UPDATE SET weight = weight + ?
        """, (key, reply_type, reply_content, max(1, boost), user_id, max(1, boost)))
        conn.commit()
        conn.close()


def get_replies_for_key(trigger_key: str):
    key = normalize_text(trigger_key)
    if not key:
        return []

    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        cur = conn.cursor()
        cur.execute("""
            SELECT reply_type, reply_content, weight
            FROM replies
            WHERE trigger_key = ?
        """, (key,))
        rows = cur.fetchall()
        conn.close()

    if not rows:
        return []

    weighted_pool = []
    for r_type, r_content, weight in rows:
        count = max(1, min(int(weight or 1), 10))
        weighted_pool.extend([(r_type, r_content)] * count)
    return weighted_pool


def get_reply_stats():
    with db_lock:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), COUNT(DISTINCT trigger_key) FROM replies")
        total_replies, unique_triggers = cur.fetchone()
        cur.execute("SELECT COUNT(*) FROM replies WHERE reply_type = 'sticker'")
        sticker_replies = cur.fetchone()[0]
        conn.close()
    return total_replies or 0, unique_triggers or 0, sticker_replies or 0


def send_stored_reply(chat_id: int, reply_to_id: int, reply_type: str, reply_content: str):
    if reply_type == "sticker":
        bot.send_sticker(chat_id, reply_content, reply_to_message_id=reply_to_id)
    else:
        bot.send_message(chat_id, reply_content, reply_to_message_id=reply_to_id)


# ================= BANNED WORDS & SETTINGS =================

def load_banned_words() -> list[str]:
    if not os.path.exists(WORDS_FILE):
        save_banned_words(DEFAULT_WORDS)
        return list(DEFAULT_WORDS)
    try:
        with open(WORDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return [str(w).strip().lower() for w in data if str(w).strip()]
    except Exception as e:
        print(f"Error loading {WORDS_FILE}: {e}")
    return list(DEFAULT_WORDS)


def save_banned_words(words: list[str]):
    cleaned = sorted(list({str(w).strip().lower() for w in words if str(w).strip()}))
    with open(WORDS_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, ensure_ascii=False, indent=2)


def load_settings() -> dict:
    if not os.path.exists(SETTINGS_FILE):
        save_settings(DEFAULT_SETTINGS)
        return dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                merged = dict(DEFAULT_SETTINGS)
                merged.update(data)
                return merged
    except Exception as e:
        print(f"Error loading {SETTINGS_FILE}: {e}")
    return dict(DEFAULT_SETTINGS)


def save_settings(settings: dict):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)


def increment_ban_count():
    s = load_settings()
    s["ban_count"] = int(s.get("ban_count", 0)) + 1
    save_settings(s)


def is_group_admin_user(chat_id: int, user_id: int) -> bool:
    if not user_id:
        return False
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


def is_group_admin(message) -> bool:
    if message.chat.type == "private" or not message.from_user:
        return False
    return is_group_admin_user(message.chat.id, message.from_user.id)


def is_admin_or_private(message) -> bool:
    if message.chat.type == "private":
        return True
    return is_group_admin(message)


# ================= AUTO-BAN INSPECTION =================

def has_custom_emoji(entities) -> bool:
    if not entities:
        return False
    return any(getattr(ent, "type", None) == "custom_emoji" for ent in entities)


def has_link(message) -> bool:
    text = message.text or message.caption or ""
    if URL_REGEX.search(text):
        return True

    entities = list(message.entities or []) + list(message.caption_entities or [])
    for ent in entities:
        ent_type = getattr(ent, "type", None)
        if ent_type in ("url", "text_link"):
            return True
    return False


def is_forwarded_message(message) -> bool:
    return bool(
        getattr(message, "forward_origin", None)
        or getattr(message, "forward_from", None)
        or getattr(message, "forward_from_chat", None)
        or getattr(message, "forward_sender_name", None)
    )


def extract_bio_from_chat(user_chat) -> str:
    if not user_chat:
        return ""
    bio = getattr(user_chat, "bio", None)
    if isinstance(bio, str) and bio:
        return bio

    raw = getattr(user_chat, "raw", None) or getattr(user_chat, "to_dict", lambda: {})()
    if isinstance(raw, dict) and isinstance(raw.get("bio"), str):
        return raw["bio"]

    return ""


def get_user_bio_safe(user_id: int):
    bio = ""
    bio_entities = None
    try:
        user_chat = bot.get_chat(user_id)
        bio = extract_bio_from_chat(user_chat)
        bio_entities = getattr(user_chat, "bio_entities", None)
    except Exception as e:
        print(f"[LOG] get_chat({user_id}) error: {e}")
    return bio, bio_entities


def inspect_user_matches(user, extra_entities=None, extra_text: str = ""):
    settings = load_settings()
    first_name = user.first_name or ""
    last_name = user.last_name or ""
    full_name = f"{first_name} {last_name}".strip()
    username = user.username or ""

    bio, bio_entities = get_user_bio_safe(user.id)
    banned_words = load_banned_words()

    name_lower = full_name.lower()
    username_lower = username.lower()
    bio_lower = bio.lower()
    extra_lower = (extra_text or "").lower()

    matched_name = [w for w in banned_words if w in name_lower]
    matched_username = [w for w in banned_words if w in username_lower]
    matched_bio = [w for w in banned_words if w in bio_lower]
    matched_msg = [w for w in banned_words if extra_lower and w in extra_lower]

    emoji_detected = False
    if settings.get("ban_custom_emoji", True):
        emoji_detected = (
            has_custom_emoji(getattr(user, "entities", None))
            or has_custom_emoji(bio_entities)
            or has_custom_emoji(extra_entities)
        )

    reasons = []
    if matched_name:
        reasons.append(f"Name ({', '.join(matched_name)})")
    if matched_username:
        reasons.append(f"Username ({', '.join(matched_username)})")
    if matched_bio:
        reasons.append(f"Bio ({', '.join(matched_bio)})")
    if matched_msg:
        reasons.append(f"Message ({', '.join(matched_msg)})")
    if emoji_detected:
        reasons.append("Custom/Premium Emoji")

    info = {
        "full_name": full_name or "None",
        "username": f"@{username}" if username else "None",
        "bio": bio or "None",
        "reasons": reasons,
    }
    return bool(reasons), info


def ban_user_with_report(chat, user, title_label: str, reason_summary: str, source_msg=None):
    if not user or user.id == BOT_ID:
        return False
    if is_group_admin_user(chat.id, user.id):
        return False

    chat_id = chat.id
    try:
        if source_msg:
            try:
                bot.delete_message(chat_id, source_msg.message_id)
            except Exception:
                pass

        bot.ban_chat_member(chat_id, user.id)
        increment_ban_count()

        first_name = user.first_name or ""
        last_name = user.last_name or ""
        full_name = f"{first_name} {last_name}".strip() or "None"
        username = f"@{user.username}" if user.username else "None"
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        ban_message = (
            f"<b>{telebot.util.escape(title_label)}</b>\n"
            f"---------------\n"
            f"<b>User:</b> {telebot.util.escape(full_name)}\n"
            f"<b>Username:</b> {telebot.util.escape(username)}\n"
            f"<b>User ID:</b> <code>{user.id}</code>\n"
            f"<b>Reason:</b> {telebot.util.escape(reason_summary)}\n"
            f"<b>Time:</b> {timestamp}"
        )
        bot.send_message(chat_id, ban_message, parse_mode="HTML")
        print(f"[BANNED] {user.id} in {chat_id} -> {reason_summary}")
        return True

    except Exception as e:
        error_msg = f"Failed to ban user <code>{user.id}</code>: {telebot.util.escape(str(e))}"
        print(error_msg)
        try:
            bot.send_message(chat_id, error_msg, parse_mode="HTML")
        except Exception:
            pass
        return False


def execute_ban(chat, user, title_label: str, extra_entities=None, extra_text: str = "", source_msg=None):
    settings = load_settings()
    if not settings.get("auto_ban_enabled", True):
        return False
    if not user or user.id == BOT_ID:
        return False
    if is_group_admin_user(chat.id, user.id):
        return False

    matched, info = inspect_user_matches(user, extra_entities=extra_entities, extra_text=extra_text)
    if not matched:
        return False

    reason_summary = " | ".join(info["reasons"])
    return ban_user_with_report(chat, user, title_label, reason_summary, source_msg=source_msg)


# ================= COMMANDS =================

@bot.message_handler(commands=["start", "help"])
def help_cmd(message):
    if message.chat.type != "private" and not is_group_admin(message):
        bot.reply_to(message, "Admin only in groups.")
        return

    help_text = (
        "<b>Auto-Ban + Self-Learning Auto-Reply Bot</b>\n"
        "---------------\n"
        "<b>[Auto-Ban]</b>\n"
        "- /words : List banned words\n"
        "- /addword word : Add banned word\n"
        "- /delword word : Remove banned word\n"
        "- /toggleban : Toggle auto-ban\n"
        "- /toggleemoji : Toggle custom emoji ban\n"
        "- /togglelink & /togglelinkban : Link delete/ban\n"
        "- /toggleforward & /toggleforwardban : Forward delete/ban\n"
        "- /check (reply) : Check user\n"
        "- /ban & /unban user_id : Manual ban/unban\n"
        "- /stats : Show stats\n\n"
        "<b>[Auto-Reply]</b>\n"
        "- Reply to messages/stickers to auto-learn\n"
        "- /teach trigger (reply) : Teach reply\n"
        "- /togglereply : Toggle auto-reply"
    )
    bot.reply_to(message, help_text, parse_mode="HTML")


@bot.message_handler(commands=["toggleban"])
def toggle_ban_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["auto_ban_enabled"] = not bool(s.get("auto_ban_enabled", True))
    save_settings(s)
    bot.reply_to(message, f"Auto-Ban: <b>{'ON' if s['auto_ban_enabled'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["togglereply"])
def toggle_reply_cmd(message):
    if not is_admin_or_private(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["auto_reply_enabled"] = not bool(s.get("auto_reply_enabled", True))
    save_settings(s)
    bot.reply_to(message, f"Auto-Reply: <b>{'ON' if s['auto_reply_enabled'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["toggleemoji"])
def toggle_emoji_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["ban_custom_emoji"] = not bool(s.get("ban_custom_emoji", True))
    save_settings(s)
    bot.reply_to(message, f"Custom Emoji Ban: <b>{'ON' if s['ban_custom_emoji'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["togglelink"])
def toggle_link_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["delete_links"] = not bool(s.get("delete_links", True))
    save_settings(s)
    bot.reply_to(message, f"Link Delete: <b>{'ON' if s['delete_links'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["togglelinkban"])
def toggle_link_ban_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["ban_on_links"] = not bool(s.get("ban_on_links", False))
    save_settings(s)
    bot.reply_to(message, f"Link Auto-Ban: <b>{'ON' if s['ban_on_links'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["toggleforward"])
def toggle_forward_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["delete_forwards"] = not bool(s.get("delete_forwards", True))
    save_settings(s)
    bot.reply_to(message, f"Forward Delete: <b>{'ON' if s['delete_forwards'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["toggleforwardban"])
def toggle_forward_ban_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    s = load_settings()
    s["ban_on_forwards"] = not bool(s.get("ban_on_forwards", False))
    save_settings(s)
    bot.reply_to(message, f"Forward Auto-Ban: <b>{'ON' if s['ban_on_forwards'] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["stats"])
def stats_cmd(message):
    if message.chat.type != "private" and not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return

    s = load_settings()
    words = load_banned_words()
    total_r, triggers_r, stickers_r = get_reply_stats()

    stats_text = (
        f"<b>Bot Stats & Settings</b>\n"
        f"---------------\n"
        f"- Auto-Ban: <code>{'ON' if s.get('auto_ban_enabled', True) else 'OFF'}</code>\n"
        f"- Total Banned: <code>{s.get('ban_count', 0)}</code>\n"
        f"- Banned Words: <code>{len(words)}</code>\n"
        f"- Custom Emoji Ban: <code>{'ON' if s.get('ban_custom_emoji', True) else 'OFF'}</code>\n"
        f"- Link Delete/Ban: <code>{'ON' if s.get('delete_links', True) else 'OFF'}</code> / <code>{'ON' if s.get('ban_on_links', False) else 'OFF'}</code>\n"
        f"- Forward Delete/Ban: <code>{'ON' if s.get('delete_forwards', True) else 'OFF'}</code> / <code>{'ON' if s.get('ban_on_forwards', False) else 'OFF'}</code>\n"
        f"- Auto-Reply: <code>{'ON' if s.get('auto_reply_enabled', True) else 'OFF'}</code>\n"
        f"- Learned Triggers/Replies: <code>{triggers_r}</code> / <code>{total_r}</code> (Stickers: <code>{stickers_r}</code>)"
    )
    bot.reply_to(message, stats_text, parse_mode="HTML")


@bot.message_handler(commands=["addword"])
def add_word_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(message, "Usage: /addword frozen")
        return
    new_word = parts[1].strip().lower()
    words = load_banned_words()
    if new_word in words:
        bot.reply_to(message, f"Already exists: <code>{telebot.util.escape(new_word)}</code>", parse_mode="HTML")
        return
    words.append(new_word)
    save_banned_words(words)
    bot.reply_to(message, f"Added: <b>{telebot.util.escape(new_word)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["delword"])
def del_word_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(message, "Usage: /delword frozen")
        return
    target = parts[1].strip().lower()
    words = load_banned_words()
    if target not in words:
        bot.reply_to(message, f"Not found: <code>{telebot.util.escape(target)}</code>", parse_mode="HTML")
        return
    words.remove(target)
    save_banned_words(words)
    bot.reply_to(message, f"Removed: <b>{telebot.util.escape(target)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["words"])
def list_words_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    words = load_banned_words()
    if not words:
        bot.reply_to(message, "No banned words configured.")
        return
    formatted = "\n".join(f"- <code>{telebot.util.escape(w)}</code>" for w in words)
    msg_text = f"<b>Banned Words ({len(words)}):</b>\n{formatted}"
    bot.reply_to(message, msg_text, parse_mode="HTML")


@bot.message_handler(commands=["check"])
def check_user_cmd(message):
    if not is_group_admin(message):
        bot.reply_to(message, "Admin only.")
        return
    if not message.reply_to_message or not message.reply_to_message.from_user:
        bot.reply_to(message, "Reply to a user's message and use /check")
        return
    target_user = message.reply_to_message.from_user
    matched, info = inspect_user_matches(target_user)
    status_text = f"MATCH ({', '.join(info['reasons'])})" if matched else "CLEAN"
    reply_text = (
        f"<b>User Check Result</b>\n"
        f"---------------\n"
        f"<b>Name:</b> {telebot.util.escape(info['full_name'])}\n"
        f"<b>Username:</b> {telebot.util.escape(info['username'])}\n"
        f"<b>User ID:</b> <code>{target_user.id}</code>\n"
        f"<b>Bio:</b> {telebot.util.escape(info['bio'])}\n"
        f"<b>Status:</b> {telebot.u

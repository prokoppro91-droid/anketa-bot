# -*- coding: utf-8 -*-
"""
Бот-анкета для клієнтів косметолога.

Сценарій:
  1. Людина переходить за посиланням з Instagram → потрапляє в бота.
  2. Бот по черзі ставить питання (кнопки з варіантами + місце для своєї відповіді, фото).
  3. Формує анкету одним текстом і перепитує клієнта, чи все вірно.
  4. Після підтвердження надсилає анкету адміністратору(-ам) у Telegram.

Можливості:
  • кнопки дій під анкетою (написати клієнту / записати / передзвонити);
  • виправлення однієї відповіді на етапі підтвердження;
  • нагадування, якщо клієнт кинув анкету на півдорозі;
  • кілька адміністраторів + /stats;
  • збір відгуку через N днів після анкети (з фото результату).

Запуск:   python bot.py
Змінні оточення: BOT_TOKEN, ADMIN_CHAT_IDS (або ADMIN_CHAT_ID),
                 FEEDBACK_DAYS (за замовч. 10), REMIND_MINUTES (за замовч. 60)
"""

import os
import re
import sys
import json
import time
import html
import base64
import asyncio
import logging
import urllib.request
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from telegram import (
    Update,
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

import store
import analyze
from questions import (
    QUESTIONS,
    GREETING,
    START_BUTTON,
    CONFIRM_INTRO,
    CONFIRM_YES,
    CONFIRM_REDO,
    DONE_CLIENT,
    MULTI_DONE_BUTTON,
    CONTACT_BUTTON,
)

# ── Налаштування з оточення ─────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()


def _parse_ids(s):
    return [int(x) for x in re.split(r"[ ,;]+", (s or "").strip())
            if x.strip().lstrip("-").isdigit()]


ADMIN_IDS = _parse_ids(os.environ.get("ADMIN_CHAT_IDS")) or _parse_ids(os.environ.get("ADMIN_CHAT_ID"))
# Кому дозволено надсилати фото боту для AI-аналізу (за замовч. — ті ж адміни)
ANALYST_IDS = _parse_ids(os.environ.get("ANALYST_CHAT_IDS")) or ADMIN_IDS
FEEDBACK_DELAY = float(os.environ.get("FEEDBACK_DAYS", "10")) * 86400
REMIND_AFTER = float(os.environ.get("REMIND_MINUTES", "60")) * 60

# Google Sheets (через Apps Script web app) — кожна анкета лягає рядком у таблицю
SHEETS_URL = os.environ.get("SHEETS_WEBHOOK_URL", "").strip()
SHEETS_SECRET = os.environ.get("SHEETS_SECRET", "").strip()

# ── Веб-анкета (/web-anketa) ────────────────────────────────────────────────
# 19.09 сайт переїхав на al-cosmetology.github.io; стара адреса лишилась як
# переадресація. Тримаємо обидві: поки стару не вимкнено, звідти теж можуть
# прийти заявки. Саме через застряглу тут стару адресу форма мовчала б навіть
# після викочування — CORS відхиляв би запити з нового домену (знайдено 10.10).
WEB_ANKETA_ORIGINS = (
    "https://al-cosmetology.github.io",
    "https://prokoppro91-droid.github.io",
)
_LOCAL_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")

MAX_BODY_BYTES = 7 * 1024 * 1024      # ліміт усього тіла запиту
MAX_PHOTO_BYTES = 5 * 1024 * 1024     # ліміт декодованого фото
MAX_STR_LEN = 1000                    # ліміт довжини одного значення
MAX_LIST_ITEMS = 15                   # ліміт елементів списку-відповіді
_VALID_ANSWER_KEYS = {q["key"] for q in QUESTIONS}
_PHONE_RE = re.compile(r"^\+?\d{10,13}$")

RATE_LIMIT_WINDOW = 600               # 10 хв
RATE_LIMIT_MAX = 5                    # запитів з одного IP за вікно
# Стеля сумарного навантаження за вікно. Це запобіжник проти розподіленого
# напливу, а не звичайне обмеження: у кабінету одного косметолога 200 анкет
# за 10 хвилин не буває ніколи. Навмисно високо — будь-яка ГЛОБАЛЬНА стеля,
# поки вона діє, закриває форму для всіх, тож чим менше шансів зачепити
# справжніх клієнтів, тим краще. Було 60 — надто низько: дванадцяти адрес
# вистачало, щоб покласти запис для всіх на десять хвилин.
RATE_LIMIT_GLOBAL_MAX = 200
_rate_limit_hits: dict[str, list] = {}
_global_limit_logged_at = 0.0

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("anketa-bot")

# ── Стани розмови ───────────────────────────────────────────────────────────
ASKING, CONFIRM = range(2)

# ── Додаткові тексти UI ─────────────────────────────────────────────────────
EDIT_BUTTON = "✏️ Виправити один пункт"
EDIT_PROMPT = "Який пункт виправити? 👇"
EDIT_BACK = "⬅️ Назад до анкети"
REMIND_TEXT = ("Ви не завершили анкету 🌸 Давайте продовжимо — це займе хвилинку 💆‍♀️\n"
               "Натисніть /start, щоб почати заново.")
FEEDBACK_TEXT = ("Вітаю! 🌸 Минув час після візиту до Анни 💆‍♀️\n"
                 "Як ваші враження від процедури? Поділіться, будь ласка, відгуком 💬\n"
                 "За бажанням — надішліть фото результату 📸 (зі згодою на публікацію). "
                 "Нам це дуже важливо! 💖")
FEEDBACK_THANKS = "Дякуємо за ваш відгук! 💖🌸 Анні буде дуже приємно."


# ── Доступ до user_data (гарантовано dict у наших хендлерах) ─────────────────
def _ud(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    """PTB типізує context.user_data як Optional; у хендлерах розмови воно
    завжди присутнє. Повертає той самий dict (мутації зберігаються)."""
    ud = context.user_data
    assert ud is not None
    return ud


# ── Веб-анкета: CORS, rate-limit, валідація ──────────────────────────────────
def _origin_allowed(origin):
    return bool(origin) and (origin in WEB_ANKETA_ORIGINS or bool(_LOCAL_ORIGIN_RE.match(origin)))


def _cors_headers(origin):
    if not _origin_allowed(origin):
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }


def _client_ip(request):
    """IP клієнта з X-Forwarded-For.

    Беремо ОСТАННЮ ланку, а не першу. Заголовок дописує кожен проксі з
    кінця, тож усе, що лівіше, надсилає сам клієнт і може вигадати. Перша
    ланка дозволяла обійти обмеження частоти повністю: досить міняти
    X-Forwarded-For на кожному запиті.
    """
    xff = request.headers.get("x-forwarded-for", "")
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1]
    return request.client.host if request.client else "unknown"


def _rate_limited(ip):
    """True, якщо вичерпано ліміт — для цього IP або загальний.

    Загальний ліміт — запобіжник на випадок, якщо спосіб підміни IP усе-таки
    знайдеться: він обмежує сумарну роботу (надсилання в Telegram, AI-аналіз,
    запис у Sheets). Його мінус треба знати: поки він діє, форма закрита для
    ВСІХ, тож стеля навмисно висока — щоб спрацьовувала лише на явному напливі.

    Заблокований запит НЕ потрапляє в лічильники, інакше напад сам себе
    подовжував би нескінченно; вікно ковзне, тож доступ повертається сам.

    Заразом чистимо словник — інакше він ріс би на кожен новий ключ і сам
    став би способом вичерпати памʼять.
    """
    now = time.time()
    for key in [k for k, v in _rate_limit_hits.items()
                if not v or now - v[-1] >= RATE_LIMIT_WINDOW]:
        _rate_limit_hits.pop(key, None)

    total = sum(len(v) for v in _rate_limit_hits.values())
    if total >= RATE_LIMIT_GLOBAL_MAX:
        # Пишемо не частіше ніж раз на вікно: під напливом кожен запит давав
        # окремий рядок, і логи заливало сотнями однакових попереджень.
        global _global_limit_logged_at
        if now - _global_limit_logged_at >= RATE_LIMIT_WINDOW:
            _global_limit_logged_at = now
            log.warning("web-anketa: вичерпано загальну стелю %s запитів за %s с — "
                        "форма тимчасово закрита для всіх",
                        RATE_LIMIT_GLOBAL_MAX, RATE_LIMIT_WINDOW)
        return True

    hits = [t for t in _rate_limit_hits.get(ip, []) if now - t < RATE_LIMIT_WINDOW]
    if len(hits) >= RATE_LIMIT_MAX:
        _rate_limit_hits[ip] = hits
        return True
    hits.append(now)
    _rate_limit_hits[ip] = hits
    return False


def _valid_str(s):
    return isinstance(s, str) and len(s) <= MAX_STR_LEN


def _validate_answers(raw_answers):
    """Перевіряє словник відповідей: лише відомі ключі, рядок або список рядків."""
    if not isinstance(raw_answers, dict):
        return None, "Некоректний формат анкети"
    cleaned = {}
    for key, val in raw_answers.items():
        if key not in _VALID_ANSWER_KEYS:
            return None, f"Невідоме поле анкети: {key}"
        if isinstance(val, list):
            if len(val) > MAX_LIST_ITEMS or not all(_valid_str(v) for v in val):
                return None, f"Некоректне значення поля «{key}»"
        elif not _valid_str(val):
            return None, f"Некоректне значення поля «{key}»"
        cleaned[key] = val
    return cleaned, None


def _validate_phone(raw):
    if not isinstance(raw, str):
        return None
    digits = re.sub(r"[\s()\-]", "", raw)
    return digits if _PHONE_RE.match(digits) else None


def _validate_photo_b64(b64_str):
    """Повертає (bytes, None) або (None, текст помилки)."""
    if b64_str.strip().lower().startswith("data:") and "," in b64_str:
        b64_str = b64_str.split(",", 1)[1]
    try:
        img = base64.b64decode(b64_str, validate=False)
    except Exception:
        return None, "Не вдалося розпізнати фото (base64)"
    if len(img) > MAX_PHOTO_BYTES:
        return None, "Фото завелике (макс. 5 МБ)"
    if img.startswith(b"\xff\xd8\xff") or img.startswith(b"\x89PNG\r\n\x1a\n"):
        return img, None
    if img[:4] == b"RIFF" and img[8:12] == b"WEBP":
        return img, None
    return None, "Непідтримуваний формат фото (потрібен JPEG/PNG/WEBP)"


def _validate_web_payload(payload):
    """Повертає (ok, error, cleaned) — cleaned = {"answers": ..., "photo_bytes": ...}."""
    if not isinstance(payload, dict):
        return False, "Некоректний запит", {}
    if payload.get("consent") is not True:
        return False, "Потрібна згода на обробку даних", {}
    answers, err = _validate_answers(payload.get("answers"))
    if err:
        return False, err, {}
    name = answers.get("name")
    if not isinstance(name, str) or not name.strip():
        return False, "Не вказано ім'я", {}
    phone = _validate_phone(answers.get("phone"))
    if not phone:
        return False, "Некоректний номер телефону", {}
    answers["phone"] = phone
    photo_bytes = None
    photo_raw = payload.get("photo")
    if photo_raw and not isinstance(photo_raw, str):
        return False, "Некоректний формат фото", {}
    if photo_raw:
        photo_bytes, perr = _validate_photo_b64(photo_raw)
        if perr:
            return False, perr, {}
    return True, "", {"answers": answers, "photo_bytes": photo_bytes}


# ── Клавіатури / питання ─────────────────────────────────────────────────────
def _build_keyboard(q, selected=None):
    qtype = q["type"]

    if qtype == "choice":
        rows = [[InlineKeyboardButton(opt, callback_data=f"c:{i}")]
                for i, opt in enumerate(q["options"])]
        return InlineKeyboardMarkup(rows)

    if qtype == "multichoice":
        selected = selected or set()
        rows = []
        for i, opt in enumerate(q["options"]):
            mark = "☑️ " if i in selected else "⬜ "
            rows.append([InlineKeyboardButton(mark + opt, callback_data=f"m:{i}")])
        rows.append([InlineKeyboardButton(MULTI_DONE_BUTTON, callback_data="mdone")])
        return InlineKeyboardMarkup(rows)

    if qtype == "contact":
        kb = [[KeyboardButton(CONTACT_BUTTON, request_contact=True)]]
        return ReplyKeyboardMarkup(kb, resize_keyboard=True, one_time_keyboard=True)

    if qtype == "photo":
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("⏭️ Пропустити (надішлю пізніше)", callback_data="photoskip")]]
        )

    return ReplyKeyboardRemove()


def _question_text(context, idx):
    q = QUESTIONS[idx]
    num = len(_ud(context).get("answers", {})) + 1
    head = f"❓ Питання {num}\n\n{q['text']}"
    if q["type"] in ("choice", "multichoice") and q.get("allow_custom"):
        head += "\n\n✍️ Або напишіть свій варіант повідомленням."
    return head


def _should_ask(context, q):
    """Чи показувати питання (розгалуження): True, якщо немає умови ask_if
    або умова виконана попередньою відповіддю."""
    cond = q.get("ask_if")
    if not cond:
        return True
    ans = _ud(context).get("answers", {}).get(cond["key"], "")
    if "equals" in cond:
        return ans == cond["equals"]
    if "contains" in cond:
        return cond["contains"] in ans
    return True


async def _send_question(context, chat_id):
    idx = _ud(context)["idx"]
    q = QUESTIONS[idx]
    _ud(context)["multi"] = set()
    _schedule_reminder(context, chat_id)
    await context.bot.send_message(
        chat_id=chat_id,
        text=_question_text(context, idx),
        reply_markup=_build_keyboard(q),
    )


def _record(context, value):
    idx = _ud(context)["idx"]
    q = QUESTIONS[idx]
    _ud(context)["answers"][q["key"]] = value
    if q["type"] == "contact":
        _ud(context)["phone"] = value


async def _advance(context, chat_id):
    # режим редагування одного пункту → одразу назад до підсумку
    if _ud(context).pop("editing", False):
        return await _show_summary(context, chat_id)
    idx = _ud(context)["idx"] + 1
    # пропустити неактуальні питання (розгалуження ask_if)
    while idx < len(QUESTIONS) and not _should_ask(context, QUESTIONS[idx]):
        idx += 1
    _ud(context)["idx"] = idx
    if idx < len(QUESTIONS):
        await _send_question(context, chat_id)
        return ASKING
    return await _show_summary(context, chat_id)


# ── Підсумок / підтвердження ──────────────────────────────────────────────────
def _fmt_val(v):
    """Список (з веб-анкети) → рядок через кому; решта — як є."""
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return str(v)


def _summary_lines_from_answers(answers):
    lines = []
    for q in QUESTIONS:
        if q["key"] not in answers:
            continue  # пропущене (розгалуження) — не показуємо
        lines.append(f"<b>{html.escape(q['label'])}:</b> {html.escape(_fmt_val(answers[q['key']]))}")
    return lines


def _summary_lines(context):
    return _summary_lines_from_answers(_ud(context)["answers"])


def _confirm_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(CONFIRM_YES, callback_data="ok")],
        [InlineKeyboardButton(EDIT_BUTTON, callback_data="edit")],
        [InlineKeyboardButton(CONFIRM_REDO, callback_data="redo")],
    ])


def _edit_list_keyboard(context):
    answers = _ud(context).get("answers", {})
    rows = [[InlineKeyboardButton(f"{q['label']}", callback_data=f"edf:{i}")]
            for i, q in enumerate(QUESTIONS) if q["key"] in answers]
    rows.append([InlineKeyboardButton(EDIT_BACK, callback_data="editback")])
    return InlineKeyboardMarkup(rows)


async def _show_summary(context, chat_id):
    text = CONFIRM_INTRO + "\n\n" + "\n".join(_summary_lines(context))
    await context.bot.send_message(chat_id=chat_id, text=text,
                                   reply_markup=_confirm_keyboard(),
                                   parse_mode=ParseMode.HTML)
    return CONFIRM


# ── Нагадування про незавершену анкету ────────────────────────────────────────
def _schedule_reminder(context, chat_id):
    jq = getattr(context, "job_queue", None)
    if not jq:
        return
    for j in jq.get_jobs_by_name(f"r{chat_id}"):
        j.schedule_removal()
    jq.run_once(_reminder_job, REMIND_AFTER, chat_id=chat_id, name=f"r{chat_id}")


def _remove_reminder(context, chat_id):
    jq = getattr(context, "job_queue", None)
    if not jq:
        return
    for j in jq.get_jobs_by_name(f"r{chat_id}"):
        j.schedule_removal()


async def _reminder_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    if job is None or job.chat_id is None:
        return
    await context.bot.send_message(job.chat_id, REMIND_TEXT)


# ── Хендлери розмови ──────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if msg is None or user is None or chat is None:
        return ASKING
    _ud(context).clear()
    log.info("START chat_id=%s name=%s username=%s", chat.id,
             user.full_name, user.username)
    _ud(context)["source"] = context.args[0] if context.args else "напряму"
    kb = ReplyKeyboardMarkup([[KeyboardButton(START_BUTTON)]],
                             resize_keyboard=True, one_time_keyboard=True)
    await msg.reply_text(GREETING, reply_markup=kb)
    _ud(context)["awaiting_start"] = True
    return ASKING


async def begin_survey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if msg is None or chat is None:
        return ASKING
    _ud(context)["idx"] = 0
    _ud(context)["answers"] = {}
    _ud(context)["multi"] = set()
    _ud(context).pop("awaiting_start", None)
    await msg.reply_text("Поїхали! 🚀💖", reply_markup=ReplyKeyboardRemove())
    await _send_question(context, chat.id)
    return ASKING


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if msg is None or chat is None:
        return ASKING
    chat_id = chat.id
    text = (msg.text or "").strip()

    if _ud(context).get("awaiting_start"):
        return await begin_survey(update, context)

    if "idx" not in _ud(context):
        await msg.reply_text("Напишіть /start, щоб почати анкету 🙂")
        return ASKING

    idx = _ud(context)["idx"]
    q = QUESTIONS[idx]
    qtype = q["type"]

    if qtype == "text":
        _record(context, text)
        return await _advance(context, chat_id)

    if qtype == "contact":
        _record(context, text)
        await msg.reply_text("Дякую 👍", reply_markup=ReplyKeyboardRemove())
        return await _advance(context, chat_id)

    if qtype == "photo":
        await msg.reply_text(
            "Надішліть, будь ласка, саме фото 📷 або натисніть «Пропустити» 👇")
        return ASKING

    if qtype in ("choice", "multichoice") and q.get("allow_custom"):
        _record(context, text)
        return await _advance(context, chat_id)

    await msg.reply_text("Будь ласка, скористайтеся кнопками вище 👆")
    return ASKING


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if msg is None or chat is None:
        return ASKING
    if "idx" not in _ud(context):
        return ASKING
    idx = _ud(context)["idx"]
    q = QUESTIONS[idx]
    if q["type"] != "photo":
        await msg.reply_text("Дякую! Спершу дайте відповідь на поточне питання 🙂")
        return ASKING
    sizes = msg.photo
    _ud(context)["photo_file_id"] = sizes[-1].file_id           # повне — Анні в Telegram
    small = next((s for s in reversed(sizes) if (s.width or 0) <= 800), sizes[0])
    _ud(context)["photo_sheet_id"] = small.file_id              # зменшене — для таблиці
    _record(context, "📷 Фото надіслано")
    await msg.reply_text("Дякую за фото! 📷✨")
    return await _advance(context, chat.id)


async def on_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if msg is None or chat is None or msg.contact is None:
        return ASKING
    if "idx" not in _ud(context):
        return ASKING
    _record(context, msg.contact.phone_number)
    await msg.reply_text("Дякую 👍", reply_markup=ReplyKeyboardRemove())
    return await _advance(context, chat.id)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or query.message is None:
        return ASKING
    await query.answer()
    chat_id = query.message.chat.id

    if "idx" not in _ud(context):
        await query.edit_message_text("Сесію скинуто. Напишіть /start 🙂")
        return ASKING

    idx = _ud(context)["idx"]
    q = QUESTIONS[idx]
    data = query.data or ""

    if data == "photoskip" and q["type"] == "photo":
        _record(context, "— (клієнт надішле фото пізніше)")
        await query.edit_message_text(f"{_question_text(context, idx)}\n\n➡️ Пропущено (надішле пізніше)")
        return await _advance(context, chat_id)

    if data.startswith("c:") and q["type"] == "choice":
        opt = q["options"][int(data[2:])]
        _record(context, opt)
        await query.edit_message_text(f"{_question_text(context, idx)}\n\n➡️ {opt}")
        return await _advance(context, chat_id)

    if data.startswith("m:") and q["type"] == "multichoice":
        i = int(data[2:])
        sel = _ud(context).setdefault("multi", set())
        sel.symmetric_difference_update({i})
        kb = _build_keyboard(q, sel)
        assert isinstance(kb, InlineKeyboardMarkup)
        await query.edit_message_reply_markup(reply_markup=kb)
        return ASKING

    if data == "mdone" and q["type"] == "multichoice":
        sel = _ud(context).get("multi", set())
        if not sel:
            await query.answer("Оберіть хоча б один варіант або напишіть свій 🙂", show_alert=True)
            return ASKING
        chosen = ", ".join(q["options"][i] for i in sorted(sel))
        _record(context, chosen)
        await query.edit_message_text(f"{_question_text(context, idx)}\n\n➡️ {chosen}")
        return await _advance(context, chat_id)

    return ASKING


async def on_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or query.message is None:
        return CONFIRM
    await query.answer()
    data = query.data or ""
    chat_id = query.message.chat.id

    if data == "redo":
        await query.edit_message_text("Гаразд, починаємо спочатку 🔄")
        _ud(context)["idx"] = 0
        _ud(context)["answers"] = {}
        _ud(context)["multi"] = set()
        _ud(context).pop("photo_file_id", None)
        await _send_question(context, chat_id)
        return ASKING

    if data == "edit":
        await query.edit_message_text(EDIT_PROMPT, reply_markup=_edit_list_keyboard(context))
        return CONFIRM

    if data == "editback":
        text = CONFIRM_INTRO + "\n\n" + "\n".join(_summary_lines(context))
        await query.edit_message_text(text, reply_markup=_confirm_keyboard(),
                                      parse_mode=ParseMode.HTML)
        return CONFIRM

    if data.startswith("edf:"):
        _ud(context)["idx"] = int(data[4:])
        _ud(context)["editing"] = True
        await query.edit_message_text("Гаразд, виправимо цей пункт 👇")
        await _send_question(context, chat_id)
        return ASKING

    if data == "ok":
        _remove_reminder(context, chat_id)
        await _send_to_admins(update, context)
        await query.edit_message_text(DONE_CLIENT)
        await _send_ai_analysis(update, context)
        _store_anketa(update, context)
        await _save_to_sheets(update, context)
        _ud(context).clear()
        return ConversationHandler.END

    return CONFIRM


# ── Надсилання анкети адміністраторам ─────────────────────────────────────────
def _admin_keyboard(user):
    if user.username:
        write_url = f"https://t.me/{user.username}"
    else:
        write_url = f"tg://user?id={user.id}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ Написати клієнту", url=write_url)],
        [InlineKeyboardButton("✅ Записати", callback_data=f"adm:book:{user.id}"),
         InlineKeyboardButton("⏳ Передзвонити", callback_data=f"adm:call:{user.id}")],
    ])


def _admin_keyboard_web():
    """Без «Написати клієнту» — для веб-анкети немає user.id/username Telegram."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Записати", callback_data="adm:book:0"),
         InlineKeyboardButton("⏳ Передзвонити", callback_data="adm:call:0")],
    ])


async def _send_to_admins_core(bot, answers, phone, contact_line, kb,
                                photo_file_id=None, photo_bytes=None):
    header = (
        "🆕 <b>НОВА АНКЕТА КЛІЄНТА</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📱 <b>Телефон:</b> {html.escape(str(phone))}\n"
        f"{contact_line}"
        "━━━━━━━━━━━━━━━━━━━━\n"
    )
    text = header + "\n".join(_summary_lines_from_answers(answers))
    if not ADMIN_IDS:
        log.warning("⚠️ ADMIN_IDS порожній — нікому надсилати анкету!")
        return
    caption = f"📷 Фото обличчя — {html.escape(_fmt_val(answers.get('name', 'клієнт')))}"
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, parse_mode=ParseMode.HTML,
                                   reply_markup=kb, disable_web_page_preview=True)
            if photo_file_id:
                await bot.send_photo(aid, photo_file_id, caption=caption)
            elif photo_bytes:
                await bot.send_photo(aid, photo_bytes, caption=caption)
        except Exception as e:
            log.warning("Не вдалося надіслати анкету адміну %s: %s", aid, e)


async def _send_to_admins(update, context):
    user = update.effective_user
    answers = _ud(context)["answers"]
    phone = _ud(context).get("phone", answers.get("phone", "—"))
    username = f"@{user.username}" if user.username else "немає username"
    tg_name = html.escape(user.full_name or "—")
    contact_line = f"👤 <b>Telegram:</b> {tg_name} ({html.escape(username)})\n"
    photo_id = _ud(context).get("photo_file_id")

    await _send_to_admins_core(context.bot, answers, phone, contact_line,
                               _admin_keyboard(user), photo_file_id=photo_id)
    log.info("Анкету надіслано адмінам %s (від user_id=%s)", ADMIN_IDS, user.id)


def _split_message(text, limit=3900):
    """Ділить текст на частини ≤ limit символів за межами рядків
    (тіло AI-аналізу екрановане, тегів усередині немає — розрив безпечний)."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # дуже довгий рядок без переносів
            if cur:
                parts.append(cur); cur = ""
            parts.append(line[:limit]); line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur); cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    return parts or [text]


def _answers_plain_from(answers):
    return "\n".join(f"{q['label']}: {_fmt_val(answers.get(q['key'], '—'))}" for q in QUESTIONS)


def _answers_plain(context):
    return _answers_plain_from(_ud(context)["answers"])


async def _send_ai_analysis(update, context):
    """Формує AI-чернетку аналізу (з фото, якщо є) і надсилає адмінам."""
    if not ADMIN_IDS:
        return
    answers_text = _answers_plain(context)

    image_bytes = None
    photo_id = _ud(context).get("photo_file_id")
    if photo_id:
        try:
            f = await context.bot.get_file(photo_id)
            image_bytes = bytes(await f.download_as_bytearray())
        except Exception as e:
            log.warning("Не вдалося завантажити фото для AI: %s", e)

    analysis = await analyze.build_analysis(answers_text, image_bytes=image_bytes)
    if not analysis:
        return  # ключа немає або помилка — мовчки пропускаємо

    name = _ud(context)["answers"].get("name", "клієнт")
    text = (f"🤖 <b>AI-аналіз (чернетка для Анни)</b>\nКлієнт: {html.escape(str(name))}\n"
            "━━━━━━━━━━━━━━━━━━━━\n" + html.escape(analysis))
    # Telegram обмежує повідомлення 4096 символами — ріжемо на частини
    chunks = _split_message(text, 3900)
    for aid in ADMIN_IDS:
        for ch in chunks:
            try:
                await context.bot.send_message(aid, ch, parse_mode=ParseMode.HTML,
                                               disable_web_page_preview=True)
            except Exception as e:
                log.warning("Не вдалося надіслати AI-аналіз адміну %s: %s", aid, e)
    log.info("AI-аналіз надіслано адмінам (%d част.)", len(chunks))


async def _save_to_sheets_core(bot, answers, source, username_label, telegram_id_label,
                                photo_file_id=None, photo_b64=None):
    """Надсилає анкету рядком у Google Sheets (через Apps Script). Тихо пропускає, якщо не налаштовано."""
    if not SHEETS_URL:
        return
    headers = (["Дата"] + [q["label"] for q in QUESTIONS]
               + ["Джерело", "Username", "Telegram ID", "🔍 Велике фото"])
    row = ([time.strftime("%Y-%m-%d %H:%M")]
           + [_fmt_val(answers.get(q["key"], "")) for q in QUESTIONS]
           + [source, username_label, telegram_id_label, ""])
    data = {"secret": SHEETS_SECRET, "headers": headers, "row": row}
    # фото обличчя — мініатюра в комірці + посилання «відкрити на весь екран»
    if photo_file_id and bot is not None:
        try:
            f = await bot.get_file(photo_file_id)
            img = bytes(await f.download_as_bytearray())
            photo_b64 = base64.standard_b64encode(img).decode("ascii")
        except Exception as e:
            log.warning("Sheets: фото не додано: %s", e)
            photo_b64 = None
    if photo_b64:
        data["photo"] = photo_b64
        data["photoCol"] = headers.index("Фото обличчя")
        data["linkCol"] = headers.index("🔍 Велике фото")
    payload = json.dumps(data).encode("utf-8")

    def _post():
        req = urllib.request.Request(SHEETS_URL, data=payload,
                                     headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=45).read().decode()[:50]

    try:
        res = await asyncio.to_thread(_post)
        log.info("Анкету збережено в Google Sheets: %s", res)
    except Exception as e:
        log.warning("Не вдалося зберегти в Google Sheets: %s", e)


async def _save_to_sheets(update, context):
    answers = _ud(context).get("answers", {})
    user = update.effective_user
    photo_id = _ud(context).get("photo_sheet_id") or _ud(context).get("photo_file_id")
    await _save_to_sheets_core(
        context.bot, answers, _ud(context).get("source", "напряму"),
        ("@" + user.username) if user.username else "", str(user.id),
        photo_file_id=photo_id)


def _store_anketa(update, context):
    user = update.effective_user
    name = _ud(context)["answers"].get("name", "—")
    source = _ud(context).get("source", "напряму")
    try:
        store.add_anketa(user.id, name, user.username, source, FEEDBACK_DELAY,
                         answers_text=_answers_plain(context))
    except Exception as e:
        log.warning("Не вдалося зберегти анкету у store: %s", e)


# ── Кнопки дій адміна під анкетою ─────────────────────────────────────────────
async def on_admin_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or not isinstance(query.message, Message):
        return
    await query.answer()
    try:
        _, action, _uid = (query.data or "").split(":")
    except ValueError:
        return
    status = {"book": "✅ Записаний", "call": "⏳ Передзвонити"}.get(action, "")
    who = html.escape((update.effective_user.full_name if update.effective_user else None) or "адмін")
    stamp = time.strftime("%d.%m %H:%M")

    base = query.message.text_html or query.message.text or ""
    marker = "\n\n📌 "
    if marker in base:
        base = base[:base.index(marker)]
    new_text = f"{base}{marker}<b>{status}</b> · {who} · {stamp}"
    try:
        await query.edit_message_text(new_text, parse_mode=ParseMode.HTML,
                                      reply_markup=query.message.reply_markup,
                                      disable_web_page_preview=True)
    except Exception as e:
        log.warning("admin action edit fail: %s", e)


# ── Відгуки через N днів ──────────────────────────────────────────────────────
async def feedback_checker(context: ContextTypes.DEFAULT_TYPE):
    now = time.time()
    for entry in store.due_feedback(now):
        try:
            await context.bot.send_message(entry["uid"], FEEDBACK_TEXT)
            store.mark_feedback_sent(entry["uid"], entry["due"])
            log.info("Надіслано запит відгуку клієнту %s", entry["uid"])
        except Exception as e:
            log.warning("Не вдалося надіслати запит відгуку %s: %s", entry["uid"], e)


async def _push_analysis_to_admins(bot, client_label, answers_text, image_bytes):
    """Будує AI-аналіз (фото + контекст анкети) і шле адмінам частинами."""
    analysis = await analyze.build_analysis(
        answers_text or "Аналіз лише за фото (анкета недоступна). Оціни стан шкіри за зображенням.",
        image_bytes=image_bytes)
    if not analysis:
        return False
    head = (f"🤖 <b>AI-аналіз за фото</b>\nКлієнт: {html.escape(str(client_label))}\n"
            "━━━━━━━━━━━━━━━━━━━━\n")
    for aid in ADMIN_IDS:
        for ch in _split_message(head + html.escape(analysis), 3900):
            try:
                await bot.send_message(aid, ch, parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True)
            except Exception as e:
                log.warning("AI-аналіз адміну %s не надіслано: %s", aid, e)
    return True


async def _process_web_anketa(bot, answers, photo_bytes):
    """Фонова обробка анкети із застосунку: адміни, Google Sheets, AI-аналіз.
    Під WEB_TEST=1 нічого не шле — лише логує (для локального тесту без реального бота)."""
    if os.environ.get("WEB_TEST"):
        log.info("[WEB_TEST] web-anketa отримана: %s | фото: %s байт",
                 {k: _fmt_val(v) for k, v in answers.items()},
                 len(photo_bytes) if photo_bytes else 0)
        return

    name = answers.get("name", "клієнт")
    try:
        await _send_to_admins_core(bot, answers, answers.get("phone", "—"),
                                   "📱 <b>З застосунку</b>\n", _admin_keyboard_web(),
                                   photo_bytes=photo_bytes)
        log.info("Анкету (застосунок) надіслано адмінам %s", ADMIN_IDS)
    except Exception as e:
        log.warning("web-anketa: не вдалося надіслати анкету адмінам: %s", e)

    try:
        await _push_analysis_to_admins(bot, name, _answers_plain_from(answers), photo_bytes)
    except Exception as e:
        log.warning("web-anketa: AI-аналіз не вдався: %s", e)

    try:
        photo_b64 = base64.standard_b64encode(photo_bytes).decode("ascii") if photo_bytes else None
        await _save_to_sheets_core(None, answers, "застосунок", "", "", photo_b64=photo_b64)
    except Exception as e:
        log.warning("web-anketa: не вдалося зберегти в Google Sheets: %s", e)


async def on_free_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Повідомлення поза анкетою: фото від аналітика → AI-аналіз;
    відгук від клієнта → пересилаємо адмінам; інше → підказка."""
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if msg is None or user is None or chat is None:
        return

    # Аналітик (Анна/власник) надіслав фото → AI-аналіз цього фото
    if msg.photo and user.id in ANALYST_IDS:
        await msg.reply_text("🔎 Аналізую фото… (кілька секунд)")
        try:
            f = await context.bot.get_file(msg.photo[-1].file_id)
            img = bytes(await f.download_as_bytearray())
        except Exception as e:
            log.warning("Аналітик: не вдалося завантажити фото: %s", e)
            await msg.reply_text("😕 Не вдалося завантажити фото. Спробуйте ще раз.")
            return
        ctx_text = (msg.caption or "").strip() or \
            "Аналіз лише за фото (анкета недоступна). Оціни стан шкіри за зображенням."
        analysis = await analyze.build_analysis(ctx_text, image_bytes=img)
        if not analysis:
            await msg.reply_text("AI зараз недоступний — спробуйте трохи пізніше.")
            return
        head = "🤖 <b>AI-аналіз за фото</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        for ch in _split_message(head + html.escape(analysis), 3900):
            await msg.reply_text(ch, parse_mode=ParseMode.HTML,
                                 disable_web_page_preview=True)
        return
    if store.is_awaiting_feedback(user.id):
        username = f"@{user.username}" if user.username else "немає username"
        head = (f"💬 <b>ВІДГУК від клієнта</b>\n"
                f"👤 {html.escape(user.full_name or '—')} ({html.escape(username)})")
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_message(aid, head, parse_mode=ParseMode.HTML)
                await context.bot.copy_message(aid, chat.id, msg.message_id)
            except Exception as e:
                log.warning("Не вдалося переслати відгук адміну %s: %s", aid, e)
        store.clear_awaiting(user.id)
        await msg.reply_text(FEEDBACK_THANKS)
    elif msg.photo:
        # Клієнт надіслав фото ПІСЛЯ анкети (напр. тиснув «надішлю пізніше»)
        await msg.reply_text("Дякую! Передаю фото Анні… 📷")
        rec = store.last_anketa(user.id)
        name = (rec or {}).get("name") or user.full_name or "клієнт"
        uname = f"@{user.username}" if user.username else "—"
        fid = msg.photo[-1].file_id
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_photo(
                    aid, fid,
                    caption=(f"📷 Фото клієнта (надіслане після анкети)\n"
                             f"👤 {html.escape(name)} ({html.escape(uname)})"))
            except Exception as e:
                log.warning("Не вдалося переслати фото клієнта адміну %s: %s", aid, e)
        try:
            f = await context.bot.get_file(fid)
            img = bytes(await f.download_as_bytearray())
            await _push_analysis_to_admins(context.bot, name, (rec or {}).get("answers", ""), img)
        except Exception as e:
            log.warning("AI для пізнього фото не вдався: %s", e)
        await msg.reply_text("Готово — фото передала Анні 💖✨")
    else:
        await msg.reply_text("Напишіть /start, щоб заповнити анкету 🙂")


# ── Команди ───────────────────────────────────────────────────────────────────
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.message, update.effective_user
    if msg is None or user is None:
        return
    if user.id not in ADMIN_IDS:
        await msg.reply_text("Ця команда лише для адміністратора 🔒")
        return
    s = store.stats()
    lines = ["📊 <b>Статистика анкет</b>",
             f"Усього: <b>{s['total']}</b>",
             f"Сьогодні: <b>{s['today']}</b>",
             f"За 7 днів: <b>{s['week']}</b>"]
    if s["by_source"]:
        lines.append("\n<b>Джерела:</b>")
        for src, n in sorted(s["by_source"].items(), key=lambda x: -x[1]):
            lines.append(f"• {html.escape(src)}: {n}")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if chat is not None:
        _remove_reminder(context, chat.id)
    _ud(context).clear()
    if msg is not None:
        await msg.reply_text("Анкету скасовано. Напишіть /start, щоб почати знову.",
                             reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if msg is None or chat is None:
        return
    await msg.reply_text(
        f"Ваш chat_id: {chat.id}\nВпишіть це число у ADMIN_CHAT_IDS.")


def _maybe_start_health_server():
    """У хмарі (Render) піднімає мінімальний HTTP-сервер на $PORT,
    щоб сервіс вважався «живим» і UptimeRobot міг його пінгувати.
    Локально (без PORT) нічого не робить."""
    port = os.environ.get("PORT")
    if not port:
        return
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"anketa-bot alive")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    def _serve():
        HTTPServer(("0.0.0.0", int(port)), _H).serve_forever()

    threading.Thread(target=_serve, daemon=True).start()
    log.info("🌐 Health-сервер на порту %s (для Render/UptimeRobot)", port)


async def _run_webhook_server(app, external, port):
    """Кастомний webhook-сервер (starlette + uvicorn) за офіційним прикладом PTB
    customwebhookbot: /hook — апдейти Telegram, /health — health-чек,
    /web-anketa — анкета із застосунку (GitHub Pages), без Telegram.

    Env-перемикачі для локального тесту:
      SKIP_SET_WEBHOOK=1 — не викликати bot.set_webhook (не потрібна мережа/реальний токен)
      WEB_TEST=1         — не запускати PTB-лайфцикл (app.start/stop, потребує валідний
                           токен для get_me) і не слати нікуди реальні дані з /web-anketa —
                           лише логувати їх
    """
    import hashlib
    import uvicorn
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, PlainTextResponse, Response
    from starlette.routing import Route

    secret = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:40]
    webhook_url = f"{external.rstrip('/')}/hook"

    async def hook(request: Request) -> Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            return Response(status_code=403)
        try:
            data = await request.json()
        except Exception:
            return Response(status_code=400)
        await app.update_queue.put(Update.de_json(data=data, bot=app.bot))
        return Response()

    async def health(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def web_anketa(request: Request) -> Response:
        origin = request.headers.get("origin")
        headers = _cors_headers(origin)

        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)

        # Ліміт рахуємо ПОТОКОМ, а не за Content-Length: цей заголовок
        # необовʼязковий (chunked-запит іде без нього), і тоді перевірка
        # «declared_len > MAX» пропускала будь-який обсяг, а request.body()
        # буферизував усе в памʼять — одного запиту досить, щоб покласти
        # безкоштовний інстанс. Обриваємо, щойно перевищено ліміт.
        try:
            declared_len = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared_len = 0
        if declared_len > MAX_BODY_BYTES:
            return JSONResponse({"ok": False, "error": "Забагато даних"},
                                status_code=413, headers=headers)

        chunks, total = [], 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                return JSONResponse({"ok": False, "error": "Забагато даних"},
                                    status_code=413, headers=headers)
            chunks.append(chunk)
        body = b"".join(chunks)
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return JSONResponse({"ok": False, "error": "Некоректний JSON"},
                                status_code=400, headers=headers)

        if str(payload.get("website") or "").strip():
            return JSONResponse({"ok": True}, headers=headers)  # honeypot — тихо ігноруємо

        ip = _client_ip(request)
        if _rate_limited(ip):
            return JSONResponse({"ok": False, "error": "Забагато запитів. Спробуйте пізніше."},
                                status_code=429, headers=headers)

        ok, err, cleaned = _validate_web_payload(payload)
        if not ok:
            return JSONResponse({"ok": False, "error": err}, status_code=400, headers=headers)

        asyncio.create_task(_process_web_anketa(app.bot, cleaned["answers"], cleaned["photo_bytes"]))
        return JSONResponse({"ok": True}, headers=headers)

    starlette_app = Starlette(routes=[
        Route("/hook", hook, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/web-anketa", web_anketa, methods=["POST", "OPTIONS"]),
    ])
    webserver = uvicorn.Server(config=uvicorn.Config(
        app=starlette_app, port=port, host="0.0.0.0", use_colors=False))

    if os.environ.get("SKIP_SET_WEBHOOK"):
        log.info("⏭️ SKIP_SET_WEBHOOK=1 — set_webhook пропущено (локальний тест)")
    else:
        await app.bot.set_webhook(url=webhook_url, secret_token=secret,
                                  allowed_updates=Update.ALL_TYPES)
        log.info("✅ Webhook встановлено: %s", webhook_url)

    log.info("✅ Бот запущено у WEBHOOK-режимі (custom starlette/uvicorn): %s. Адміни: %s",
             external, ADMIN_IDS)

    if os.environ.get("WEB_TEST"):
        log.info("🧪 WEB_TEST=1 — пропускаю app.start()/stop() (потребує реальний токен), "
                 "лише HTTP-сервер для curl-тестів")
        await webserver.serve()
    else:
        async with app:
            await app.start()
            await webserver.serve()
            await app.stop()


def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ Не задано BOT_TOKEN. Див. README.md")
    if not ADMIN_IDS:
        log.warning("⚠️ ADMIN_IDS не задано — анкети нікому не надсилатимуться. "
                    "Напишіть боту /whoami і впишіть число у ADMIN_CHAT_IDS.")

    external = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("WEBHOOK_URL")
    port = int(os.environ.get("PORT", "0") or 0)
    use_webhook = bool(external and port)

    builder = Application.builder().token(BOT_TOKEN)
    if use_webhook:
        # Кастомний webhook-сервер сам ставить апдейти в update_queue —
        # вбудований Updater (polling/run_webhook) тут не потрібен.
        builder = builder.updater(None)
    app = builder.build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            ASKING: [
                CallbackQueryHandler(on_callback, pattern=r"^(c:|m:|mdone|photoskip)"),
                MessageHandler(filters.CONTACT, on_contact),
                MessageHandler(filters.PHOTO, on_photo),
                MessageHandler(filters.TEXT & ~filters.COMMAND, on_text),
            ],
            CONFIRM: [
                CallbackQueryHandler(on_confirm, pattern=r"^(ok|redo|edit|editback|edf:)"),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel), CommandHandler("start", start)],
        allow_reentry=True,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CallbackQueryHandler(on_admin_action, pattern=r"^adm:"))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, on_free_message))

    # періодична перевірка черги відгуків (щогодини)
    if app.job_queue:
        app.job_queue.run_repeating(feedback_checker, interval=3600, first=15)
        if use_webhook:
            # Безкоштовний Render присипляє сервіс після ~15 хв без вхідних запитів;
            # під час пробудження Telegram отримує 429 і відкладає доставку —
            # клієнти бачать «мертвого» бота. Пінгуємо власну зовнішню адресу кожні 10 хв.
            ping_url = f"{external.rstrip('/')}/health"

            async def _keep_awake(_ctx):
                import urllib.request
                try:
                    await asyncio.to_thread(
                        lambda: urllib.request.urlopen(ping_url, timeout=30).read())
                except Exception as e:
                    log.warning("keep-awake: пінг %s не вдався: %s", ping_url, e)

            app.job_queue.run_repeating(_keep_awake, interval=600, first=60)

    if use_webhook:
        # Хмарний режим (Render): кастомний webhook-сервер (starlette/uvicorn) —
        # вхідні апдейти Telegram + /health + /web-anketa для застосунку.
        asyncio.run(_run_webhook_server(app, external, port))
    else:
        # Локальний режим: звичайний polling.
        _maybe_start_health_server()
        log.info("✅ Бот запущено (polling). Адміни: %s. Очікую повідомлення…", ADMIN_IDS)
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

import asyncio
import io
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta
import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)

from config import (
    BOT_TOKEN,
    DATABASE_URL,
    ADMIN_IDS,
    REQUIRED_CHANNEL,
    REQUIRED_GROUP,
    REFERRALS_FOR_MOCK_CREDIT,
)

logging.basicConfig(level=logging.INFO)
router = Router()
db_pool: asyncpg.Pool | None = None

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

DEFAULT_AI_RULES = (
    "1. To'g'ri javob (A, B, C yoki D) boshqa 3 ta distraktor variantdan uzunligi, so'z boyligi, "
    "ohangi va mazmuniy nozikligi bilan umuman ajralib turmasin — to'g'ri javob darhol bilinib qolmasin.\n"
    "2. Noto'g'ri variantlar (distraktorlar) ham ilmiy, mantiqiy va haqiqatga juda yaqin bo'lsin; "
    "hech qachon yaqqol xato, kulgili yoki juda qisqa variant yozma.\n"
    "3. Har bir variant bir xil grammatik shaklda va taxminan teng hajmda bo'lsin."
)

ALLOWED_BOOK_EXTENSIONS = (".pdf", ".docx", ".doc")
DEFAULT_DIRECTIONS = [
    ("Umumiy psixologiya", 1),
    ("Rivojlanish psixologiyasi", 2),
    ("Pedagogik psixologiya", 3),
    ("Yosh va ijtimoiy psixologiya", 4),
    ("Diagnostika va korreksiya", 5),
    ("Deviant xulq psixologiyasi", 6),
    ("Oila psixologiyasi", 7),
    ("Inklyuziv taʼlim", 8),
    ("Kasb psixologiyasi", 9),
    ("Yosh va pedagogik psixologiya", 10),
    ("Ontogenez psixologiyasi", 11),
    ("Taraqqiyot psixologiyasi", 12),
    ("Maktabgacha davr psixologiyasi", 13),
    ("Boshqa", 99),
]

MOCK_FORMAT_LABELS = {
    "apply": "Qoʻllay olish (amaliy keys)",
    "match": "Moslashtirish (tushuncha/holat)",
    "judgments": "Hukmlar orasidan saralab olish",
    "logic": "Mantiqan fikrlash (tahlil/xulosa)",
    "mixed": "4 ta format aralash (attestatsiya)",
}

active_sessions: dict[int, dict] = {}


class AdminStates(StatesGroup):
    waiting_book_input = State()
    waiting_topic_input = State()
    waiting_credit_input = State()
    waiting_broadcast = State()
    waiting_ai_rules = State()

    # Mavzuli savollar
    waiting_manual_q_text = State()
    waiting_ai_difficulty = State()
    waiting_ai_count = State()
    waiting_edit_q_text = State()
    waiting_edit_q_options = State()
    waiting_edit_q_answer = State()

    # Mock manbalar
    waiting_resource_file = State()

    # Mock umumiy baza: AI, Qo'lda, DOCX
    waiting_mock_ai_format = State()
    waiting_mock_ai_difficulty = State()
    waiting_mock_ai_count = State()
    waiting_mock_manual_text = State()
    waiting_mock_docx = State()

    # Mock savolni tahrirlash
    waiting_mq_edit_text = State()
    waiting_mq_edit_options = State()
    waiting_mq_edit_answer = State()


def is_admin(user_id: int | None) -> bool:
    return bool(user_id is not None and user_id in ADMIN_IDS)


async def init_db(pool: asyncpg.Pool):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                referrer_id BIGINT,
                referral_count INT DEFAULT 0,
                referral_claimed BOOLEAN DEFAULT FALSE,
                mock_credits INT DEFAULT 0,
                is_blocked BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            );
            ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_claimed BOOLEAN DEFAULT FALSE;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE;

            CREATE TABLE IF NOT EXISTS directions (
                id SERIAL PRIMARY KEY,
                title TEXT UNIQUE NOT NULL,
                sort_order INT DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS books (
                id SERIAL PRIMARY KEY,
                direction_id INT REFERENCES directions(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                file_id TEXT,
                file_name TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            );
            ALTER TABLE books ADD COLUMN IF NOT EXISTS direction_id INT REFERENCES directions(id) ON DELETE SET NULL;
            ALTER TABLE books ADD COLUMN IF NOT EXISTS file_id TEXT;
            ALTER TABLE books ADD COLUMN IF NOT EXISTS file_name TEXT;

            CREATE TABLE IF NOT EXISTS topics (
                id SERIAL PRIMARY KEY,
                book_id INT REFERENCES books(id) ON DELETE CASCADE,
                title TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS questions (
                id SERIAL PRIMARY KEY,
                topic_id INT REFERENCES topics(id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT 'specialty',
                question_text TEXT NOT NULL,
                option_a TEXT NOT NULL,
                option_b TEXT NOT NULL,
                option_c TEXT NOT NULL,
                option_d TEXT NOT NULL,
                correct_option TEXT NOT NULL,
                is_approved BOOLEAN DEFAULT FALSE
            );

            CREATE TABLE IF NOT EXISTS mock_resources (
                id SERIAL PRIMARY KEY,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                file_id TEXT,
                file_name TEXT,
                extracted_text TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS mock_bank (
                id SERIAL PRIMARY KEY,
                category TEXT NOT NULL DEFAULT 'specialty',
                source TEXT NOT NULL DEFAULT 'manual',
                format_type TEXT NOT NULL DEFAULT 'mixed',
                question_text TEXT NOT NULL,
                option_a TEXT NOT NULL,
                option_b TEXT NOT NULL,
                option_c TEXT NOT NULL,
                option_d TEXT NOT NULL,
                correct_option TEXT NOT NULL,
                is_approved BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            );
            ALTER TABLE mock_bank ADD COLUMN IF NOT EXISTS format_type TEXT NOT NULL DEFAULT 'mixed';

            CREATE TABLE IF NOT EXISTS user_mock_seen_questions (
                user_id BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
                mock_question_id BIGINT REFERENCES mock_bank(id) ON DELETE CASCADE,
                seen_at TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (user_id, mock_question_id)
            );

            CREATE TABLE IF NOT EXISTS mock_sessions (
                id SERIAL PRIMARY KEY,
                user_id BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
                started_at TIMESTAMP DEFAULT NOW(),
                finished_at TIMESTAMP,
                score INT DEFAULT 0,
                total_questions INT DEFAULT 50,
                status TEXT DEFAULT 'in_progress'
            );
            """
        )
        await conn.execute(
            """
            INSERT INTO bot_settings (key, value)
            VALUES ('ai_rules', $1)
            ON CONFLICT (key) DO NOTHING
            """,
            DEFAULT_AI_RULES,
        )
        for title, order in DEFAULT_DIRECTIONS:
            await conn.execute(
                """
                INSERT INTO directions (title, sort_order)
                VALUES ($1, $2)
                ON CONFLICT (title) DO UPDATE SET sort_order = EXCLUDED.sort_order
                """,
                title,
                order,
            )


async def get_ai_rules(conn: asyncpg.Connection) -> str:
    val = await conn.fetchval("SELECT value FROM bot_settings WHERE key='ai_rules'")
    return (val or DEFAULT_AI_RULES).strip()


def sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Kanalga aʼzo boʻlish", url=f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}")],
            [InlineKeyboardButton(text="👥 Guruhga qoʻshilish", url=f"https://t.me/{REQUIRED_GROUP.lstrip('@')}")],
            [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="check_sub")],
        ]
    )


def main_menu(user_id: int | None = None) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📚 Mavzuli testlar"), KeyboardButton(text="📝 Mock test (50/75)")],
        [KeyboardButton(text="🎁 Hamkasb taklif qilish"), KeyboardButton(text="📊 Natijalarim")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📈 Statistika"), KeyboardButton(text="🩺 Bot salomatligi")],
            [KeyboardButton(text="🧠 AI koʻrsatmalari"), KeyboardButton(text="🧩 Mock baza (AI/Qoʻlda/DOCX)")],
            [KeyboardButton(text="🗂 Mock manbalar (Spets. & Kitob)"), KeyboardButton(text="📖 Kitob qoʻshish")],
            [KeyboardButton(text="📌 Mavzu qoʻshish"), KeyboardButton(text="📚 Kitoblarim")],
            [KeyboardButton(text="🤖 AI savol yaratish"), KeyboardButton(text="✍️ Qoʻlda savol qoʻshish")],
            [KeyboardButton(text="📝 Savollar bazasi"), KeyboardButton(text="🎟 Kredit berish")],
            [KeyboardButton(text="📢 Eʼlon yuborish"), KeyboardButton(text="⬅️ Oddiy menyu")],
        ],
        resize_keyboard=True,
    )


def ai_rules_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Yangi koʻrsatma yozish", callback_data="ai_rules_edit")],
            [InlineKeyboardButton(text="➕ Kamchilik qoʻshish", callback_data="ai_rules_append")],
            [InlineKeyboardButton(text="♻️ Standartga qaytarish", callback_data="ai_rules_reset")],
        ]
    )


def health_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Qayta tekshirish", callback_data="health_refresh")],
            [InlineKeyboardButton(text="🔗 Referal auditi", callback_data="health_ref")],
            [InlineKeyboardButton(text="🎟 Kredit & Sessiya auditi", callback_data="health_credits")],
            [InlineKeyboardButton(text="📚 Kitob & Manba auditi", callback_data="health_books")],
        ]
    )


def mock_resources_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗺 Spetsifikatsiya (xarita) yuklash", callback_data="res_add:spec")],
            [InlineKeyboardButton(text="📘 Mutaxassislik kitobi yuklash", callback_data="res_add:specialty")],
            [InlineKeyboardButton(text="📗 Kasb standarti yuklash", callback_data="res_add:standard")],
            [InlineKeyboardButton(text="📙 Pedagogik mahorat kitobi yuklash", callback_data="res_add:pedagogy")],
            [InlineKeyboardButton(text="📋 Yuklangan manbalar roʻyxati", callback_data="res_list")],
        ]
    )


def resource_delete_kb(res_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🗑 Oʻchirish", callback_data=f"res_del_ask:{res_id}")]]
    )


def resource_confirm_kb(res_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Ha, oʻchiraman", callback_data=f"res_del_yes:{res_id}"),
                InlineKeyboardButton(text="❌ Bekor", callback_data=f"res_del_no:{res_id}"),
            ]
        ]
    )


def mock_admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🤖 AI bilan mock savol (manba + format)", callback_data="mb_ai_cat")],
            [InlineKeyboardButton(text="✍️ Qoʻlda mock savol", callback_data="mb_man_cat")],
            [InlineKeyboardButton(text="📄 Word (.docx) yuklash", callback_data="mb_docx_cat")],
            [InlineKeyboardButton(text="📋 Mock savollarni koʻrish", callback_data="mb_list:0")],
            [InlineKeyboardButton(text="📊 Mock baza holati", callback_data="mb_stats")],
            [
                InlineKeyboardButton(text="🗑 DOCX oʻchirish", callback_data="mb_purge_ask:docx"),
                InlineKeyboardButton(text="🗑 AI oʻchirish", callback_data="mb_purge_ask:ai"),
            ],
            [InlineKeyboardButton(text="🧹 Barcha mock bazani tozalash", callback_data="mb_purge_ask:all")],
        ]
    )


def mock_format_kb(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🛠 Qoʻllay olish (keys)", callback_data=f"{prefix}:apply")],
            [InlineKeyboardButton(text="🔗 Moslashtirish", callback_data=f"{prefix}:match")],
            [InlineKeyboardButton(text="⚖️ Hukmlar orasidan saralash", callback_data=f"{prefix}:judgments")],
            [InlineKeyboardButton(text="🧠 Mantiqan fikrlash", callback_data=f"{prefix}:logic")],
            [InlineKeyboardButton(text="🎯 4 ta format aralash", callback_data=f"{prefix}:mixed")],
        ]
    )


def mock_purge_confirm_kb(target: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Ha, oʻchiraman", callback_data=f"mb_purge_yes:{target}"),
                InlineKeyboardButton(text="❌ Bekor", callback_data="mb_purge_no"),
            ]
        ]
    )


def mock_question_manage_kb(q_id: int, is_approved: bool) -> InlineKeyboardMarkup:
    rows = []
    if not is_approved:
        rows.append([InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"mq_approve:{q_id}")])
    else:
        rows.append([InlineKeyboardButton(text="⏸ Qoralamaga qaytarish", callback_data=f"mq_unapprove:{q_id}")])
    rows.append(
        [
            InlineKeyboardButton(text="✏️ Matn", callback_data=f"mq_edit_txt:{q_id}"),
            InlineKeyboardButton(text="🔤 Variantlar", callback_data=f"mq_edit_opt:{q_id}"),
            InlineKeyboardButton(text="🎯 Javob", callback_data=f"mq_edit_ans:{q_id}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🗑 Oʻchirish", callback_data=f"mq_del:{q_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def mock_category_kb(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Mutaxassislik (35 ta)", callback_data=f"{prefix}:specialty")],
            [InlineKeyboardButton(text="Kasbiy standart (5 ta)", callback_data=f"{prefix}:standard")],
            [InlineKeyboardButton(text="Pedagogik mahorat (10 ta)", callback_data=f"{prefix}:pedagogy")],
        ]
    )


def difficulty_kb(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🟢 Oson", callback_data=f"{prefix}:easy")],
            [InlineKeyboardButton(text="🟡 Oʻrta", callback_data=f"{prefix}:medium")],
            [InlineKeyboardButton(text="🔴 Qiyin (keys)", callback_data=f"{prefix}:hard")],
            [InlineKeyboardButton(text="🎯 Aralash", callback_data=f"{prefix}:mixed")],
        ]
    )


def book_delete_kb(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🗑 Oʻchirish", callback_data=f"del_book_ask:{book_id}")]]
    )


def book_confirm_kb(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Ha, oʻchiraman", callback_data=f"del_book_yes:{book_id}"),
                InlineKeyboardButton(text="❌ Bekor", callback_data=f"del_book_no:{book_id}"),
            ]
        ]
    )


def question_manage_kb(q_id: int, is_approved: bool) -> InlineKeyboardMarkup:
    rows = []
    if not is_approved:
        rows.append([InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"q_approve:{q_id}")])
    rows.append(
        [
            InlineKeyboardButton(text="✏️ Matn", callback_data=f"q_edit_txt:{q_id}"),
            InlineKeyboardButton(text="🔤 Variantlar", callback_data=f"q_edit_opt:{q_id}"),
            InlineKeyboardButton(text="🎯 Javob", callback_data=f"q_edit_ans:{q_id}"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🗑 Oʻchirish", callback_data=f"q_del:{q_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if is_admin(user_id):
        return True
    allowed = {"creator", "administrator", "member"}
    for chat in (REQUIRED_CHANNEL, REQUIRED_GROUP):
        try:
            member = await bot.get_chat_member(chat, user_id)
            if member.status not in allowed:
                return False
        except Exception:
            return False
    return True


async def claim_referral_if_eligible(conn: asyncpg.Connection, user_id: int) -> bool:
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT referrer_id, referral_claimed FROM users WHERE user_id = $1 FOR UPDATE",
            user_id,
        )
        if not row or row["referral_claimed"] or not row["referrer_id"]:
            return False
        ref_id = row["referrer_id"]
        if ref_id == user_id:
            await conn.execute("UPDATE users SET referrer_id=NULL, referral_claimed=TRUE WHERE user_id=$1", user_id)
            return False
        ref_row = await conn.fetchrow(
            "SELECT user_id, referral_count FROM users WHERE user_id = $1 FOR UPDATE",
            ref_id,
        )
        if not ref_row:
            return False
        claimed = await conn.fetchval(
            "UPDATE users SET referral_claimed=TRUE WHERE user_id=$1 AND referral_claimed=FALSE RETURNING user_id",
            user_id,
        )
        if not claimed:
            return False
        new_count = ref_row["referral_count"] + 1
        grant_credit = 1 if new_count % REFERRALS_FOR_MOCK_CREDIT == 0 else 0
        await conn.execute(
            "UPDATE users SET referral_count=$1, mock_credits=mock_credits+$2 WHERE user_id=$3",
            new_count, grant_credit, ref_id,
        )
        return True


async def send_sub_required(message: Message):
    await message.answer(
        "🔒 Test va boʻlimlardan foydalanish uchun avval kanal va guruhga aʼzo boʻling:\n"
        f"• {REQUIRED_CHANNEL}\n• {REQUIRED_GROUP}",
        reply_markup=sub_keyboard(),
    )


async def send_long_text(message: Message, text: str, chunk_size: int = 3800):
    for i in range(0, len(text), chunk_size):
        await message.answer(text[i : i + chunk_size])


def is_template_placeholder_question(q: dict) -> bool:
    combined = f"{q['question_text']} {q['option_a']} {q['option_b']} {q['option_c']} {q['option_d']}".lower()
    bad_markers = (
        "variant 1",
        "variant 2",
        "variant 3",
        "variant 4",
        "shu yerga joylashtiriladi",
        "spetsifikatsiyadagi tegishli mavzu",
    )
    return any(m in combined for m in bad_markers)


def parse_manual_question(raw: str) -> dict | None:
    lines = [ln.strip() for ln in raw.strip().splitlines() if ln.strip()]
    if len(lines) < 6:
        return None
    ans_match = re.search(r"(?:javob|correct|answer)\s*[:\-]?\s*([ABCD])", lines[-1], re.I)
    if not ans_match:
        return None
    correct = ans_match.group(1).upper()
    opt_lines = lines[-5:-1]
    q_text = re.sub(r"^\d+\s*[\)\.\-]\s*", "", " ".join(lines[:-5]).strip()).strip()
    if not q_text:
        return None
    opts = {}
    for letter, line in zip(("A", "B", "C", "D"), opt_lines):
        cleaned = re.sub(rf"^{letter}\s*[\)\.\:]\s*", "", line, flags=re.I).strip()
        if not cleaned:
            return None
        opts[letter] = cleaned
    q = {
        "question_text": q_text,
        "option_a": opts["A"],
        "option_b": opts["B"],
        "option_c": opts["C"],
        "option_d": opts["D"],
        "correct_option": correct,
    }
    return None if is_template_placeholder_question(q) else q


def parse_questions_from_text(full_text: str) -> list[dict]:
    blocks = re.split(r"\n\s*\n+", full_text.strip())
    parsed = [q for b in blocks if (q := parse_manual_question(b))]
    if not parsed:
        lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
        chunk = []
        for ln in lines:
            chunk.append(ln)
            if re.search(r"(?:javob|correct|answer)\s*[:\-]?\s*[ABCD]\s*$", ln, re.I):
                q = parse_manual_question("\n".join(chunk))
                if q:
                    parsed.append(q)
                chunk = []
    return parsed


def extract_text_from_bytes(file_name: str, file_bytes: bytes) -> str:
    lower = (file_name or "").lower()
    if lower.endswith(".docx"):
        from docx import Document
        doc = Document(io.BytesIO(file_bytes))
        parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                row_txt = " ".join(c.text.strip() for c in row.cells if c.text.strip())
                if row_txt:
                    parts.append(row_txt)
        return "\n".join(parts)[:18000]
    if lower.endswith(".pdf"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(file_bytes))
        parts = []
        for page in reader.pages[:40]:
            t = (page.extract_text() or "").strip()
            if t:
                parts.append(t)
            if sum(len(x) for x in parts) > 18000:
                break
        return "\n".join(parts)[:18000]
    return ""


def extract_docx_questions(file_bytes: bytes) -> list[dict]:
    from docx import Document
    doc = Document(io.BytesIO(file_bytes))
    lines = [p.text.strip() for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            row_txt = " ".join(c.text.strip() for c in row.cells if c.text.strip())
            if row_txt:
                lines.append(row_txt)
    return parse_questions_from_text("\n".join(lines))


async def generate_mock_ai_questions(
    category: str,
    format_type: str,
    difficulty: str,
    count: int,
    spec_text: str,
    source_text: str,
    custom_rules: str = "",
) -> list[dict]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY sozlanmagan.")
    from google import genai

    cat_names = {
        "specialty": "Mutaxassislik (psixologiya)",
        "standard": "Kasbiy standart",
        "pedagogy": "Pedagogik mahorat",
    }
    format_instructions = {
        "apply": "Har bir savolni QO'LLAY OLISH formatida tuz: amaliy keys/vaziyat berib, psixolog qanday harakat qilishi kerakligini so'ra.",
        "match": "Har bir savolni MOSLASHTIRISH formatida tuz: tushuncha, belgi, tamoyil yoki bosqichni vaziyat/ta'rif bilan to'g'ri moslashtirishni talab qil.",
        "judgments": "Har bir savolni HUKMLAR ORASIDAN SARALAB OLISH formatida tuz: I, II, III, IV hukmlar berib, qaysi hukmlar to'g'ri/noto'g'ri ekanini aniqlashtir.",
        "logic": "Har bir savolni MANTIQIY FIKRLASH formatida tuz: sabab-oqibat, istisno yoki ziddiyatli dalilni tahlil qilib xulosa chiqartir.",
        "mixed": "4 ta formatni (qo'llay olish, moslashtirish, hukmlar orasidan saralash, mantiqan fikrlash) teng taqsimlab aralash tuz.",
    }
    diff_map = {
        "easy": "Oson-tayanch",
        "medium": "O'rta-tahliliy",
        "hard": "Qiyin-attestatsiya keys",
        "mixed": "Aralash (oson/o'rta/qiyin)",
    }

    rules_block = (custom_rules or DEFAULT_AI_RULES).strip()
    prompt = (
        f"Sen O'zbekiston psixologlari attestatsiyasi uchun test metodologisan.\n"
        f"Bo'lim: {cat_names.get(category, category)}\n"
        f"Soni: {count} ta | Qiyinlik: {diff_map.get(difficulty, difficulty)}\n"
        f"Format talabi: {format_instructions.get(format_type, format_instructions['mixed'])}\n\n"
        f"ADMINNING QAT'IY KO'RSATMALARI (HAR BIR SAVOLDA AMAL QIL):\n{rules_block}\n\n"
        "ASOSIY QOIDALAR:\n"
        "1. Savollar faqat quyidagi SPETSIFIKATSIYA (xarita) va MANBA ADABIYOTLAR asosida tuzilsin.\n"
        "2. Shablon/namuna matn yozma.\n"
        "3. Faqat JSON massiv qaytar: "
        '[{"question":"...","A":"...","B":"...","C":"...","D":"...","correct":"B"}]\n\n'
        f"SPETSIFIKATSIYA (XARITA):\n{spec_text[:6000] if spec_text else 'Kiritilmagan'}\n\n"
        f"MANBA ADABIYOTLAR:\n{source_text[:10000] if source_text else 'Kiritilmagan'}"
    )

    client = genai.Client(api_key=GEMINI_API_KEY)
    response = await asyncio.to_thread(
        client.models.generate_content, model=GEMINI_MODEL, contents=prompt
    )
    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (response.text or "").strip(), flags=re.I).strip()
    data = json.loads(raw_text)
    result = []
    for item in data if isinstance(data, list) else []:
        correct = str(item.get("correct", "A")).strip().upper()
        if correct not in ("A", "B", "C", "D"):
            correct = "A"
        q_txt = str(item.get("question", "")).strip()
        a, b, c, d = (str(item.get(k, "")).strip() for k in ("A", "B", "C", "D"))
        if q_txt and a and b and c and d:
            cand = {
                "question_text": q_txt,
                "option_a": a,
                "option_b": b,
                "option_c": c,
                "option_d": d,
                "correct_option": correct,
            }
            if not is_template_placeholder_question(cand):
                result.append(cand)
    return result


async def generate_ai_questions(
    book_title: str,
    topic_title: str,
    count: int,
    difficulty: str = "medium",
    custom_rules: str = "",
) -> list[dict]:
    return await generate_mock_ai_questions(
        "specialty", "mixed", difficulty, count, "", f"Kitob: {book_title}\nMavzu: {topic_title}", custom_rules
    )


async def generate_mock_ai_feedback(answers_log: list[dict], score: int, total: int) -> str:
    if not GEMINI_API_KEY:
        return "ℹ️ AI tahlili uchun GEMINI_API_KEY sozlanmagan."
    from google import genai
    wrong = [x for x in answers_log if not x["is_correct"]]
    if not wrong:
        return "🎉 Barcha savollar toʻgʻri! Attestatsiyaga tayyorgarligingiz yuqori."
    lines = [f"{i}) {x['question']} | Siz: {x['chosen']} | To'g'ri: {x['correct']}" for i, x in enumerate(wrong[:15], 1)]
    prompt = (
        f"Psixologiya attestatsiyasi eksperti sifatida {total} dan {score} ball olgan foydalanuvchiga "
        "o'zbek tilida (lotin) xato savollarning qisqa izohi va 3-4 ta aniq tavsiya yoz:\n" + "\n".join(lines)
    )
    client = genai.Client(api_key=GEMINI_API_KEY)
    response = await asyncio.to_thread(client.models.generate_content, model=GEMINI_MODEL, contents=prompt)
    return (response.text or "").strip() or "Tahlil tayyorlab boʻlmadi."


async def build_health_report(conn: asyncpg.Connection) -> str:
    db_ok = True
    try:
        await conn.fetchval("SELECT 1")
    except Exception:
        db_ok = False

    users_cnt = await conn.fetchval("SELECT COUNT(*) FROM users")
    ref_linked = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id IS NOT NULL")
    ref_unclaimed = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id IS NOT NULL AND referral_claimed = FALSE")
    ref_self = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id = user_id")

    credits_sum = await conn.fetchval("SELECT COALESCE(SUM(mock_credits), 0) FROM users")
    zero_credit_users = await conn.fetchval("SELECT COUNT(*) FROM users WHERE mock_credits = 0")
    sess_in_prog = await conn.fetchval("SELECT COUNT(*) FROM mock_sessions WHERE status = 'in_progress'")
    sess_finished = await conn.fetchval("SELECT COUNT(*) FROM mock_sessions WHERE status = 'finished'")

    mb_spec = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='specialty' AND is_approved=TRUE")
    mb_std = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='standard' AND is_approved=TRUE")
    mb_ped = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='pedagogy' AND is_approved=TRUE")
    mb_draft = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE is_approved=FALSE")
    mb_broken = await conn.fetchval(
        "SELECT COUNT(*) FROM mock_bank WHERE TRIM(question_text)='' OR TRIM(option_a)='' OR TRIM(option_b)='' OR TRIM(option_c)='' OR TRIM(option_d)='' OR correct_option NOT IN ('A','B','C','D')"
    )
    q_draft = await conn.fetchval("SELECT COUNT(*) FROM questions WHERE is_approved=FALSE")

    res_total = await conn.fetchval("SELECT COUNT(*) FROM mock_resources")
    res_empty = await conn.fetchval("SELECT COUNT(*) FROM mock_resources WHERE LENGTH(TRIM(extracted_text)) < 200")
    books_total = await conn.fetchval("SELECT COUNT(*) FROM books")
    books_no_file = await conn.fetchval("SELECT COUNT(*) FROM books WHERE file_id IS NULL OR TRIM(file_id)=''")

    warnings = []
    if ref_unclaimed > 0:
        warnings.append(f"⚠️ {ref_unclaimed} ta referal hali tasdiqlanmagan (obuna kutmoqda).")
    if ref_self > 0:
        warnings.append(f"❗ {ref_self} ta oʻzini-oʻzi referal qilish holati.")
    if sess_in_prog > 0:
        warnings.append(f"⚠️ {sess_in_prog} ta tugallanmagan mock sessiya bor.")
    if mb_spec < 35 or mb_std < 5 or mb_ped < 10:
        warnings.append("⚠️ 50 talik mock uchun tasdiqlangan savollar yetarli emas (35/5/10).")
    if mb_broken > 0:
        warnings.append(f"❗ {mb_broken} ta buzilgan mock savol aniqlandi.")
    if res_empty > 0:
        warnings.append(f"⚠️ {res_empty} ta mock manba matni boʻsh/kam oʻqilgan (rasmli PDF boʻlishi mumkin).")
    if not GEMINI_API_KEY:
        warnings.append("⚠️ GEMINI_API_KEY sozlanmagan.")

    status_line = "🟢 Holat: Sogʻlom" if not warnings and db_ok else "🟡 Ogohlantirishlar bor"
    warn_block = "\n".join(warnings) if warnings else "✅ Jiddiy nosozlik topilmadi."

    return (
        f"🩺 Bot salomatligi hisoboti\n"
        f"{status_line} | DB: {'OK' if db_ok else 'ERR'} | Xotira sessiyalari: {len(active_sessions)}\n\n"
        f"🔗 Referallar: jami {users_cnt}, bogʻlangan {ref_linked}, kutilayotgan {ref_unclaimed}\n"
        f"🎟 Kredit & Sessiya: jami kredit {credits_sum} (0-kredit: {zero_credit_users}), yakunlangan {sess_finished}, ochiq {sess_in_prog}\n"
        f"🧩 Mock baza (tasdiqlangan): Mutax {mb_spec}/35, Standart {mb_std}/5, Ped {mb_ped}/10 | Qoralama {mb_draft} | Buzilgan {mb_broken}\n"
        f"📝 Mavzuli qoralama: {q_draft} ta\n"
        f"🗂 Manba & Kitob: manba {res_total} (kam oʻqilgan {res_empty}), kitob {books_total} (faylsiz {books_no_file})\n\n"
        f"Nazorat xulosasi:\n{warn_block}"
    )


# ---------------- START & SUBSCRIPTION ----------------

@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    user = message.from_user
    if not user:
        return
    parts = (message.text or "").split(maxsplit=1)
    ref_id = (
        int(parts[1].removeprefix("ref_"))
        if (len(parts) == 2 and parts[1].startswith("ref_") and parts[1].removeprefix("ref_").isdigit() and int(parts[1].removeprefix("ref_")) != user.id)
        else None
    )
    async with db_pool.acquire() as conn:
        existing = await conn.fetchrow("SELECT user_id, referrer_id FROM users WHERE user_id=$1", user.id)
        if not existing:
            await conn.execute("INSERT INTO users (user_id, username, full_name, referrer_id) VALUES ($1,$2,$3,$4)", user.id, user.username, user.full_name, ref_id)
        elif existing["referrer_id"] is None and ref_id is not None:
            await conn.execute("UPDATE users SET referrer_id=$1 WHERE user_id=$2", ref_id, user.id)
        subscribed = await is_subscribed(bot, user.id)
        if subscribed:
            await claim_referral_if_eligible(conn, user.id)
    if not subscribed:
        await send_sub_required(message)
        return
    await message.answer("✨ Assalomu alaykum! Rivojlanish Maktabi Test botiga xush kelibsiz.", reply_markup=main_menu(user.id))


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, call.from_user.id):
        async with db_pool.acquire() as conn:
            await claim_referral_if_eligible(conn, call.from_user.id)
        await call.message.answer("🏠 Asosiy menyu:", reply_markup=main_menu(call.from_user.id))
    else:
        await call.answer("❗ Hali kanal yoki guruhga aʼzo emassiz.", show_alert=True)


# ---------------- ADMIN PANEL ----------------

@router.message(Command("admin"))
@router.message(F.text == "🛠 Admin panel")
async def open_admin(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer("🛠 Admin boshqaruv paneli", reply_markup=admin_menu())


@router.message(F.text == "⬅️ Oddiy menyu")
async def back_to_main(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🏠 Asosiy menyu:", reply_markup=main_menu(message.from_user.id))


# ---------------- AI KO'RSATMALARI (DOIMIY QOIDALAR) ----------------

@router.message(F.text == "🧠 AI koʻrsatmalari")
async def admin_ai_rules(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rules = await get_ai_rules(conn)
    await message.answer(
        f"🧠 Hozirgi AI savol tuzish koʻrsatmalari:\n\n{rules}",
        reply_markup=ai_rules_kb(),
    )


@router.callback_query(F.data == "ai_rules_edit")
async def cb_ai_rules_edit(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(ai_rules_mode="replace")
    await state.set_state(AdminStates.waiting_ai_rules)
    await call.message.answer("✏️ AI uchun yangi koʻrsatmalarni toʻliq yozib yuboring (eski qoidalar oʻrniga yoziladi):")
    await call.answer()


@router.callback_query(F.data == "ai_rules_append")
async def cb_ai_rules_append(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(ai_rules_mode="append")
    await state.set_state(AdminStates.waiting_ai_rules)
    await call.message.answer("➕ AI tuzgan savollardagi kamchilik yoki qoʻshimcha qoidani yozing:")
    await call.answer()


@router.callback_query(F.data == "ai_rules_reset")
async def cb_ai_rules_reset(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('ai_rules', $1) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            DEFAULT_AI_RULES,
        )
    await call.message.edit_text(
        f"♻️ Standart koʻrsatmalarga qaytarildi:\n\n{DEFAULT_AI_RULES}",
        reply_markup=ai_rules_kb(),
    )
    await call.answer("Tiklandi")


@router.message(AdminStates.waiting_ai_rules)
async def save_ai_rules(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("❗ Matn boʻsh boʻlmasin.")
        return
    mode = (await state.get_data()).get("ai_rules_mode", "replace")
    async with db_pool.acquire() as conn:
        if mode == "append":
            current = await get_ai_rules(conn)
            new_val = f"{current}\n- {txt}"
        else:
            new_val = txt
        await conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('ai_rules', $1) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            new_val,
        )
    await state.clear()
    await message.answer(
        f"✅ AI koʻrsatmalari saqlandi! Keyingi barcha AI savollar shu qoida bilan tuziladi.\n\n{new_val}",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📈 Statistika")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        users_cnt = await conn.fetchval("SELECT COUNT(*) FROM users")
        books_cnt = await conn.fetchval("SELECT COUNT(*) FROM books")
        res_cnt = await conn.fetchval("SELECT COUNT(*) FROM mock_resources")
        spec_res = await conn.fetchval("SELECT COUNT(*) FROM mock_resources WHERE kind='spec'")
        mb_total = await conn.fetchval("SELECT COUNT(*) FROM mock_bank")
        mb_appr = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE is_approved=TRUE")
    await message.answer(
        f"📈 Statistika\n👤 Foydalanuvchilar: {users_cnt}\n"
        f"📚 Kitoblar (books): {books_cnt} ta\n"
        f"🗂 Mock manbalar: {res_cnt} ta (spetsifikatsiya: {spec_res})\n"
        f"🧩 Mock baza: {mb_total} ta (tasdiqlangan: {mb_appr})"
    )


# ---------------- BOT SALOMATLIGI ----------------

@router.message(F.text == "🩺 Bot salomatligi")
async def admin_health(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        report = await build_health_report(conn)
    await message.answer(report, reply_markup=health_kb())


@router.callback_query(F.data == "health_refresh")
async def cb_health_refresh(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        report = await build_health_report(conn)
    await call.message.edit_text(report, reply_markup=health_kb())
    await call.answer("🔄 Yangilandi")


@router.callback_query(F.data == "health_ref")
async def cb_health_ref(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, referrer_id, referral_count, referral_claimed FROM users WHERE referrer_id IS NOT NULL ORDER BY created_at DESC LIMIT 10"
        )
    if not rows:
        await call.answer("Referal yozuvlari yoʻq.", show_alert=True)
        return
    lines = ["🔗 Oxirgi 10 ta referal ulanish:"]
    for r in rows:
        st = "✅" if r["referral_claimed"] else "⏳"
        lines.append(f"{st} {r['user_id']} <- {r['referrer_id']} (ref: {r['referral_count']})")
    await call.message.answer("\n".join(lines))
    await call.answer()


@router.callback_query(F.data == "health_credits")
async def cb_health_credits(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, user_id, score, total_questions, status, started_at FROM mock_sessions ORDER BY id DESC LIMIT 10"
        )
    if not rows:
        await call.answer("Mock sessiyalar yoʻq.", show_alert=True)
        return
    lines = ["🎟 Oxirgi 10 ta mock sessiya:"]
    for r in rows:
        lines.append(f"#{r['id']} {r['user_id']} | {r['status']} | {r['score']}/{r['total_questions']}")
    await call.message.answer("\n".join(lines))
    await call.answer()


@router.callback_query(F.data == "health_books")
async def cb_health_books(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, kind, title, LENGTH(TRIM(extracted_text)) AS tlen FROM mock_resources ORDER BY id DESC LIMIT 15"
        )
    if not rows:
        await call.answer("Manbalar yoʻq.", show_alert=True)
        return
    lines = ["📚 Mock manbalar oʻqilish auditi:"]
    for idx, r in enumerate(rows, 1):
        mark = "✅" if (r["tlen"] or 0) >= 200 else "⚠️"
        lines.append(f"{idx}. {mark} [ID:{r['id']}] [{r['kind']}] {r['title']} — {r['tlen'] or 0} belgi")
    await call.message.answer("\n".join(lines))
    await call.answer()


# ---------------- MOCK MANBALAR ----------------

@router.message(F.text == "🗂 Mock manbalar (Spets. & Kitob)")
async def mock_resources_menu(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "🗂 Mock test manbalari\nAvval spetsifikatsiya (xarita), keyin mutaxassislik, kasb standarti va pedagogik mahorat kitoblarini yuklang.",
        reply_markup=mock_resources_kb(),
    )


@router.callback_query(F.data.startswith("res_add:"))
async def cb_res_add(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    kind = call.data.split(":")[1]
    await state.update_data(res_kind=kind)
    await state.set_state(AdminStates.waiting_resource_file)
    await call.message.edit_text(f"📎 {kind} uchun PDF yoki DOCX fayl yuboring (yoki matnli izoh):")
    await call.answer()


@router.message(AdminStates.waiting_resource_file)
async def save_mock_resource(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    kind = (await state.get_data())["res_kind"]
    file_id = file_name = extracted = ""
    title = (message.caption or message.text or "").strip()

    if message.document:
        file_name = message.document.file_name or "manba.docx"
        if not file_name.lower().endswith(ALLOWED_BOOK_EXTENSIONS):
            await message.answer("❗ Faqat PDF, DOCX yoki DOC yuklang.")
            return
        file_id = message.document.file_id
        title = title or file_name
        msg = await message.answer("⏳ Fayl matni oʻqilmoqda...")
        f = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(f.file_path, buf)
        extracted = await asyncio.to_thread(extract_text_from_bytes, file_name, buf.getvalue())
        await msg.delete()
    else:
        if not title:
            await message.answer("❗ Fayl yoki matn yuboring.")
            return
        extracted = title[:18000]
        title = title[:60]

    async with db_pool.acquire() as conn:
        res_id = await conn.fetchval(
            "INSERT INTO mock_resources (kind, title, file_id, file_name, extracted_text) VALUES ($1,$2,$3,$4,$5) RETURNING id",
            kind, title, file_id, file_name, extracted,
        )
    await state.clear()
    warn = "\n⚠️ Matn juda kam/boʻsh oʻqildi (rasmli PDF boʻlishi mumkin)." if len(extracted.strip()) < 200 else ""
    await message.answer(
        f"✅ Manba saqlandi ({kind}, ID: {res_id}): {title}\nOʻqilgan matn: {len(extracted)} belgi.{warn}",
        reply_markup=admin_menu(),
    )


@router.callback_query(F.data == "res_list")
async def cb_res_list(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, kind, title, LENGTH(extracted_text) AS txt_len FROM mock_resources ORDER BY id DESC LIMIT 20"
        )
    if not rows:
        await call.answer("📭 Hali manba yuklanmagan.", show_alert=True)
        return
    await call.answer()
    for idx, r in enumerate(rows, 1):
        await call.message.answer(
            f"{idx}. [ID:{r['id']}] | {r['kind']} | {r['title']} ({r['txt_len']} belgi)",
            reply_markup=resource_delete_kb(r["id"]),
        )


@router.callback_query(F.data.startswith("res_del_ask:"))
async def cb_res_del_ask(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    res_id = int(call.data.split(":")[1])
    await call.message.edit_reply_markup(reply_markup=resource_confirm_kb(res_id))
    await call.answer()


@router.callback_query(F.data.startswith("res_del_no:"))
async def cb_res_del_no(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    res_id = int(call.data.split(":")[1])
    await call.message.edit_reply_markup(reply_markup=resource_delete_kb(res_id))
    await call.answer()


@router.callback_query(F.data.startswith("res_del_yes:"))
async def cb_res_del_yes(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    res_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        title = await conn.fetchval("DELETE FROM mock_resources WHERE id=$1 RETURNING title", res_id)
    await call.message.edit_text(f"🗑 Manba oʻchirildi: {title or res_id}")
    await call.answer()


# ---------------- MOCK UMUMIY BAZA ----------------

@router.message(F.text == "🧩 Mock baza (AI/Qoʻlda/DOCX)")
async def mock_bank_menu(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "🧩 Mock umumiy bazasi — AI (manba + format), Qoʻlda, DOCX va boshqaruv:",
        reply_markup=mock_admin_kb(),
    )


@router.callback_query(F.data == "mb_stats")
async def cb_mb_stats(call: CallbackQuery):
    async with db_pool.acquire() as conn:
        s = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='specialty'")
        st = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='standard'")
        p = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE category='pedagogy'")
        appr = await conn.fetchval("SELECT COUNT(*) FROM mock_bank WHERE is_approved=TRUE")
    await call.answer(f"Mutax:{s} | Standart:{st} | Ped:{p} | Tasdiq:{appr}", show_alert=True)


@router.callback_query(F.data.startswith("mb_purge_ask:"))
async def cb_mb_purge_ask(call: CallbackQuery):
    target = call.data.split(":")[1]
    await call.message.edit_text(f"⚠️ {target} mock savollar oʻchirilsinmi?", reply_markup=mock_purge_confirm_kb(target))
    await call.answer()


@router.callback_query(F.data == "mb_purge_no")
async def cb_mb_purge_no(call: CallbackQuery):
    await call.message.edit_text("Bekor qilindi.", reply_markup=mock_admin_kb())
    await call.answer()


@router.callback_query(F.data.startswith("mb_purge_yes:"))
async def cb_mb_purge_yes(call: CallbackQuery):
    target = call.data.split(":")[1]
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            if target == "docx":
                deleted = await conn.fetchval("WITH d AS (DELETE FROM mock_bank WHERE source='docx' RETURNING 1) SELECT COUNT(*) FROM d")
            elif target == "ai":
                deleted = await conn.fetchval("WITH d AS (DELETE FROM mock_bank WHERE source='ai' RETURNING 1) SELECT COUNT(*) FROM d")
            else:
                deleted = await conn.fetchval("WITH d AS (DELETE FROM mock_bank RETURNING 1) SELECT COUNT(*) FROM d")
                await conn.execute("DELETE FROM user_mock_seen_questions")
    await call.message.edit_text(f"🗑 Oʻchirildi: {deleted} ta", reply_markup=mock_admin_kb())
    await call.answer()


@router.callback_query(F.data.startswith("mb_list:"))
async def cb_mb_list(call: CallbackQuery):
    offset = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, category, source, format_type, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved FROM mock_bank ORDER BY id DESC LIMIT 5 OFFSET $1",
            offset,
        )
    if not rows:
        await call.answer("📭 Boshqa mock savol yoʻq.", show_alert=True)
        return
    await call.answer()
    for idx, r in enumerate(rows, 1):
        num = offset + idx
        st = "✅" if r["is_approved"] else "⏳"
        await call.message.answer(
            f"{num}. (ID:{r['id']}) {st} | {r['category']} | {r['format_type']} | {r['source']}\n"
            f"{r['question_text']}\nA) {r['option_a']}\nB) {r['option_b']}\nC) {r['option_c']}\nD) {r['option_d']}\nJavob: {r['correct_option']}",
            reply_markup=mock_question_manage_kb(r["id"], r["is_approved"]),
        )
    await call.message.answer(
        "Sahifalash:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="➡️ Keyingi 5 ta", callback_data=f"mb_list:{offset + 5}")]]
        ),
    )


@router.callback_query(F.data.startswith("mq_approve:"))
async def cb_mq_approve(call: CallbackQuery):
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE mock_bank SET is_approved=TRUE WHERE id=$1", q_id)
    await call.answer("✅ Tasdiqlandi!")
    await call.message.edit_reply_markup(reply_markup=mock_question_manage_kb(q_id, True))


@router.callback_query(F.data.startswith("mq_unapprove:"))
async def cb_mq_unapprove(call: CallbackQuery):
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE mock_bank SET is_approved=FALSE WHERE id=$1", q_id)
    await call.answer("⏸ Qoralamaga qaytarildi")
    await call.message.edit_reply_markup(reply_markup=mock_question_manage_kb(q_id, False))


@router.callback_query(F.data.startswith("mq_del:"))
async def cb_mq_del(call: CallbackQuery):
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM mock_bank WHERE id=$1", q_id)
    await call.message.edit_text(f"🗑 Mock savol (ID:{q_id}) oʻchirildi.")
    await call.answer()


@router.callback_query(F.data.startswith("mq_edit_txt:"))
async def cb_mq_edit_txt(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_mq_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_mq_edit_text)
    await call.message.answer("✏️ Yangi savol matni:")
    await call.answer()


@router.message(AdminStates.waiting_mq_edit_text)
async def save_mq_edit_text(message: Message, state: FSMContext):
    q_id = (await state.get_data())["edit_mq_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE mock_bank SET question_text=$1 WHERE id=$2", (message.text or "").strip(), q_id)
    await state.clear()
    await message.answer(f"✅ ID:{q_id} matni yangilandi.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("mq_edit_opt:"))
async def cb_mq_edit_opt(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_mq_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_mq_edit_options)
    await call.message.answer("🔤 4 qatorda variantlar:")
    await call.answer()


@router.message(AdminStates.waiting_mq_edit_options)
async def save_mq_edit_options(message: Message, state: FSMContext):
    lines = [re.sub(r"^[ABCD]\s*[\)\.\:]\s*", "", ln.strip(), flags=re.I) for ln in (message.text or "").splitlines() if ln.strip()]
    if len(lines) != 4:
        return
    q_id = (await state.get_data())["edit_mq_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE mock_bank SET option_a=$1,option_b=$2,option_c=$3,option_d=$4 WHERE id=$5", lines[0], lines[1], lines[2], lines[3], q_id)
    await state.clear()
    await message.answer(f"✅ ID:{q_id} variantlari yangilandi.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("mq_edit_ans:"))
async def cb_mq_edit_ans(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_mq_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_mq_edit_answer)
    await call.message.answer("🎯 Javob (A/B/C/D):")
    await call.answer()


@router.message(AdminStates.waiting_mq_edit_answer)
async def save_mq_edit_answer(message: Message, state: FSMContext):
    ans = (message.text or "").strip().upper()
    if ans not in ("A", "B", "C", "D"):
        return
    q_id = (await state.get_data())["edit_mq_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE mock_bank SET correct_option=$1 WHERE id=$2", ans, q_id)
    await state.clear()
    await message.answer(f"✅ ID:{q_id} javobi -> {ans}.", reply_markup=admin_menu())


@router.callback_query(F.data == "mb_ai_cat")
async def cb_mb_ai_cat(call: CallbackQuery):
    await call.message.edit_text("🤖 AI mock savol kategoriyasini tanlang:", reply_markup=mock_category_kb("mb_aic"))
    await call.answer()


@router.callback_query(F.data.startswith("mb_aic:"))
async def cb_mb_aic(call: CallbackQuery, state: FSMContext):
    await state.update_data(mb_cat=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_mock_ai_format)
    await call.message.edit_text("📐 Test formatini tanlang:", reply_markup=mock_format_kb("mb_aif"))
    await call.answer()


@router.callback_query(F.data.startswith("mb_aif:"))
async def cb_mb_aif(call: CallbackQuery, state: FSMContext):
    await state.update_data(mb_fmt=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_mock_ai_difficulty)
    await call.message.edit_text("📊 Qiyinlik darajasini tanlang:", reply_markup=difficulty_kb("mb_aid"))
    await call.answer()


@router.callback_query(F.data.startswith("mb_aid:"))
async def cb_mb_aid(call: CallbackQuery, state: FSMContext):
    await state.update_data(mb_diff=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_mock_ai_count)
    await call.message.edit_text("🔢 Nechta mock savol yaratilsin? (1–15)")
    await call.answer()


@router.message(AdminStates.waiting_mock_ai_count)
async def save_mb_ai_count(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= 15):
        await message.answer("❗ 1 dan 15 gacha son kiriting.")
        return
    data = await state.get_data()
    cat = data["mb_cat"]
    fmt = data.get("mb_fmt", "mixed")
    diff = data.get("mb_diff", "medium")

    async with db_pool.acquire() as conn:
        spec_rows = await conn.fetch("SELECT extracted_text FROM mock_resources WHERE kind='spec' ORDER BY id DESC LIMIT 3")
        src_rows = await conn.fetch("SELECT extracted_text FROM mock_resources WHERE kind=$1 ORDER BY id DESC LIMIT 5", cat)
        rules = await get_ai_rules(conn)

    spec_text = "\n\n".join(r["extracted_text"] for r in spec_rows if r["extracted_text"])
    src_text = "\n\n".join(r["extracted_text"] for r in src_rows if r["extracted_text"])

    msg = await message.answer("⏳ Spetsifikatsiya, manbalar va sizning AI koʻrsatmalaringiz asosida savollar tuzilmoqda...")
    try:
        qs = await generate_mock_ai_questions(cat, fmt, diff, int(raw), spec_text, src_text, rules)
    except Exception as e:
        await state.clear()
        await msg.edit_text(f"❌ Xato: {e}")
        return

    async with db_pool.acquire() as conn:
        for q in qs:
            await conn.execute(
                "INSERT INTO mock_bank (category, source, format_type, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved) VALUES ($1,'ai',$2,$3,$4,$5,$6,$7,$8,FALSE)",
                cat, fmt, q["question_text"], q["option_a"], q["option_b"], q["option_c"], q["option_d"], q["correct_option"],
            )
    await state.clear()
    await msg.edit_text(
        f"✅ {len(qs)} ta AI mock savol qoralama holatda qoʻshildi ({cat}, {MOCK_FORMAT_LABELS.get(fmt, fmt)}).\n"
        "📋 Mock savollarni koʻrish orqali tekshirib tasdiqlang."
    )


@router.callback_query(F.data == "mb_man_cat")
async def cb_mb_man_cat(call: CallbackQuery):
    await call.message.edit_text("✍️ Qoʻlda mock savol kategoriyasini tanlang:", reply_markup=mock_category_kb("mb_mc"))
    await call.answer()


@router.callback_query(F.data.startswith("mb_mc:"))
async def cb_mb_mc(call: CallbackQuery, state: FSMContext):
    await state.update_data(mb_cat=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_mock_manual_text)
    await call.message.edit_text("✍️ Savolni A)–D) va Javob: B formatida yuboring:")
    await call.answer()


@router.message(AdminStates.waiting_mock_manual_text)
async def save_mb_manual(message: Message, state: FSMContext):
    parsed = parse_manual_question(message.text or "")
    if not parsed:
        await message.answer("❗ Format notoʻgʻri.")
        return
    cat = (await state.get_data())["mb_cat"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO mock_bank (category, source, format_type, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved) VALUES ($1,'manual','mixed',$2,$3,$4,$5,$6,$7,TRUE)",
            cat, parsed["question_text"], parsed["option_a"], parsed["option_b"], parsed["option_c"], parsed["option_d"], parsed["correct_option"],
        )
    await state.clear()
    await message.answer("✅ Mock savol qoʻshildi.", reply_markup=admin_menu())


@router.callback_query(F.data == "mb_docx_cat")
async def cb_mb_docx_cat(call: CallbackQuery):
    await call.message.edit_text("📄 .docx fayl qaysi mock kategoriyaga tushsin?", reply_markup=mock_category_kb("mb_dc"))
    await call.answer()


@router.callback_query(F.data.startswith("mb_dc:"))
async def cb_mb_dc(call: CallbackQuery, state: FSMContext):
    await state.update_data(mb_cat=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_mock_docx)
    await call.message.edit_text("📄 Endi .docx faylni yuboring (qoralama sifatida yuklanadi):")
    await call.answer()


@router.message(AdminStates.waiting_mock_docx)
async def save_mb_docx(message: Message, state: FSMContext, bot: Bot):
    if not message.document or not (message.document.file_name or "").lower().endswith(".docx"):
        await message.answer("❗ Faqat .docx fayl yuklang.")
        return
    msg = await message.answer("⏳ Word fayl oʻqilmoqda...")
    f = await bot.get_file(message.document.file_id)
    buf = io.BytesIO()
    await bot.download_file(f.file_path, buf)
    qs = await asyncio.to_thread(extract_docx_questions, buf.getvalue())
    if not qs:
        await msg.edit_text("❗ Fayldan toʻgʻri savol topilmadi.")
        return
    cat = (await state.get_data())["mb_cat"]
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            for q in qs:
                await conn.execute(
                    "INSERT INTO mock_bank (category, source, format_type, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved) VALUES ($1,'docx','mixed',$2,$3,$4,$5,$6,$7,FALSE)",
                    cat, q["question_text"], q["option_a"], q["option_b"], q["option_c"], q["option_d"], q["correct_option"],
                )
    await state.clear()
    await msg.edit_text(f"✅ {len(qs)} ta savol qoralama holatda yuklandi.")


# ---------------- KITOB & MAVZU ----------------

@router.message(F.text == "📖 Kitob qoʻshish")
async def admin_add_book_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=d["title"], callback_data=f"adm_dir:{d['id']}")] for d in dirs])
    await message.answer("🧭 Yoʻnalishni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("adm_dir:"))
async def cb_admin_select_dir(call: CallbackQuery, state: FSMContext):
    await state.update_data(direction_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_book_input)
    await call.message.edit_text("📖 Kitob faylini (PDF/DOCX/DOC) yuboring yoki nomini yozing.")
    await call.answer()


@router.message(AdminStates.waiting_book_input)
async def admin_add_book_save(message: Message, state: FSMContext):
    dir_id = (await state.get_data()).get("direction_id")
    file_id = file_name = None
    if message.document:
        file_name = message.document.file_name or "kitob.pdf"
        if not file_name.lower().endswith(ALLOWED_BOOK_EXTENSIONS):
            return
        file_id = message.document.file_id
        title = (message.caption or "").strip() or file_name.rsplit(".", 1)[0]
    else:
        title = (message.text or "").strip()
        if not title:
            return
    async with db_pool.acquire() as conn:
        b_id = await conn.fetchval("INSERT INTO books (direction_id, title, file_id, file_name) VALUES ($1,$2,$3,$4) RETURNING id", dir_id, title, file_id, file_name)
    await state.clear()
    await message.answer(f"✅ Kitob saqlandi: {title} ({b_id})", reply_markup=admin_menu())


@router.message(F.text == "📌 Mavzu qoʻshish")
async def admin_add_topic_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        books = await conn.fetch("SELECT id, title FROM books ORDER BY id DESC LIMIT 20")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"{i}. {b['title'][:40]}", callback_data=f"adm_book:{b['id']}")] for i, b in enumerate(books, 1)])
    await message.answer("📚 Kitobni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("adm_book:"))
async def cb_admin_select_book(call: CallbackQuery, state: FSMContext):
    await state.update_data(book_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_topic_input)
    await call.message.edit_text("📌 Mavzu nomini yuboring:")
    await call.answer()


@router.message(AdminStates.waiting_topic_input)
async def admin_add_topic_save(message: Message, state: FSMContext):
    title = (message.text or "").strip()
    if not title:
        return
    b_id = (await state.get_data())["book_id"]
    async with db_pool.acquire() as conn:
        t_id = await conn.fetchval("INSERT INTO topics (book_id, title) VALUES ($1,$2) RETURNING id", b_id, title)
    await state.clear()
    await message.answer(f"✅ Mavzu qoʻshildi: {title} ({t_id})", reply_markup=admin_menu())


@router.message(F.text == "📚 Kitoblarim")
async def admin_list_books(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT b.id, b.title, COALESCE(d.title,'Boshqa') AS dir_title "
            "FROM books b LEFT JOIN directions d ON d.id=b.direction_id "
            "ORDER BY b.id DESC LIMIT 20"
        )
    if not rows:
        await message.answer("📭 books jadvalida kitob topilmadi.")
        return
    for idx, r in enumerate(rows, 1):
        await message.answer(
            f"{idx}. [ID:{r['id']}] | 🧭 {r['dir_title']} | {r['title']}",
            reply_markup=book_delete_kb(r["id"]),
        )


@router.callback_query(F.data.startswith("del_book_ask:"))
async def cb_del_book_ask(call: CallbackQuery):
    await call.message.edit_reply_markup(reply_markup=book_confirm_kb(int(call.data.split(":")[1])))
    await call.answer()


@router.callback_query(F.data.startswith("del_book_no:"))
async def cb_del_book_no(call: CallbackQuery):
    await call.message.edit_reply_markup(reply_markup=book_delete_kb(int(call.data.split(":")[1])))
    await call.answer()


@router.callback_query(F.data.startswith("del_book_yes:"))
async def cb_del_book_yes(call: CallbackQuery):
    b_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        title = await conn.fetchval("DELETE FROM books WHERE id=$1 RETURNING title", b_id)
    await call.message.edit_text(f"🗑 Oʻchirildi: {title or b_id}")
    await call.answer()


# ---------------- AI & QO'LDA MAVZULI SAVOL ----------------

@router.message(F.text == "🤖 AI savol yaratish")
async def ai_q_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"ai_dir:{d['id']}")] for d in dirs])
    await message.answer("🤖 Yoʻnalishni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("ai_dir:"))
async def cb_ai_dir(call: CallbackQuery):
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT sort_order FROM directions WHERE id=$1", dir_id)
        books = await conn.fetch("SELECT id, title FROM books WHERE direction_id=$1 OR ($2 AND direction_id IS NULL) ORDER BY id", dir_id, bool(d_row and d_row["sort_order"] == 99))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"📚 {b['title'][:40]}", callback_data=f"ai_book:{b['id']}")] for b in books])
    await call.message.edit_text("📚 Kitobni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("ai_book:"))
async def cb_ai_book(call: CallbackQuery):
    book_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id=$1 ORDER BY id", book_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"📌 {t['title'][:40]}", callback_data=f"ai_t:{t['id']}")] for t in topics])
    await call.message.edit_text("📌 Mavzuni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("ai_t:"))
async def cb_ai_topic(call: CallbackQuery, state: FSMContext):
    await state.update_data(topic_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_ai_difficulty)
    await call.message.edit_text("📊 Qiyinlik darajasini tanlang:", reply_markup=difficulty_kb("ai_diff"))
    await call.answer()


@router.callback_query(F.data.startswith("ai_diff:"))
async def cb_ai_diff(call: CallbackQuery, state: FSMContext):
    await state.update_data(difficulty=call.data.split(":")[1])
    await state.set_state(AdminStates.waiting_ai_count)
    await call.message.edit_text("🔢 Nechta savol yaratilsin? (1–10)")
    await call.answer()


@router.message(AdminStates.waiting_ai_count)
async def ai_q_generate(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= 10):
        return
    data = await state.get_data()
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT t.title AS topic_title, COALESCE(b.title,'Psixologiya') AS book_title FROM topics t LEFT JOIN books b ON b.id=t.book_id WHERE t.id=$1", data["topic_id"])
        rules = await get_ai_rules(conn)
    msg = await message.answer("⏳ Gemini sizning koʻrsatmalaringiz asosida savollar tayyorlamoqda...")
    try:
        qs = await generate_ai_questions(row["book_title"], row["topic_title"], int(raw), data.get("difficulty", "medium"), rules)
    except Exception as e:
        await state.clear()
        await msg.edit_text(f"❌ Xato: {e}")
        return
    async with db_pool.acquire() as conn:
        for q in qs:
            await conn.execute(
                "INSERT INTO questions (topic_id, category, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved) VALUES ($1,'specialty',$2,$3,$4,$5,$6,$7,FALSE)",
                data["topic_id"], q["question_text"], q["option_a"], q["option_b"], q["option_c"], q["option_d"], q["correct_option"],
            )
    await state.clear()
    await msg.edit_text(f"✅ {len(qs)} ta qoralama saqlandi.")


@router.message(F.text == "✍️ Qoʻlda savol qoʻshish")
async def manual_q_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"mq_dir:{d['id']}")] for d in dirs])
    await message.answer("✍️ Yoʻnalishni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("mq_dir:"))
async def cb_mq_dir(call: CallbackQuery):
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT sort_order FROM directions WHERE id=$1", dir_id)
        books = await conn.fetch("SELECT id, title FROM books WHERE direction_id=$1 OR ($2 AND direction_id IS NULL) ORDER BY id", dir_id, bool(d_row and d_row["sort_order"] == 99))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"📚 {b['title'][:40]}", callback_data=f"mq_book:{b['id']}")] for b in books])
    await call.message.edit_text("📚 Kitobni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("mq_book:"))
async def cb_mq_book(call: CallbackQuery):
    book_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id=$1 ORDER BY id", book_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"📌 {t['title'][:40]}", callback_data=f"mq_t:{t['id']}")] for t in topics])
    await call.message.edit_text("📌 Mavzuni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("mq_t:"))
async def cb_mq_topic(call: CallbackQuery, state: FSMContext):
    await state.update_data(topic_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_manual_q_text)
    await call.message.edit_text("✍️ Savolni A)–D) va Javob: B formatida yuboring:")
    await call.answer()


@router.message(AdminStates.waiting_manual_q_text)
async def manual_q_save(message: Message, state: FSMContext):
    parsed = parse_manual_question(message.text or "")
    if not parsed:
        return
    t_id = (await state.get_data())["topic_id"]
    async with db_pool.acquire() as conn:
        q_id = await conn.fetchval(
            "INSERT INTO questions (topic_id, category, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved) VALUES ($1,'specialty',$2,$3,$4,$5,$6,$7,TRUE) RETURNING id",
            t_id, parsed["question_text"], parsed["option_a"], parsed["option_b"], parsed["option_c"], parsed["option_d"], parsed["correct_option"],
        )
    await state.clear()
    await message.answer(f"✅ Qoʻshildi (ID:{q_id}).", reply_markup=admin_menu())


# ---------------- SAVOLLAR BAZASI ----------------

@router.message(F.text == "📝 Savollar bazasi")
async def list_questions_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT q.id, q.question_text, q.option_a, q.option_b, q.option_c, q.option_d, q.correct_option, q.is_approved, "
            "COALESCE(t.title,'Mavzusiz') AS topic_title "
            "FROM questions q LEFT JOIN topics t ON t.id=q.topic_id "
            "ORDER BY q.is_approved ASC, q.id ASC LIMIT 10"
        )
    if not rows:
        await message.answer("📭 Savollar bazasi boʻsh.")
        return
    for idx, r in enumerate(rows, 1):
        st = "✅" if r["is_approved"] else "⏳"
        await message.answer(
            f"{idx}. {st} 📌 {r['topic_title']} (ID:{r['id']})\n{r['question_text']}\nA) {r['option_a']}\nB) {r['option_b']}\nC) {r['option_c']}\nD) {r['option_d']}\nJavob: {r['correct_option']}",
            reply_markup=question_manage_kb(r["id"], r["is_approved"]),
        )


@router.callback_query(F.data.startswith("q_approve:"))
async def cb_q_approve(call: CallbackQuery):
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET is_approved=TRUE WHERE id=$1", q_id)
    await call.answer("✅ Tasdiqlandi!")
    await call.message.edit_reply_markup(reply_markup=question_manage_kb(q_id, True))


@router.callback_query(F.data.startswith("q_del:"))
async def cb_q_del(call: CallbackQuery):
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM questions WHERE id=$1", q_id)
    await call.message.edit_text(f"🗑 Oʻchirildi (ID:{q_id}).")
    await call.answer()


@router.callback_query(F.data.startswith("q_edit_txt:"))
async def cb_q_edit_txt(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_text)
    await call.message.answer("✏️ Yangi savol matni:")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_text)
async def save_edit_q_text(message: Message, state: FSMContext):
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET question_text=$1 WHERE id=$2", (message.text or "").strip(), q_id)
    await state.clear()
    await message.answer("✅ Yangilandi.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("q_edit_opt:"))
async def cb_q_edit_opt(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_options)
    await call.message.answer("🔤 4 qatorda variantlar:")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_options)
async def save_edit_q_options(message: Message, state: FSMContext):
    lines = [re.sub(r"^[ABCD]\s*[\)\.\:]\s*", "", ln.strip(), flags=re.I) for ln in (message.text or "").splitlines() if ln.strip()]
    if len(lines) != 4:
        return
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET option_a=$1,option_b=$2,option_c=$3,option_d=$4 WHERE id=$5", lines[0], lines[1], lines[2], lines[3], q_id)
    await state.clear()
    await message.answer("✅ Variantlar yangilandi.", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("q_edit_ans:"))
async def cb_q_edit_ans(call: CallbackQuery, state: FSMContext):
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_answer)
    await call.message.answer("🎯 Javob (A/B/C/D):")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_answer)
async def save_edit_q_answer(message: Message, state: FSMContext):
    ans = (message.text or "").strip().upper()
    if ans not in ("A", "B", "C", "D"):
        return
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET correct_option=$1 WHERE id=$2", ans, q_id)
    await state.clear()
    await message.answer("✅ Javob yangilandi.", reply_markup=admin_menu())


# ---------------- KREDIT & E'LON ----------------

@router.message(F.text == "🎟 Kredit berish")
async def admin_credit_start(message: Message, state: FSMContext):
    if is_admin(message.from_user.id):
        await state.set_state(AdminStates.waiting_credit_input)
        await message.answer("🎟 user_id kredit_soni")


@router.message(AdminStates.waiting_credit_input)
async def admin_credit_save(message: Message, state: FSMContext):
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or not parts[0].isdigit():
        return
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("UPDATE users SET mock_credits=GREATEST(0,mock_credits+$1) WHERE user_id=$2 RETURNING mock_credits", int(parts[1]), int(parts[0]))
    await state.clear()
    await message.answer(f"✅ Balans: {row['mock_credits'] if row else 0}", reply_markup=admin_menu())


@router.message(F.text == "📢 Eʼlon yuborish")
async def admin_broadcast_start(message: Message, state: FSMContext):
    if is_admin(message.from_user.id):
        await state.set_state(AdminStates.waiting_broadcast)
        await message.answer("📢 Eʼlon matni:")


@router.message(AdminStates.waiting_broadcast)
async def admin_broadcast_send(message: Message, state: FSMContext, bot: Bot):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE COALESCE(is_blocked,FALSE)=FALSE")
    sent = 0
    for r in rows:
        try:
            await bot.send_message(r["user_id"], message.text or "")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await state.clear()
    await message.answer(f"📢 Yuborildi: {sent}", reply_markup=admin_menu())


# ---------------- USER ACTIONS ----------------

@router.message(F.text == "🎁 Hamkasb taklif qilish")
async def referral_info(message: Message, bot: Bot):
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{message.from_user.id}"
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT referral_count, mock_credits FROM users WHERE user_id=$1", message.from_user.id)
    await message.answer(f"🔗 {link}\n👥 Referallar: {row['referral_count'] if row else 0}\n🎟 Kredit: {row['mock_credits'] if row else 0}")


@router.message(F.text == "📊 Natijalarim")
async def my_stats(message: Message):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT referral_count, mock_credits FROM users WHERE user_id=$1", message.from_user.id)
        seen = await conn.fetchval("SELECT COUNT(*) FROM user_mock_seen_questions WHERE user_id=$1", message.from_user.id)
    await message.answer(f"👥 Referallar: {row['referral_count'] if row else 0}\n🎟 Kredit: {row['mock_credits'] if row else 0}\n🧠 Yechilgan mock savollar: {seen}")


# ---------------- MAVZULI & MOCK TESTLAR ----------------

@router.message(F.text == "📚 Mavzuli testlar")
async def topic_directions(message: Message, bot: Bot):
    if not await is_subscribed(bot, message.from_user.id):
        await send_sub_required(message)
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")] for d in dirs])
    await message.answer("🧭 Yoʻnalishni tanlang:", reply_markup=kb)


@router.callback_query(F.data == "back_dirs")
async def cb_back_dirs(call: CallbackQuery):
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")] for d in dirs])
    await call.message.edit_text("🧭 Yoʻnalishni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("dir:"))
async def cb_direction_books(call: CallbackQuery):
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT title, sort_order FROM directions WHERE id=$1", dir_id)
        books = await conn.fetch("SELECT id, title FROM books WHERE direction_id=$1 OR ($2 AND direction_id IS NULL) ORDER BY id", dir_id, bool(d_row and d_row["sort_order"] == 99))
    if not books:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")]])
        await call.message.edit_text(f"🧭 {d_row['title']} — kitob yoʻq.", reply_markup=kb)
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"📚 {b['title']}", callback_data=f"book:{b['id']}:{dir_id}")] for b in books]
    rows.append([InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")])
    await call.message.edit_text(f"🧭 {d_row['title']} — kitob:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.startswith("book:"))
async def cb_book_topics(call: CallbackQuery):
    _, b_s, d_s = call.data.split(":")
    b_id, d_id = int(b_s), int(d_s)
    async with db_pool.acquire() as conn:
        b_title = await conn.fetchval("SELECT title FROM books WHERE id=$1", b_id)
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id=$1 ORDER BY id", b_id)
    if not topics:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{d_id}")]])
        await call.message.edit_text(f"📚 {b_title} — mavzu yoʻq.", reply_markup=kb)
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"📌 {t['title']}", callback_data=f"start_topic:{t['id']}")] for t in topics]
    rows.append([InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{d_id}")])
    await call.message.edit_text(f"📚 {b_title} — mavzu:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


async def finish_session_and_report(message: Message, user_id: int, sess: dict, edit: bool = False):
    score = sess["score"]
    total = len(sess["questions"])
    percent = round((score / total) * 100) if total else 0
    answers_log = sess.get("answers", [])
    if sess["mode"] == "mock":
        seen_ids = [q["id"] for q in sess["questions"] if q.get("id")]
        async with db_pool.acquire() as conn:
            async with conn.transaction():
                if sess.get("session_id"):
                    await conn.execute("UPDATE mock_sessions SET finished_at=NOW(), score=$1, status='finished' WHERE id=$2", score, sess["session_id"])
                for qid in seen_ids:
                    await conn.execute("INSERT INTO user_mock_seen_questions (user_id, mock_question_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", user_id, qid)
    active_sessions.pop(user_id, None)
    summary = f"🏁 Test yakunlandi!\n✅ Toʻgʻri javoblar: {score} / {total} ({percent}%)"
    await (message.edit_text(summary) if edit else message.answer(summary))
    if sess["mode"] == "mock" and answers_log:
        lines = ["📋 Javoblar roʻyxati:"]
        for i, item in enumerate(answers_log, 1):
            lines.append(f"{i}. {'✅' if item['is_correct'] else '❌'} Siz: {item['chosen']}" + ("" if item["is_correct"] else f" | Toʻgʻri: {item['correct']}"))
        await send_long_text(message, "\n".join(lines))
        wait_msg = await message.answer("🤖 AI xatolarni tahlil qilmoqda...")
        try:
            ai_text = await generate_mock_ai_feedback(answers_log, score, total)
            await wait_msg.delete()
            await send_long_text(message, f"🧠 AI tahlili va tavsiyalar:\n\n{ai_text}")
        except Exception as e:
            await wait_msg.edit_text(f"❗ AI xatosi: {e}")


async def send_question(message: Message, user_id: int, edit: bool = False):
    sess = active_sessions.get(user_id)
    if not sess:
        return
    idx = sess["index"]
    qs = sess["questions"]
    if idx >= len(qs):
        await finish_session_and_report(message, user_id, sess, edit=edit)
        return
    q = qs[idx]
    header = f"❓ Savol {idx + 1} / {len(qs)}"
    if sess["mode"] == "mock" and sess.get("expires_at"):
        rem_min = math.ceil(max(0, (sess["expires_at"] - datetime.utcnow()).total_seconds()) / 60)
        header += f"  |  ⏳ Qolgan vaqt: {rem_min} daq."
    text = f"{header}\n\n{q['question_text']}\n\nA) {q['option_a']}\nB) {q['option_b']}\nC) {q['option_c']}\nD) {q['option_d']}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=c, callback_data=f"ans:{idx}:{c}") for c in ("A", "B", "C", "D")]])
    await (message.edit_text(text, reply_markup=kb) if edit else message.answer(text, reply_markup=kb))


@router.callback_query(F.data.startswith("start_topic:"))
async def cb_start_topic(call: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, call.from_user.id):
        await call.answer("❗ Obuna boʻling.", show_alert=True)
        return
    t_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT question_text, option_a, option_b, option_c, option_d, correct_option FROM questions WHERE topic_id=$1 AND is_approved=TRUE ORDER BY id", t_id)
    if not rows:
        await call.answer("❗ Tasdiqlangan test yoʻq.", show_alert=True)
        return
    active_sessions[call.from_user.id] = {"mode": "topic", "questions": [dict(r) for r in rows], "index": 0, "score": 0, "answers": []}
    await call.answer()
    await send_question(call.message, call.from_user.id, edit=True)


@router.message(F.text == "📝 Mock test (50/75)")
async def start_mock_test(message: Message, bot: Bot):
    user_id = message.from_user.id
    if not await is_subscribed(bot, user_id):
        await send_sub_required(message)
        return
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchrow("UPDATE users SET mock_credits=mock_credits-1 WHERE user_id=$1 AND mock_credits>0 RETURNING mock_credits", user_id)
            if not updated:
                await message.answer(f"🎟 Kredit yetarli emas. Har {REFERRALS_FOR_MOCK_CREDIT} ta referal = +1 kredit.")
                return
            spec = await conn.fetch("SELECT id, question_text, option_a, option_b, option_c, option_d, correct_option FROM mock_bank WHERE is_approved=TRUE AND category='specialty' AND id NOT IN (SELECT mock_question_id FROM user_mock_seen_questions WHERE user_id=$1) ORDER BY RANDOM() LIMIT 35", user_id)
            std = await conn.fetch("SELECT id, question_text, option_a, option_b, option_c, option_d, correct_option FROM mock_bank WHERE is_approved=TRUE AND category='standard' AND id NOT IN (SELECT mock_question_id FROM user_mock_seen_questions WHERE user_id=$1) ORDER BY RANDOM() LIMIT 5", user_id)
            ped = await conn.fetch("SELECT id, question_text, option_a, option_b, option_c, option_d, correct_option FROM mock_bank WHERE is_approved=TRUE AND category='pedagogy' AND id NOT IN (SELECT mock_question_id FROM user_mock_seen_questions WHERE user_id=$1) ORDER BY RANDOM() LIMIT 10", user_id)
            combined = [dict(r) for r in (*spec, *std, *ped)]
            if not combined:
                await conn.execute("UPDATE users SET mock_credits=mock_credits+1 WHERE user_id=$1", user_id)
                await message.answer("⏳ Siz uchun tasdiqlangan yangi mock savollar qolmagan. Kredit qaytarildi.")
                return
            session_id = await conn.fetchval("INSERT INTO mock_sessions (user_id, total_questions, status) VALUES ($1,$2,'in_progress') RETURNING id", user_id, len(combined))
    active_sessions[user_id] = {"mode": "mock", "session_id": session_id, "expires_at": datetime.utcnow() + timedelta(minutes=75), "questions": combined, "index": 0, "score": 0, "answers": []}
    await message.answer(f"📝 Mock test boshlandi! Yangi savollar: {len(combined)} ta | Vaqt: 75 daqiqa | Qolgan kredit: {updated['mock_credits']}")
    await send_question(message, user_id, edit=False)


@router.callback_query(F.data.startswith("ans:"))
async def cb_answer_question(call: CallbackQuery):
    user_id = call.from_user.id
    sess = active_sessions.get(user_id)
    if not sess:
        await call.answer("Sessiya topilmadi.", show_alert=True)
        return
    if sess["mode"] == "mock" and datetime.utcnow() > sess["expires_at"]:
        sess["index"] = len(sess["questions"])
        await call.answer("⏰ 75 daqiqa tugadi!", show_alert=True)
        await send_question(call.message, user_id, edit=True)
        return
    _, idx_s, chosen = call.data.split(":")
    idx = int(idx_s)
    if idx != sess["index"]:
        await call.answer("Bu savol oʻtgan.", show_alert=True)
        return
    q = sess["questions"][idx]
    correct = q["correct_option"].strip().upper()
    is_correct = chosen == correct
    if is_correct:
        sess["score"] += 1
    sess["answers"].append({"question": q["question_text"], "chosen": chosen, "correct": correct, "is_correct": is_correct})
    sess["index"] += 1
    await call.answer()
    await send_question(call.message, user_id, edit=True)


async def main():
    global db_pool
    if not BOT_TOKEN or not DATABASE_URL:
        raise RuntimeError("BOT_TOKEN yoki DATABASE_URL yoʻq")
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db(db_pool)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

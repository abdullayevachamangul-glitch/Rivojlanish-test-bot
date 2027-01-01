import asyncio
import json
import logging
import math
import os
import random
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

active_sessions: dict[int, dict] = {}


class AdminStates(StatesGroup):
    waiting_book_input = State()
    waiting_topic_input = State()
    waiting_credit_input = State()
    waiting_broadcast = State()

    # Qo'lda savol qo'shish
    waiting_manual_q_text = State()

    # AI savol yaratish
    waiting_ai_difficulty = State()
    waiting_ai_count = State()

    # Savolni tahrirlash
    waiting_edit_q_text = State()
    waiting_edit_q_options = State()
    waiting_edit_q_answer = State()


def is_admin(user_id: int | None) -> bool:
    return bool(user_id is not None and user_id in ADMIN_IDS)


async def init_db(pool: asyncpg.Pool):
    async with pool.acquire() as conn:
        await conn.execute(
            """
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


def sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📢 Kanalga aʼzo boʻlish",
                    url=f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👥 Guruhga qoʻshilish",
                    url=f"https://t.me/{REQUIRED_GROUP.lstrip('@')}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✅ Obunani tekshirish", callback_data="check_sub"
                )
            ],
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
            [KeyboardButton(text="📈 Statistika"), KeyboardButton(text="📖 Kitob qoʻshish")],
            [KeyboardButton(text="📌 Mavzu qoʻshish"), KeyboardButton(text="📚 Kitoblarim")],
            [KeyboardButton(text="🤖 AI savol yaratish"), KeyboardButton(text="✍️ Qoʻlda savol qoʻshish")],
            [KeyboardButton(text="📝 Savollar bazasi"), KeyboardButton(text="🎟 Kredit berish")],
            [KeyboardButton(text="📢 Eʼlon yuborish"), KeyboardButton(text="⬅️ Oddiy menyu")],
        ],
        resize_keyboard=True,
    )


def difficulty_kb(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🟢 Oson (boshlangʻich bilim)", callback_data=f"{prefix}:easy")],
            [InlineKeyboardButton(text="🟡 Oʻrta (tahliliy)", callback_data=f"{prefix}:medium")],
            [InlineKeyboardButton(text="🔴 Qiyin (situatsion / keys)", callback_data=f"{prefix}:hard")],
            [InlineKeyboardButton(text="🎯 Aralash (attestatsiya)", callback_data=f"{prefix}:mixed")],
        ]
    )


def book_delete_kb(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Oʻchirish", callback_data=f"del_book_ask:{book_id}")]
        ]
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
        ref_row = await conn.fetchrow(
            "SELECT user_id, referral_count FROM users WHERE user_id = $1 FOR UPDATE",
            ref_id,
        )
        if not ref_row:
            return False

        new_count = ref_row["referral_count"] + 1
        grant_credit = 1 if new_count % REFERRALS_FOR_MOCK_CREDIT == 0 else 0

        await conn.execute(
            """
            UPDATE users
            SET referral_count = $1, mock_credits = mock_credits + $2
            WHERE user_id = $3
            """,
            new_count,
            grant_credit,
            ref_id,
        )
        await conn.execute(
            "UPDATE users SET referral_claimed = TRUE WHERE user_id = $1",
            user_id,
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


def parse_manual_question(raw: str) -> dict | None:
    lines = [ln.strip() for ln in raw.strip().splitlines() if ln.strip()]
    if len(lines) < 6:
        return None

    ans_match = re.search(r"(?:javob|correct|answer)\s*[:\-]?\s*([ABCD])", lines[-1], re.I)
    if not ans_match:
        return None
    correct = ans_match.group(1).upper()
    opt_lines = lines[-5:-1]
    q_text = " ".join(lines[:-5]).strip()
    if not q_text:
        return None

    opts = {}
    for letter, line in zip(("A", "B", "C", "D"), opt_lines):
        cleaned = re.sub(rf"^{letter}\s*[\)\.\:]\s*", "", line, flags=re.I).strip()
        if not cleaned:
            return None
        opts[letter] = cleaned

    return {
        "question_text": q_text,
        "option_a": opts["A"],
        "option_b": opts["B"],
        "option_c": opts["C"],
        "option_d": opts["D"],
        "correct_option": correct,
    }


async def generate_ai_questions(
    book_title: str, topic_title: str, count: int, difficulty: str = "medium"
) -> list[dict]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY sozlanmagan.")

    from google import genai

    difficulty_map = {
        "easy": "OSON daraja: asosiy tushuncha, ta'rif va faktlarni eslab qolishga qaratilgan savollar.",
        "medium": "O'RTA daraja: tushunchalarni taqqoslash, farqlash va bog'liqligini tushunishga qaratilgan savollar.",
        "hard": (
            "QIYIN (akademik/situatsion) daraja: maktab va bog'cha psixologi amaliyotidagi real vaziyatlar (keys), "
            "muammoli holat tahlili va chuqur mantiqiy fikrlashni talab qiluvchi savollar."
        ),
        "mixed": "ARALASH attestatsiya darajasi: taxminan 30% oson, 40% o'rta va 30% qiyin situatsion (keys) savollar.",
    }
    diff_text = difficulty_map.get(difficulty, difficulty_map["medium"])

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = (
        f"Psixologiya attestatsiyasi uchun o'zbek tilida (lotin) {count} ta ko'p tanlovli test savoli tuz.\n"
        f"Kitob: {book_title}\n"
        f"Mavzu: {topic_title}\n"
        f"Qiyinlik darajasi: {diff_text}\n"
        "Qoidalar:\n"
        "- Har bir savolda 4 ta variant (A, B, C, D) bo'lsin.\n"
        "- Variantlar (chalg'ituvchi javoblar) to'g'ri javob bilan uzunligi va mazmuniy nozikligi bo'yicha bir xil bo'lsin.\n"
        "- Faqat JSON massiv qaytar: "
        '[{"question":"...","A":"...","B":"...","C":"...","D":"...","correct":"B"}]'
    )
    response = await asyncio.to_thread(
        client.models.generate_content,
        model=GEMINI_MODEL,
        contents=prompt,
    )
    raw_text = (response.text or "").strip()
    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I).strip()
    data = json.loads(raw_text)
    if not isinstance(data, list):
        raise ValueError("AI javobi massiv emas.")

    result = []
    for item in data:
        correct = str(item.get("correct", "A")).strip().upper()
        if correct not in ("A", "B", "C", "D"):
            correct = "A"
        q_txt = str(item.get("question", "")).strip()
        a, b, c, d = (
            str(item.get("A", "")).strip(),
            str(item.get("B", "")).strip(),
            str(item.get("C", "")).strip(),
            str(item.get("D", "")).strip(),
        )
        if q_txt and a and b and c and d:
            result.append(
                {
                    "question_text": q_txt,
                    "option_a": a,
                    "option_b": b,
                    "option_c": c,
                    "option_d": d,
                    "correct_option": correct,
                }
            )
    return result


async def generate_mock_ai_feedback(answers_log: list[dict], score: int, total: int) -> str:
    if not GEMINI_API_KEY:
        return "ℹ️ AI tahlili uchun GEMINI_API_KEY sozlanmagan."

    from google import genai

    wrong_items = [x for x in answers_log if not x["is_correct"]]
    if not wrong_items:
        return (
            "🎉 Ajoyib natija! Barcha savollarga toʻgʻri javob berdingiz. "
            "Attestatsiyaga tayyorgarligingiz yuqori darajada!"
        )

    # AI ga eng ko'pi bilan 15 ta xato savol yuborib, tez va aniq tahlil olamiz
    sample = wrong_items[:15]
    lines = []
    for i, item in enumerate(sample, 1):
        lines.append(
            f"{i}) Savol: {item['question']}\n"
            f"   Siz tanladingiz: {item['chosen']} ({item['chosen_text']})\n"
            f"   To'g'ri javob: {item['correct']} ({item['correct_text']})"
        )
    mistakes_text = "\n".join(lines)

    prompt = (
        "Sen tajribali psixologiya attestatsiyasi ekspertisan.\n"
        f"Test topshiruvchi {total} ta savoldan {score} tasiga to'g'ri javob berdi.\n"
        "Quyidagi xato javoblar bo'yicha o'zbek tilida (lotin) qisqa, tushunarli va amaliy tahlil yoz:\n"
        "1. Har bir xato savol uchun nima sababdan to'g'ri javob o'sha ekanini 1-2 jumlada izohla.\n"
        "2. Oxirida umumiy natijaga qarab attestatsiya uchun 3-4 ta aniq tavsiya ber.\n\n"
        f"{mistakes_text}"
    )
    client = genai.Client(api_key=GEMINI_API_KEY)
    response = await asyncio.to_thread(
        client.models.generate_content,
        model=GEMINI_MODEL,
        contents=prompt,
    )
    return (response.text or "").strip() or "Tahlil tayyorlab boʻlmadi."


# ---------------- START & SUBSCRIPTION ----------------

@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    user = message.from_user
    if not user:
        return

    parts = (message.text or "").split(maxsplit=1)
    ref_id = None
    if len(parts) == 2 and parts[1].startswith("ref_"):
        raw = parts[1].removeprefix("ref_")
        if raw.isdigit() and int(raw) != user.id:
            ref_id = int(raw)

    async with db_pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT user_id, referrer_id FROM users WHERE user_id = $1", user.id
        )
        if not existing:
            await conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, referrer_id)
                VALUES ($1, $2, $3, $4)
                """,
                user.id,
                user.username,
                user.full_name,
                ref_id,
            )
        elif existing["referrer_id"] is None and ref_id is not None:
            await conn.execute(
                "UPDATE users SET referrer_id = $1 WHERE user_id = $2",
                ref_id,
                user.id,
            )

        subscribed = await is_subscribed(bot, user.id)
        if subscribed:
            await claim_referral_if_eligible(conn, user.id)

    if not subscribed:
        await send_sub_required(message)
        return

    await message.answer(
        "✨ Assalomu alaykum! **Rivojlanish Maktabi Test** botiga xush kelibsiz.",
        parse_mode="Markdown",
        reply_markup=main_menu(user.id),
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot):
    subscribed = await is_subscribed(bot, call.from_user.id)
    if subscribed:
        async with db_pool.acquire() as conn:
            await claim_referral_if_eligible(conn, call.from_user.id)
        try:
            await call.message.edit_text("✅ Obuna tasdiqlandi! Referalingiz (agar boʻlsa) hisobga olindi.")
        except Exception:
            pass
        await call.message.answer(
            "🏠 Asosiy menyu:", reply_markup=main_menu(call.from_user.id)
        )
    else:
        await call.answer("❗ Hali kanal yoki guruhga aʼzo emassiz.", show_alert=True)


# ---------------- ADMIN PANEL ----------------

@router.message(Command("admin"))
@router.message(F.text == "🛠 Admin panel")
async def open_admin(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "🛠 **Admin boshqaruv paneli**\nKerakli boʻlimni tanlang:",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "⬅️ Oddiy menyu")
async def back_to_main(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🏠 Asosiy menyu:", reply_markup=main_menu(message.from_user.id))


@router.message(F.text == "📈 Statistika")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        users_cnt = await conn.fetchval("SELECT COUNT(*) FROM users")
        refs_sum = await conn.fetchval("SELECT COALESCE(SUM(referral_count), 0) FROM users")
        credits_sum = await conn.fetchval("SELECT COALESCE(SUM(mock_credits), 0) FROM users")
        books_cnt = await conn.fetchval("SELECT COUNT(*) FROM books")
        topics_cnt = await conn.fetchval("SELECT COUNT(*) FROM topics")
        q_total = await conn.fetchval("SELECT COUNT(*) FROM questions")
        q_approved = await conn.fetchval("SELECT COUNT(*) FROM questions WHERE is_approved = TRUE")

    await message.answer(
        "📈 **Bot statistikasi**\n\n"
        f"👤 Foydalanuvchilar: {users_cnt} ta\n"
        f"🔗 Jami referallar: {refs_sum} ta\n"
        f"🎟 Jami mock kreditlar: {credits_sum} ta\n"
        f"📚 Kitoblar: {books_cnt} ta\n"
        f"📌 Mavzular: {topics_cnt} ta\n"
        f"❓ Savollar: {q_total} ta (tasdiqlangan: {q_approved} ta)",
        parse_mode="Markdown",
    )


@router.message(F.text == "📖 Kitob qoʻshish")
async def admin_add_book_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=d["title"], callback_data=f"adm_dir:{d['id']}")]
            for d in dirs
        ]
    )
    await message.answer("🧭 Kitob qaysi **yoʻnalishga** tegishli?", parse_mode="Markdown", reply_markup=kb)


@router.callback_query(F.data.startswith("adm_dir:"))
async def cb_admin_select_dir(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    dir_id = int(call.data.split(":")[1])
    await state.update_data(direction_id=dir_id)
    await state.set_state(AdminStates.waiting_book_input)
    await call.message.edit_text(
        "📖 Kitob faylini (**PDF, DOCX yoki DOC**) yuboring yoki kitob nomini yozing."
    )
    await call.answer()


@router.message(AdminStates.waiting_book_input)
async def admin_add_book_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    direction_id = data.get("direction_id")

    file_id = None
    file_name = None
    if message.document:
        doc = message.document
        file_name = doc.file_name or "kitob.pdf"
        if not file_name.lower().endswith(ALLOWED_BOOK_EXTENSIONS):
            await message.answer("❗ Faqat PDF, DOCX yoki DOC fayl yuklang.")
            return
        file_id = doc.file_id
        title = (message.caption or "").strip() or file_name.rsplit(".", 1)[0]
    else:
        title = (message.text or "").strip()
        if not title:
            await message.answer("❗ Kitob nomini yozing yoki fayl yuboring.")
            return

    async with db_pool.acquire() as conn:
        book_id = await conn.fetchval(
            "INSERT INTO books (direction_id, title, file_id, file_name) VALUES ($1, $2, $3, $4) RETURNING id",
            direction_id,
            title,
            file_id,
            file_name,
        )
    await state.clear()
    await message.answer(
        f"✅ Kitob saqlandi: **{title}** (ID: `{book_id}`)",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📌 Mavzu qoʻshish")
async def admin_add_topic_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        books = await conn.fetch("SELECT id, title FROM books ORDER BY id DESC LIMIT 20")
    if not books:
        await message.answer("❗ Avval kitob qoʻshing.", reply_markup=admin_menu())
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{b['id']}. {b['title'][:40]}", callback_data=f"adm_book:{b['id']}")]
            for b in books
        ]
    )
    await message.answer("📚 Qaysi kitobga mavzu qoʻshamiz?", reply_markup=kb)


@router.callback_query(F.data.startswith("adm_book:"))
async def cb_admin_select_book(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    await state.update_data(book_id=book_id)
    await state.set_state(AdminStates.waiting_topic_input)
    await call.message.edit_text("📌 Mavzu nomini yuboring:")
    await call.answer()


@router.message(AdminStates.waiting_topic_input)
async def admin_add_topic_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("❗ Mavzu nomi boʻsh boʻlmasin.")
        return
    book_id = (await state.get_data()).get("book_id")
    async with db_pool.acquire() as conn:
        topic_id = await conn.fetchval(
            "INSERT INTO topics (book_id, title) VALUES ($1, $2) RETURNING id",
            book_id,
            title,
        )
    await state.clear()
    await message.answer(
        f"✅ Mavzu qoʻshildi: **{title}** (ID: `{topic_id}`)",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📚 Kitoblarim")
async def admin_list_books(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT b.id, b.title, b.file_name, COALESCE(d.title, 'Boshqa') AS dir_title
            FROM books b
            LEFT JOIN directions d ON d.id = b.direction_id
            ORDER BY b.id DESC LIMIT 20
            """
        )
    if not rows:
        await message.answer("📚 Hozircha kitob yoʻq.", reply_markup=admin_menu())
        return
    for r in rows:
        f_info = f" — `{r['file_name']}`" if r["file_name"] else ""
        await message.answer(
            f"ID: `{r['id']}` | 🧭 {r['dir_title']} | **{r['title']}**{f_info}",
            parse_mode="Markdown",
            reply_markup=book_delete_kb(r["id"]),
        )


@router.callback_query(F.data.startswith("del_book_ask:"))
async def cb_del_book_ask(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    await call.message.edit_reply_markup(reply_markup=book_confirm_kb(book_id))
    await call.answer()


@router.callback_query(F.data.startswith("del_book_no:"))
async def cb_del_book_no(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    await call.message.edit_reply_markup(reply_markup=book_delete_kb(book_id))
    await call.answer("Bekor qilindi")


@router.callback_query(F.data.startswith("del_book_yes:"))
async def cb_del_book_yes(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        deleted = await conn.fetchval("DELETE FROM books WHERE id = $1 RETURNING title", book_id)
    await call.message.edit_text(
        f"🗑 Oʻchirildi: **{deleted}**" if deleted else "❗ Topilmadi.",
        parse_mode="Markdown",
    )
    await call.answer()


# ---------------- AI SAVOL YARATISH (YO'NALISH → KITOB → MAVZU) ----------------

@router.message(F.text == "🤖 AI savol yaratish")
async def ai_q_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"ai_dir:{d['id']}")]
            for d in dirs
        ]
    )
    await message.answer("🤖 Avval **yoʻnalishni** tanlang:", parse_mode="Markdown", reply_markup=kb)


@router.callback_query(F.data.startswith("ai_dir:"))
async def cb_ai_dir(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT title, sort_order FROM directions WHERE id = $1", dir_id)
        is_other = bool(d_row and d_row["sort_order"] == 99)
        if is_other:
            books = await conn.fetch(
                "SELECT id, title FROM books WHERE direction_id = $1 OR direction_id IS NULL ORDER BY id",
                dir_id,
            )
        else:
            books = await conn.fetch("SELECT id, title FROM books WHERE direction_id = $1 ORDER BY id", dir_id)
    if not books:
        await call.answer("❗ Bu yoʻnalishda kitob yoʻq.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📚 {b['title'][:40]}", callback_data=f"ai_book:{b['id']}")]
            for b in books
        ]
    )
    await call.message.edit_text("📚 Endi **kitobni** tanlang:", parse_mode="Markdown", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("ai_book:"))
async def cb_ai_book(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id = $1 ORDER BY id", book_id)
    if not topics:
        await call.answer("❗ Bu kitobda mavzu yoʻq.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📌 {t['title'][:40]}", callback_data=f"ai_t:{t['id']}")]
            for t in topics
        ]
    )
    await call.message.edit_text("📌 **Mavzuni** tanlang:", parse_mode="Markdown", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("ai_t:"))
async def cb_ai_topic(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    topic_id = int(call.data.split(":")[1])
    await state.update_data(topic_id=topic_id, category="specialty")
    await state.set_state(AdminStates.waiting_ai_difficulty)
    await call.message.edit_text(
        "📊 Savollar qiyinlik darajasini tanlang:",
        reply_markup=difficulty_kb("ai_diff"),
    )
    await call.answer()


@router.callback_query(F.data.startswith("ai_diff:"))
async def cb_ai_diff(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    diff = call.data.split(":")[1]
    await state.update_data(difficulty=diff)
    await state.set_state(AdminStates.waiting_ai_count)
    await call.message.edit_text("🔢 Nechta savol yaratilsin? (1 dan 10 gacha son yozing)")
    await call.answer()


@router.message(AdminStates.waiting_ai_count)
async def ai_q_generate(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= 10):
        await message.answer("❗ 1 dan 10 gacha butun son kiriting.")
        return
    count = int(raw)
    data = await state.get_data()
    topic_id = data["topic_id"]
    category = data.get("category", "specialty")
    difficulty = data.get("difficulty", "medium")

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT t.title AS topic_title, COALESCE(b.title, 'Psixologiya') AS book_title
            FROM topics t
            LEFT JOIN books b ON b.id = t.book_id
            WHERE t.id = $1
            """,
            topic_id,
        )

    msg = await message.answer("⏳ Gemini savollar tayyorlamoqda...")
    try:
        qs = await generate_ai_questions(row["book_title"], row["topic_title"], count, difficulty)
    except Exception as e:
        await state.clear()
        await msg.edit_text(f"❌ AI xatosi: `{e}`", parse_mode="Markdown")
        return

    inserted = 0
    async with db_pool.acquire() as conn:
        for q in qs:
            await conn.execute(
                """
                INSERT INTO questions
                    (topic_id, category, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, FALSE)
                """,
                topic_id,
                category,
                q["question_text"],
                q["option_a"],
                q["option_b"],
                q["option_c"],
                q["option_d"],
                q["correct_option"],
            )
            inserted += 1

    await state.clear()
    await msg.edit_text(
        f"✅ {inserted} ta savol qoralama (tasdiqlanmagan) holatda saqlandi.\n"
        "Ularni **📝 Savollar bazasi** dan tekshirib tasdiqlang.",
        parse_mode="Markdown",
    )


# ---------------- QO'LDA SAVOL QO'SHISH (YO'NALISH → KITOB → MAVZU) ----------------

@router.message(F.text == "✍️ Qoʻlda savol qoʻshish")
async def manual_q_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"mq_dir:{d['id']}")]
            for d in dirs
        ]
    )
    await message.answer("✍️ Avval **yoʻnalishni** tanlang:", parse_mode="Markdown", reply_markup=kb)


@router.callback_query(F.data.startswith("mq_dir:"))
async def cb_mq_dir(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT title, sort_order FROM directions WHERE id = $1", dir_id)
        is_other = bool(d_row and d_row["sort_order"] == 99)
        if is_other:
            books = await conn.fetch(
                "SELECT id, title FROM books WHERE direction_id = $1 OR direction_id IS NULL ORDER BY id",
                dir_id,
            )
        else:
            books = await conn.fetch("SELECT id, title FROM books WHERE direction_id = $1 ORDER BY id", dir_id)
    if not books:
        await call.answer("❗ Bu yoʻnalishda kitob yoʻq.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📚 {b['title'][:40]}", callback_data=f"mq_book:{b['id']}")]
            for b in books
        ]
    )
    await call.message.edit_text("📚 Endi **kitobni** tanlang:", parse_mode="Markdown", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("mq_book:"))
async def cb_mq_book(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    book_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id = $1 ORDER BY id", book_id)
    if not topics:
        await call.answer("❗ Bu kitobda mavzu yoʻq.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📌 {t['title'][:40]}", callback_data=f"mq_t:{t['id']}")]
            for t in topics
        ]
    )
    await call.message.edit_text("📌 **Mavzuni** tanlang:", parse_mode="Markdown", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("mq_t:"))
async def cb_mq_topic(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(topic_id=int(call.data.split(":")[1]), category="specialty")
    await state.set_state(AdminStates.waiting_manual_q_text)
    await call.message.edit_text(
        "✍️ Savolni quyidagi formatda yuboring:\n\n"
        "Savol matni shu yerda\n"
        "A) 1-variant\n"
        "B) 2-variant\n"
        "C) 3-variant\n"
        "D) 4-variant\n"
        "Javob: B"
    )
    await call.answer()


@router.message(AdminStates.waiting_manual_q_text)
async def manual_q_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    parsed = parse_manual_question(message.text or "")
    if not parsed:
        await message.answer(
            "❗ Format notoʻgʻri. Savol, A/B/C/D variantlar va oxirida `Javob: A` boʻlsin.",
            parse_mode="Markdown",
        )
        return
    data = await state.get_data()
    async with db_pool.acquire() as conn:
        q_id = await conn.fetchval(
            """
            INSERT INTO questions
                (topic_id, category, question_text, option_a, option_b, option_c, option_d, correct_option, is_approved)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE)
            RETURNING id
            """,
            data["topic_id"],
            data.get("category", "specialty"),
            parsed["question_text"],
            parsed["option_a"],
            parsed["option_b"],
            parsed["option_c"],
            parsed["option_d"],
            parsed["correct_option"],
        )
    await state.clear()
    await message.answer(f"✅ Savol qoʻshildi va tasdiqlandi (ID: `{q_id}`).", parse_mode="Markdown", reply_markup=admin_menu())


# ---------------- SAVOLLAR BAZASI ----------------

@router.message(F.text == "📝 Savollar bazasi")
async def list_questions_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT q.id, q.category, q.question_text, q.option_a, q.option_b, q.option_c, q.option_d,
                   q.correct_option, q.is_approved, COALESCE(t.title, 'Mavzusiz') AS topic_title
            FROM questions q
            LEFT JOIN topics t ON t.id = q.topic_id
            ORDER BY q.is_approved ASC, q.id DESC
            LIMIT 10
            """
        )
    if not rows:
        await message.answer("📭 Savollar bazasi boʻsh.", reply_markup=admin_menu())
        return
    for r in rows:
        status = "✅ Tasdiqlangan" if r["is_approved"] else "⏳ Qoralama"
        text = (
            f"ID: `{r['id']}` | {status} | 📌 {r['topic_title']}\n"
            f"**{r['question_text']}**\n"
            f"A) {r['option_a']}\nB) {r['option_b']}\nC) {r['option_c']}\nD) {r['option_d']}\n"
            f"Javob: **{r['correct_option']}**"
        )
        await message.answer(text, parse_mode="Markdown", reply_markup=question_manage_kb(r["id"], r["is_approved"]))


@router.callback_query(F.data.startswith("q_approve:"))
async def cb_q_approve(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET is_approved = TRUE WHERE id = $1", q_id)
    await call.answer("✅ Tasdiqlandi!")
    await call.message.edit_reply_markup(reply_markup=question_manage_kb(q_id, True))


@router.callback_query(F.data.startswith("q_del:"))
async def cb_q_del(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    q_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM questions WHERE id = $1", q_id)
    await call.answer("🗑 Oʻchirildi")
    await call.message.edit_text(f"🗑 Savol ID `{q_id}` oʻchirildi.", parse_mode="Markdown")


@router.callback_query(F.data.startswith("q_edit_txt:"))
async def cb_q_edit_txt(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_text)
    await call.message.answer("✏️ Yangi savol matnini yuboring:")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_text)
async def save_edit_q_text(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("❗ Matn boʻsh boʻlmasin.")
        return
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET question_text = $1 WHERE id = $2", txt, q_id)
    await state.clear()
    await message.answer(f"✅ Savol `{q_id}` matni yangilandi.", parse_mode="Markdown", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("q_edit_opt:"))
async def cb_q_edit_opt(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_options)
    await call.message.answer("🔤 4 ta variantni 4 qatorda yuboring (A, B, C, D):")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_options)
async def save_edit_q_options(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    lines = [ln.strip() for ln in (message.text or "").splitlines() if ln.strip()]
    if len(lines) != 4:
        await message.answer("❗ Aynan 4 qator variant yuboring.")
        return
    cleaned = [re.sub(r"^[ABCD]\s*[\)\.\:]\s*", "", ln, flags=re.I).strip() for ln in lines]
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE questions SET option_a=$1, option_b=$2, option_c=$3, option_d=$4 WHERE id=$5",
            cleaned[0], cleaned[1], cleaned[2], cleaned[3], q_id,
        )
    await state.clear()
    await message.answer(f"✅ Variantlar `{q_id}` yangilandi.", parse_mode="Markdown", reply_markup=admin_menu())


@router.callback_query(F.data.startswith("q_edit_ans:"))
async def cb_q_edit_ans(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(edit_q_id=int(call.data.split(":")[1]))
    await state.set_state(AdminStates.waiting_edit_q_answer)
    await call.message.answer("🎯 Toʻgʻri javob harfini yuboring (A, B, C yoki D):")
    await call.answer()


@router.message(AdminStates.waiting_edit_q_answer)
async def save_edit_q_answer(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    ans = (message.text or "").strip().upper()
    if ans not in ("A", "B", "C", "D"):
        await message.answer("❗ Faqat A, B, C yoki D kiriting.")
        return
    q_id = (await state.get_data())["edit_q_id"]
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE questions SET correct_option = $1 WHERE id = $2", ans, q_id)
    await state.clear()
    await message.answer(f"✅ Javob `{q_id}` -> **{ans}** ga oʻzgartirildi.", parse_mode="Markdown", reply_markup=admin_menu())


# ---------------- KREDIT & E'LON ----------------

@router.message(F.text == "🎟 Kredit berish")
async def admin_credit_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_credit_input)
    await message.answer("🎟 `user_id kredit_soni` kiriting (masalan: `812148481 2`).", parse_mode="Markdown")


@router.message(AdminStates.waiting_credit_input)
async def admin_credit_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer("❗ Format: `812148481 2`", parse_mode="Markdown")
        return
    target_id, delta = int(parts[0]), int(parts[1])
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE users SET mock_credits = GREATEST(0, mock_credits + $1) WHERE user_id = $2 RETURNING mock_credits",
            delta, target_id,
        )
    await state.clear()
    await message.answer(
        f"✅ Balans: **{row['mock_credits']} ta**" if row else "❗ Foydalanuvchi topilmadi.",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📢 Eʼlon yuborish")
async def admin_broadcast_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await message.answer("📢 Eʼlon matnini kiriting.")


@router.message(AdminStates.waiting_broadcast)
async def admin_broadcast_send(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    text = (message.text or "").strip()
    if not text:
        return
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE COALESCE(is_blocked, FALSE) = FALSE")
    sent = failed = 0
    for r in rows:
        try:
            await bot.send_message(r["user_id"], text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await state.clear()
    await message.answer(f"📢 Yetkazildi: {sent} ta, xato: {failed} ta", reply_markup=admin_menu())


# ---------------- USER ACTIONS ----------------

@router.message(F.text == "🎁 Hamkasb taklif qilish")
async def referral_info(message: Message, bot: Bot):
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{message.from_user.id}"
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT referral_count, mock_credits FROM users WHERE user_id = $1", message.from_user.id)
    count = row["referral_count"] if row else 0
    credits = row["mock_credits"] if row else 0
    await message.answer(
        f"🔗 Taklif havolasi:\n{link}\n\n"
        f"👥 Tasdiqlangan referallar: {count} ta\n"
        f"🎟 Mock kreditlar: {credits} ta\n"
        f"ℹ️ Har {REFERRALS_FOR_MOCK_CREDIT} ta tasdiqlangan hamkasb = +1 mock test"
    )


@router.message(F.text == "📊 Natijalarim")
async def my_stats(message: Message):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT referral_count, mock_credits FROM users WHERE user_id = $1", message.from_user.id)
        finished = await conn.fetchval(
            "SELECT COUNT(*) FROM mock_sessions WHERE user_id = $1 AND status = 'finished'",
            message.from_user.id,
        )
    await message.answer(
        f"👥 Referallar: {row['referral_count'] if row else 0} ta\n"
        f"🎟 Mock kreditlar: {row['mock_credits'] if row else 0} ta\n"
        f"📝 Yakunlangan mock testlar: {finished} ta"
    )


# ---------------- MAVZULI & MOCK TESTLAR ----------------

@router.message(F.text == "📚 Mavzuli testlar")
async def topic_directions(message: Message, bot: Bot):
    if not await is_subscribed(bot, message.from_user.id):
        await send_sub_required(message)
        return
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")] for d in dirs]
    )
    await message.answer("🧭 Yoʻnalishni tanlang:", reply_markup=kb)


@router.callback_query(F.data == "back_dirs")
async def cb_back_dirs(call: CallbackQuery):
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")] for d in dirs]
    )
    await call.message.edit_text("🧭 Yoʻnalishni tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("dir:"))
async def cb_direction_books(call: CallbackQuery):
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_row = await conn.fetchrow("SELECT title, sort_order FROM directions WHERE id = $1", dir_id)
        d_title = d_row["title"] if d_row else "Yoʻnalish"
        is_other = bool(d_row and d_row["sort_order"] == 99)
        if is_other:
            books = await conn.fetch(
                "SELECT id, title FROM books WHERE direction_id = $1 OR direction_id IS NULL ORDER BY id",
                dir_id,
            )
        else:
            books = await conn.fetch("SELECT id, title FROM books WHERE direction_id = $1 ORDER BY id", dir_id)
    if not books:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")]])
        await call.message.edit_text(f"🧭 **{d_title}** yoʻnalishida hali kitob yoʻq.", parse_mode="Markdown", reply_markup=kb)
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"📚 {b['title']}", callback_data=f"book:{b['id']}:{dir_id}")] for b in books]
    rows.append([InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")])
    await call.message.edit_text(f"🧭 **{d_title}** — kitobni tanlang:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.startswith("book:"))
async def cb_book_topics(call: CallbackQuery):
    _, book_id_s, dir_id_s = call.data.split(":")
    book_id, dir_id = int(book_id_s), int(dir_id_s)
    async with db_pool.acquire() as conn:
        b_title = await conn.fetchval("SELECT title FROM books WHERE id = $1", book_id)
        topics = await conn.fetch("SELECT id, title FROM topics WHERE book_id = $1 ORDER BY id", book_id)
    if not topics:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{dir_id}")]])
        await call.message.edit_text(f"📚 **{b_title}** kitobida hali mavzu yoʻq.", parse_mode="Markdown", reply_markup=kb)
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"📌 {t['title']}", callback_data=f"start_topic:{t['id']}")] for t in topics]
    rows.append([InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{dir_id}")])
    await call.message.edit_text(f"📚 **{b_title}** — mavzuni tanlang:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


async def finish_session_and_report(message: Message, user_id: int, sess: dict, edit: bool = False):
    score = sess["score"]
    total = len(sess["questions"])
    percent = round((score / total) * 100) if total else 0
    answers_log = sess.get("answers", [])

    if sess["mode"] == "mock" and sess.get("session_id"):
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE mock_sessions SET finished_at = NOW(), score = $1, status = 'finished' WHERE id = $2",
                score, sess["session_id"],
            )

    active_sessions.pop(user_id, None)

    summary = (
        f"🏁 Test yakunlandi!\n"
        f"✅ Toʻgʻri javoblar: **{score} / {total}** ({percent}%)"
    )
    if edit:
        await message.edit_text(summary, parse_mode="Markdown")
    else:
        await message.answer(summary, parse_mode="Markdown")

    # Mock test uchun batafsil natija va AI izohi
    if sess["mode"] == "mock" and answers_log:
        report_lines = ["📋 Javoblar roʻyxati:"]
        for idx, item in enumerate(answers_log, 1):
            mark = "✅" if item["is_correct"] else "❌"
            if item["is_correct"]:
                report_lines.append(f"{idx}. {mark} Siz: {item['chosen']}")
            else:
                report_lines.append(f"{idx}. {mark} Siz: {item['chosen']} | Toʻgʻri: {item['correct']}")
        await send_long_text(message, "\n".join(report_lines))

        wait_msg = await message.answer("🤖 AI xatolarni tahlil qilib, izoh va tavsiyalar tayyorlamoqda...")
        try:
            ai_text = await generate_mock_ai_feedback(answers_log, score, total)
            await wait_msg.delete()
            await send_long_text(message, f"🧠 AI tahlili va tavsiyalar:\n\n{ai_text}")
        except Exception as e:
            await wait_msg.edit_text(f"❗ AI tahlilida xato: {e}")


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
        rem_sec = max(0, (sess["expires_at"] - datetime.utcnow()).total_seconds())
        rem_min = math.ceil(rem_sec / 60)
        header += f"  |  ⏳ Qolgan vaqt: {rem_min} daq."

    text = (
        f"{header}\n\n{q['question_text']}\n\n"
        f"A) {q['option_a']}\nB) {q['option_b']}\nC) {q['option_c']}\nD) {q['option_d']}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="A", callback_data=f"ans:{idx}:A"),
            InlineKeyboardButton(text="B", callback_data=f"ans:{idx}:B"),
            InlineKeyboardButton(text="C", callback_data=f"ans:{idx}:C"),
            InlineKeyboardButton(text="D", callback_data=f"ans:{idx}:D"),
        ]]
    )
    await (message.edit_text(text, reply_markup=kb) if edit else message.answer(text, reply_markup=kb))


@router.callback_query(F.data.startswith("start_topic:"))
async def cb_start_topic(call: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, call.from_user.id):
        await call.answer("❗ Avval kanal va guruhga aʼzo boʻling.", show_alert=True)
        return
    topic_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT question_text, option_a, option_b, option_c, option_d, correct_option FROM questions WHERE topic_id = $1 AND is_approved = TRUE ORDER BY id",
            topic_id,
        )
    if not rows:
        await call.answer("❗ Bu mavzuda tasdiqlangan test yoʻq.", show_alert=True)
        return
    active_sessions[call.from_user.id] = {
        "mode": "topic",
        "questions": [dict(r) for r in rows],
        "index": 0,
        "score": 0,
        "answers": [],
    }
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
            updated = await conn.fetchrow(
                "UPDATE users SET mock_credits = mock_credits - 1 WHERE user_id = $1 AND mock_credits > 0 RETURNING mock_credits",
                user_id,
            )
            if not updated:
                await message.answer(
                    f"🎟 Mock test uchun kreditingiz yetarli emas. Har {REFERRALS_FOR_MOCK_CREDIT} ta referal = +1 kredit."
                )
                return
            spec_qs = await conn.fetch("SELECT * FROM questions WHERE is_approved = TRUE AND category = 'specialty' ORDER BY RANDOM() LIMIT 35")
            std_qs = await conn.fetch("SELECT * FROM questions WHERE is_approved = TRUE AND category = 'standard' ORDER BY RANDOM() LIMIT 5")
            ped_qs = await conn.fetch("SELECT * FROM questions WHERE is_approved = TRUE AND category = 'pedagogy' ORDER BY RANDOM() LIMIT 10")
            combined = [dict(r) for r in (*spec_qs, *std_qs, *ped_qs)]
            if not combined:
                await conn.execute("UPDATE users SET mock_credits = mock_credits + 1 WHERE user_id = $1", user_id)
                await message.answer("⏳ Mock savollar hali bazaga kiritilmagan. Kredit qaytarildi.")
                return
            random.shuffle(combined)
            session_id = await conn.fetchval(
                "INSERT INTO mock_sessions (user_id, total_questions, status) VALUES ($1, $2, 'in_progress') RETURNING id",
                user_id, len(combined),
            )

    active_sessions[user_id] = {
        "mode": "mock",
        "session_id": session_id,
        "expires_at": datetime.utcnow() + timedelta(minutes=75),
        "questions": combined,
        "index": 0,
        "score": 0,
        "answers": [],
    }
    await message.answer(
        f"📝 Mock test boshlandi! Qolgan kredit: **{updated['mock_credits']} ta**\nSavollar: **{len(combined)} ta** | Vaqt: **75 daqiqa**",
        parse_mode="Markdown",
    )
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
        await call.answer("⏰ 75 daqiqalik vaqt tugadi!", show_alert=True)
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

    opt_map = {
        "A": q["option_a"],
        "B": q["option_b"],
        "C": q["option_c"],
        "D": q["option_d"],
    }
    sess["answers"].append(
        {
            "question": q["question_text"],
            "chosen": chosen,
            "chosen_text": opt_map.get(chosen, ""),
            "correct": correct,
            "correct_text": opt_map.get(correct, ""),
            "is_correct": is_correct,
        }
    )

    sess["index"] += 1
    await call.answer()
    await send_question(call.message, user_id, edit=True)


async def main():
    global db_pool
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN kiritilmagan")
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL kiritilmagan")
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    await init_db(db_pool)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

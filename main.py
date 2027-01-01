import asyncio
import logging
import random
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

ALLOWED_BOOK_EXTENSIONS = (".pdf", ".docx", ".doc")
DEFAULT_DIRECTIONS = [
    ("Umumiy psixologiya", 1),
    ("Rivojlanish psixologiyasi", 2),
    ("Pedagogik psixologiya", 3),
    ("Yosh va ijtimoiy psixologiya", 4),
    ("Diagnostika va korreksiya", 5),
]

# Oddiy test sessiyalari (mavzuli va mock uchun)
active_sessions: dict[int, dict] = {}


class AdminStates(StatesGroup):
    waiting_book_input = State()
    waiting_topic_input = State()
    waiting_credit_input = State()
    waiting_broadcast = State()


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
                ON CONFLICT (title) DO NOTHING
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
            [KeyboardButton(text="🎟 Kredit berish"), KeyboardButton(text="📢 Eʼlon yuborish")],
            [KeyboardButton(text="⬅️ Oddiy menyu")],
        ],
        resize_keyboard=True,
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
    """Obuna tasdiqlanganda referalni faqat 1 marta hisoblaydi."""
    async with conn.transaction():
        row = await conn.fetchrow(
            """
            SELECT referrer_id, referral_claimed
            FROM users
            WHERE user_id = $1
            FOR UPDATE
            """,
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
        await call.answer(
            "❗ Hali kanal yoki guruhga aʼzo emassiz.", show_alert=True
        )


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
    await message.answer(
        "🏠 Asosiy menyu:", reply_markup=main_menu(message.from_user.id)
    )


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
        questions_cnt = await conn.fetchval("SELECT COUNT(*) FROM questions")

    await message.answer(
        "📈 **Bot statistikasi**\n\n"
        f"👤 Foydalanuvchilar: {users_cnt} ta\n"
        f"🔗 Jami referallar: {refs_sum} ta\n"
        f"🎟 Jami mock kreditlar: {credits_sum} ta\n"
        f"📚 Kitoblar: {books_cnt} ta\n"
        f"📌 Mavzular: {topics_cnt} ta\n"
        f"❓ Savollar: {questions_cnt} ta",
        parse_mode="Markdown",
    )


@router.message(F.text == "📖 Kitob qoʻshish")
async def admin_add_book_start(message: Message, state: FSMContext):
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
    await message.answer(
        "🧭 Kitob qaysi **yoʻnalishga** tegishli? Tanlang:",
        parse_mode="Markdown",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("adm_dir:"))
async def cb_admin_select_dir(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    dir_id = int(call.data.split(":")[1])
    await state.update_data(direction_id=dir_id)
    await state.set_state(AdminStates.waiting_book_input)
    await call.message.edit_text(
        "📖 Kitob faylini (**PDF, DOCX yoki DOC**) yuboring (xohlasangiz izohida nomini yozing) yoki shunchaki kitob nomini yuboring.\n"
        "Bekor qilish uchun /start bosing.",
        parse_mode="Markdown",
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
    title = None

    if message.document:
        doc = message.document
        file_name = doc.file_name or "kitob.pdf"
        if not file_name.lower().endswith(ALLOWED_BOOK_EXTENSIONS):
            await message.answer("❗ Faqat PDF, DOCX yoki DOC formatdagi fayl yuklang.")
            return
        file_id = doc.file_id
        caption = (message.caption or "").strip()
        title = caption if caption else file_name.rsplit(".", 1)[0]
    else:
        text = (message.text or "").strip()
        if not text:
            await message.answer("❗ Kitob nomini yozing yoki PDF/DOCX/DOC fayl yuboring.")
            return
        title = text

    async with db_pool.acquire() as conn:
        book_id = await conn.fetchval(
            """
            INSERT INTO books (direction_id, title, file_id, file_name)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            direction_id,
            title,
            file_id,
            file_name,
        )
    await state.clear()
    status_line = f"📎 Fayl: `{file_name}`" if file_id else "ℹ️ Faqat nom saqlandi (fayl biriktirilmagan)."
    await message.answer(
        f"✅ Kitob saqlandi: **{title}** (ID: `{book_id}`)\n{status_line}",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📌 Mavzu qoʻshish")
async def admin_add_topic_start(message: Message, state: FSMContext):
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
    data = await state.get_data()
    book_id = data.get("book_id")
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
            "SELECT id, title, file_name FROM books ORDER BY id DESC LIMIT 20"
        )
    if not rows:
        await message.answer("📚 Hozircha bazada kitob yoʻq.", reply_markup=admin_menu())
        return

    await message.answer("📚 **Bazadagi kitoblar (oxirgi 20 ta):**", parse_mode="Markdown")
    for r in rows:
        f_info = f" — `{r['file_name']}`" if r["file_name"] else " — *(faylsiz)*"
        await message.answer(
            f"ID: `{r['id']}` | **{r['title']}**{f_info}",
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
        deleted = await conn.fetchval(
            "DELETE FROM books WHERE id = $1 RETURNING title", book_id
        )
    if deleted:
        await call.message.edit_text(f"🗑 Oʻchirildi: **{deleted}** (ID: `{book_id}`)", parse_mode="Markdown")
    else:
        await call.message.edit_text("❗ Kitob allaqachon oʻchirilgan.")
    await call.answer()


@router.message(F.text == "🎟 Kredit berish")
async def admin_credit_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_credit_input)
    await message.answer(
        "🎟 Foydalanuvchi ID va kredit sonini boʻsh joy bilan yuboring.\n"
        "Masalan: `812148481 2`",
        parse_mode="Markdown",
    )


@router.message(AdminStates.waiting_credit_input)
async def admin_credit_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer("❗ Format notoʻgʻri. Masalan: `812148481 2`", parse_mode="Markdown")
        return

    target_id = int(parts[0])
    try:
        delta = int(parts[1])
    except ValueError:
        await message.answer("❗ Kredit soni butun son boʻlsin.")
        return

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE users
            SET mock_credits = GREATEST(0, mock_credits + $1)
            WHERE user_id = $2
            RETURNING mock_credits
            """,
            delta,
            target_id,
        )
    await state.clear()
    if not row:
        await message.answer("❗ Bunday `user_id` bazada topilmadi.", parse_mode="Markdown", reply_markup=admin_menu())
        return
    await message.answer(
        f"✅ `{target_id}` foydalanuvchining krediti yangilandi. Joriy balans: **{row['mock_credits']} ta**",
        parse_mode="Markdown",
        reply_markup=admin_menu(),
    )


@router.message(F.text == "📢 Eʼlon yuborish")
async def admin_broadcast_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await message.answer("📢 Barcha foydalanuvchilarga yuboriladigan eʼlon matnini kiriting.")


@router.message(AdminStates.waiting_broadcast)
async def admin_broadcast_send(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("❗ Xabar matni boʻsh boʻlmasin.")
        return

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id FROM users WHERE COALESCE(is_blocked, FALSE) = FALSE"
        )

    sent = 0
    failed = 0
    for r in rows:
        try:
            await bot.send_message(r["user_id"], text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await state.clear()
    await message.answer(
        f"📢 Eʼlon yakunlandi.\n✅ Yetkazildi: {sent} ta\n⚠️ Xato/blok: {failed} ta",
        reply_markup=admin_menu(),
    )


# ---------------- USER ACTIONS ----------------

@router.message(F.text == "🎁 Hamkasb taklif qilish")
async def referral_info(message: Message, bot: Bot):
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{message.from_user.id}"
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT referral_count, mock_credits FROM users WHERE user_id = $1",
            message.from_user.id,
        )
    count = row["referral_count"] if row else 0
    credits = row["mock_credits"] if row else 0
    await message.answer(
        f"🔗 Sizning taklif havolangiz:\n{link}\n\n"
        f"👥 Tasdiqlangan hamkasblar: {count} ta\n"
        f"🎟 Mock test kreditlari: {credits} ta\n"
        f"ℹ️ Har {REFERRALS_FOR_MOCK_CREDIT} ta tasdiqlangan hamkasb = +1 mock test\n"
        f"📌 Eslatma: referal faqat kanal va guruhga aʼzo boʻlgach hisoblanadi.",
    )


@router.message(F.text == "📊 Natijalarim")
async def my_stats(message: Message):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT referral_count, mock_credits FROM users WHERE user_id = $1",
            message.from_user.id,
        )
        finished_mocks = await conn.fetchval(
            "SELECT COUNT(*) FROM mock_sessions WHERE user_id = $1 AND status = 'finished'",
            message.from_user.id,
        )
    count = row["referral_count"] if row else 0
    credits = row["mock_credits"] if row else 0
    await message.answer(
        f"👥 Tasdiqlangan referallar: {count} ta\n"
        f"🎟 Mock kreditlar: {credits} ta\n"
        f"📝 Yakunlangan mock testlar: {finished_mocks} ta"
    )


# ---------------- MAVZULI TESTLAR (YO'NALISH -> KITOB -> MAVZU) ----------------

@router.message(F.text == "📚 Mavzuli testlar")
async def topic_directions(message: Message, bot: Bot):
    if not await is_subscribed(bot, message.from_user.id):
        await send_sub_required(message)
        return

    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")]
            for d in dirs
        ]
    )
    await message.answer("🧭 Psixologiya yoʻnalishini tanlang:", reply_markup=kb)


@router.callback_query(F.data == "back_dirs")
async def cb_back_dirs(call: CallbackQuery):
    async with db_pool.acquire() as conn:
        dirs = await conn.fetch("SELECT id, title FROM directions ORDER BY sort_order, id")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🧭 {d['title']}", callback_data=f"dir:{d['id']}")]
            for d in dirs
        ]
    )
    await call.message.edit_text("🧭 Psixologiya yoʻnalishini tanlang:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("dir:"))
async def cb_direction_books(call: CallbackQuery):
    dir_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        d_title = await conn.fetchval("SELECT title FROM directions WHERE id = $1", dir_id)
        books = await conn.fetch(
            "SELECT id, title FROM books WHERE direction_id = $1 ORDER BY id", dir_id
        )
    if not books:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")]]
        )
        await call.message.edit_text(
            f"🧭 **{d_title}** yoʻnalishida hali kitob yoʻq.",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        await call.answer()
        return

    rows = [
        [InlineKeyboardButton(text=f"📚 {b['title']}", callback_data=f"book:{b['id']}:{dir_id}")]
        for b in books
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Yoʻnalishlar", callback_data="back_dirs")])
    await call.message.edit_text(
        f"🧭 **{d_title}** — kitobni tanlang:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("book:"))
async def cb_book_topics(call: CallbackQuery):
    _, book_id_s, dir_id_s = call.data.split(":")
    book_id, dir_id = int(book_id_s), int(dir_id_s)
    async with db_pool.acquire() as conn:
        b_title = await conn.fetchval("SELECT title FROM books WHERE id = $1", book_id)
        topics = await conn.fetch(
            "SELECT id, title FROM topics WHERE book_id = $1 ORDER BY id", book_id
        )
    if not topics:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{dir_id}")]]
        )
        await call.message.edit_text(
            f"📚 **{b_title}** kitobida hali mavzu yoʻq.",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        await call.answer()
        return

    rows = [
        [InlineKeyboardButton(text=f"📌 {t['title']}", callback_data=f"start_topic:{t['id']}")]
        for t in topics
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Kitoblar", callback_data=f"dir:{dir_id}")])
    await call.message.edit_text(
        f"📚 **{b_title}** — mavzuni tanlang:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


async def send_question(message: Message, user_id: int, edit: bool = False):
    sess = active_sessions.get(user_id)
    if not sess:
        return
    idx = sess["index"]
    qs = sess["questions"]
    if idx >= len(qs):
        score = sess["score"]
        total = len(qs)
        mode = sess["mode"]
        if mode == "mock" and sess.get("session_id"):
            async with db_pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE mock_sessions
                    SET finished_at = NOW(), score = $1, status = 'finished'
                    WHERE id = $2
                    """,
                    score,
                    sess["session_id"],
                )
        active_sessions.pop(user_id, None)
        text = f"🏁 Test yakunlandi!\n✅ Toʻgʻri javoblar: **{score} / {total}**"
        if edit:
            await message.edit_text(text, parse_mode="Markdown")
        else:
            await message.answer(text, parse_mode="Markdown")
        return

    q = qs[idx]
    text = (
        f"❓ Savol {idx + 1} / {len(qs)}\n\n"
        f"{q['question_text']}\n\n"
        f"A) {q['option_a']}\n"
        f"B) {q['option_b']}\n"
        f"C) {q['option_c']}\n"
        f"D) {q['option_d']}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="A", callback_data=f"ans:{idx}:A"),
                InlineKeyboardButton(text="B", callback_data=f"ans:{idx}:B"),
                InlineKeyboardButton(text="C", callback_data=f"ans:{idx}:C"),
                InlineKeyboardButton(text="D", callback_data=f"ans:{idx}:D"),
            ]
        ]
    )
    if edit:
        await message.edit_text(text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("start_topic:"))
async def cb_start_topic(call: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, call.from_user.id):
        await call.answer("❗ Avval kanal va guruhga aʼzo boʻling.", show_alert=True)
        return
    topic_id = int(call.data.split(":")[1])
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, question_text, option_a, option_b, option_c, option_d, correct_option
            FROM questions
            WHERE topic_id = $1 AND is_approved = TRUE
            ORDER BY id
            """,
            topic_id,
        )
    if not rows:
        await call.answer("❗ Bu mavzuda hali tasdiqlangan test yoʻq.", show_alert=True)
        return

    active_sessions[call.from_user.id] = {
        "mode": "topic",
        "questions": [dict(r) for r in rows],
        "index": 0,
        "score": 0,
    }
    await call.answer()
    await send_question(call.message, call.from_user.id, edit=True)


# ---------------- MOCK TEST (50/75, 35/5/10, 1 KREDIT = 1 MOCK) ----------------

@router.message(F.text == "📝 Mock test (50/75)")
async def start_mock_test(message: Message, bot: Bot):
    user_id = message.from_user.id
    if not await is_subscribed(bot, user_id):
        await send_sub_required(message)
        return

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchrow(
                """
                UPDATE users
                SET mock_credits = mock_credits - 1
                WHERE user_id = $1 AND mock_credits > 0
                RETURNING mock_credits
                """,
                user_id,
            )
            if not updated:
                await message.answer(
                    "🎟 Mock test (50/75) uchun kreditingiz yetarli emas.\n"
                    f"Har {REFERRALS_FOR_MOCK_CREDIT} ta tasdiqlangan hamkasb = +1 mock test."
                )
                return

            spec_qs = await conn.fetch(
                "SELECT * FROM questions WHERE is_approved = TRUE AND category = 'specialty' ORDER BY RANDOM() LIMIT 35"
            )
            std_qs = await conn.fetch(
                "SELECT * FROM questions WHERE is_approved = TRUE AND category = 'standard' ORDER BY RANDOM() LIMIT 5"
            )
            ped_qs = await conn.fetch(
                "SELECT * FROM questions WHERE is_approved = TRUE AND category = 'pedagogy' ORDER BY RANDOM() LIMIT 10"
            )
            combined = [dict(r) for r in (*spec_qs, *std_qs, *ped_qs)]
            if not combined:
                # Bazada hali mock savollar boʻlmasa, kreditni qaytaramiz
                await conn.execute(
                    "UPDATE users SET mock_credits = mock_credits + 1 WHERE user_id = $1",
                    user_id,
                )
                await message.answer(
                    "⏳ Mock test (50/75) savollari hali bazaga kiritilmagan. Kreditingiz qaytarildi."
                )
                return

            random.shuffle(combined)
            session_id = await conn.fetchval(
                """
                INSERT INTO mock_sessions (user_id, total_questions, status)
                VALUES ($1, $2, 'in_progress')
                RETURNING id
                """,
                user_id,
                len(combined),
            )

    active_sessions[user_id] = {
        "mode": "mock",
        "session_id": session_id,
        "expires_at": datetime.utcnow() + timedelta(minutes=75),
        "questions": combined,
        "index": 0,
        "score": 0,
    }
    await message.answer(
        f"📝 Mock test boshlandi! Qolgan kredit: **{updated['mock_credits']} ta**\n"
        f"Savollar: **{len(combined)} ta** | Vaqt: **75 daqiqa**",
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
        await call.answer("Bu savol allaqachon oʻtgan.", show_alert=True)
        return

    q = sess["questions"][idx]
    if chosen == q["correct_option"].strip().upper():
        sess["score"] += 1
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

import asyncio
import logging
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


class AdminStates(StatesGroup):
    waiting_book_input = State()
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
                mock_credits INT DEFAULT 0,
                is_blocked BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            );
            ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE;
            CREATE TABLE IF NOT EXISTS books (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                file_id TEXT,
                file_name TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            );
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
            [KeyboardButton(text="📚 Kitoblarim"), KeyboardButton(text="🎟 Kredit berish")],
            [KeyboardButton(text="📢 Eʼlon yuborish"), KeyboardButton(text="⬅️ Oddiy menyu")],
        ],
        resize_keyboard=True,
    )


def book_delete_kb(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Oʻchirish", callback_data=f"del_book_ask:{book_id}"
                )
            ]
        ]
    )


def book_confirm_kb(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Ha, oʻchiraman", callback_data=f"del_book_yes:{book_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Bekor", callback_data=f"del_book_no:{book_id}"
                ),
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
            "SELECT user_id FROM users WHERE user_id = $1", user.id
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
            if ref_id:
                ref_row = await conn.fetchrow(
                    "SELECT user_id, referral_count FROM users WHERE user_id = $1",
                    ref_id,
                )
                if ref_row:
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

    if not await is_subscribed(bot, user.id):
        await message.answer(
            "🔒 Botdan foydalanish uchun avval kanal va guruhga aʼzo boʻling:\n"
            f"• {REQUIRED_CHANNEL}\n• {REQUIRED_GROUP}",
            reply_markup=sub_keyboard(),
        )
        return

    await message.answer(
        "✨ Assalomu alaykum! **Rivojlanish Maktabi Test** botiga xush kelibsiz.",
        parse_mode="Markdown",
        reply_markup=main_menu(user.id),
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, call.from_user.id):
        await call.message.edit_text("✅ Obuna tasdiqlandi!")
        await call.message.answer(
            "🏠 Asosiy menyu:", reply_markup=main_menu(call.from_user.id)
        )
    else:
        await call.answer(
            "❗ Hali kanal yoki guruhga aʼzo emassiz.", show_alert=True
        )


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
    await state.set_state(AdminStates.waiting_book_input)
    await message.answer(
        "📖 Kitob faylini (**PDF, DOCX yoki DOC**) yuboring (xohlasangiz izohida nomini yozing) yoki shunchaki kitob nomini yuboring.\n"
        "Bekor qilish uchun /start bosing.",
        parse_mode="Markdown",
    )


@router.message(AdminStates.waiting_book_input)
async def admin_add_book_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    file_id = None
    file_name = None
    title = None

    if message.document:
        doc = message.document
        file_name = doc.file_name or "kitob.pdf"
        if not file_name.lower().endswith(ALLOWED_BOOK_EXTENSIONS):
            await message.answer(
                "❗ Faqat PDF, DOCX yoki DOC formatdagi fayl yuklang."
            )
            return
        file_id = doc.file_id
        caption = (message.caption or "").strip()
        title = caption if caption else file_name.rsplit(".", 1)[0]
    else:
        text = (message.text or "").strip()
        if not text:
            await message.answer(
                "❗ Kitob nomini yozing yoki PDF/DOCX/DOC fayl yuboring."
            )
            return
        title = text

    async with db_pool.acquire() as conn:
        book_id = await conn.fetchval(
            """
            INSERT INTO books (title, file_id, file_name)
            VALUES ($1, $2, $3)
            RETURNING id
            """,
            title,
            file_id,
            file_name,
        )
    await state.clear()
    status_line = (
        f"📎 Fayl: `{file_name}`"
        if file_id
        else "ℹ️ Faqat nom saqlandi (fayl biriktirilmagan)."
    )
    await message.answer(
        f"✅ Kitob saqlandi: **{title}** (ID: `{book_id}`)\n{status_line}",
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
    await message.answer(
        "📢 Barcha foydalanuvchilarga yuboriladigan eʼlon matnini kiriting."
    )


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
        uid = r["user_id"]
        try:
            await bot.send_message(uid, text)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await state.clear()
    await message.answer(
        f"📢 Eʼlon yakunlandi.\n✅ Yetkazildi: {sent} ta\n⚠️ Xato/blok: {failed} ta",
        reply_markup=admin_menu(),
    )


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
        f"ℹ️ Har {REFERRALS_FOR_MOCK_CREDIT} ta hamkasb = +1 mock test",
    )


@router.message(F.text == "📊 Natijalarim")
async def my_stats(message: Message):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT referral_count, mock_credits FROM users WHERE user_id = $1",
            message.from_user.id,
        )
    count = row["referral_count"] if row else 0
    credits = row["mock_credits"] if row else 0
    await message.answer(
        f"👥 Referallar: {count} ta\n🎟 Mock kreditlar: {credits} ta"
    )


@router.message(F.text.in_({"📚 Mavzuli testlar", "📝 Mock test (50/75)"}))
async def coming_soon(message: Message):
    is_admin_user = is_admin(message.from_user.id)
    extra = (
        "\n\n🛠 Admin eslatmasi: **🛠 Admin panel** orqali PDF/DOCX/DOC kitob yuklashingiz va **📚 Kitoblarim** da oʻchirishingiz mumkin. Yoʻnalish → Kitob → Mavzu va 50/75 mock keyingi bosqichda ulanadi."
        if is_admin_user
        else ""
    )
    await message.answer(
        "⏳ Bu boʻlim tayyorlanmoqda. Hozircha hamkasb taklif qilib mock kredit yigʻishingiz mumkin."
        + extra,
        parse_mode="Markdown",
    )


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

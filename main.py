import asyncio
import logging
import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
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
                created_at TIMESTAMP DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS books (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            );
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


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📚 Mavzuli testlar"), KeyboardButton(text="📝 Mock test (50/75)")],
            [KeyboardButton(text="🎁 Hamkasb taklif qilish"), KeyboardButton(text="📊 Natijalarim")],
        ],
        resize_keyboard=True,
    )


async def is_subscribed(bot: Bot, user_id: int) -> bool:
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
async def cmd_start(message: Message, bot: Bot):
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
        reply_markup=main_menu(),
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, call.from_user.id):
        await call.message.edit_text("✅ Obuna tasdiqlandi!")
        await call.message.answer("🏠 Asosiy menyu:", reply_markup=main_menu())
    else:
        await call.answer(
            "❗ Hali kanal yoki guruhga aʼzo emassiz.", show_alert=True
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
    is_admin = message.from_user.id in ADMIN_IDS
    extra = (
        "\n\n🛠 Admin eslatmasi: kitob faylidan SI generatsiya va 50/75 mock moduli keyingi bosqichda ulanadi."
        if is_admin
        else ""
    )
    await message.answer(
        "⏳ Bu boʻlim tayyorlanmoqda. Hozircha hamkasb taklif qilib mock kredit yigʻishingiz mumkin."
        + extra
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

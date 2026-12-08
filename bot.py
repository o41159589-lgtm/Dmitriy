"""
TopLuck Casino Bot — aiogram 3.x + aiosqlite
Полная версия с группой логов, командами и .env
"""
import re, asyncio, time, logging, os, random, io, json, html as _html
import subprocess
import sys
from math import comb
from pathlib import Path
from datetime import datetime
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton,
    WebAppInfo, LabeledPrice, PreCheckoutQuery,
    BufferedInputFile, CallbackQuery
)
from aiogram.filters import CommandStart, Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest
from dotenv import load_dotenv
import database as db

load_dotenv()

# ════════════════════════════════════════
BOT_TOKEN   = os.getenv("BOT_TOKEN", "")
WEBAPP_URL  = os.getenv("WEBAPP_URL", "")
# Accepts either a bare short name ("MyNftPack") or a full link (t.me/addstickers/MyNftPack)
_NFT_PACK_RAW = os.getenv("NFT_STICKER_PACK", "").strip()
NFT_STICKER_PACK = _NFT_PACK_RAW.rstrip("/").split("/")[-1] if _NFT_PACK_RAW else ""
ADMIN_URL   = os.getenv("ADMIN_URL", "")
PORT        = int(os.getenv("PORT", 8080))
ADMIN_IDS   = [int(x) for x in os.getenv("ADMIN_IDS","").split(",") if x.strip()]
DEV_IDS     = [int(x) for x in os.getenv("DEV_IDS","").split(",") if x.strip()]
BOT_USERNAME = os.getenv("BOT_USERNAME", "")   # e.g. "TopLuckBot" (no @)

LOG_GROUP_ID       = int(os.getenv("LOG_GROUP_ID", 0))
LOG_THREAD_USERS   = int(os.getenv("LOG_THREAD_USERS",   1))
LOG_THREAD_GAMES   = int(os.getenv("LOG_THREAD_GAMES",   2))
LOG_THREAD_WITHDRAW= int(os.getenv("LOG_THREAD_WITHDRAW",3))
LOG_THREAD_WITHDRAW_BOT = int(os.getenv("LOG_THREAD_WITHDRAW_BOT", 8))
LOG_THREAD_DEPOSIT = int(os.getenv("LOG_THREAD_DEPOSIT", 4))
LOG_THREAD_BROADCAST=int(os.getenv("LOG_THREAD_BROADCAST",5))
LOG_THREAD_ADMIN   = int(os.getenv("LOG_THREAD_ADMIN",   6))
LOG_THREAD_BACKUP  = int(os.getenv("LOG_THREAD_BACKUP",  7))

GTA_MIN_PLAYERS = int(os.getenv("GTA_MIN_PLAYERS", 2))
GTA_SPIN_DELAY  = int(os.getenv("GTA_SPIN_DELAY",  15))
# ════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("topluck.log", encoding="utf-8"),
    ]
)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp  = Dispatcher(storage=MemoryStorage())
gta_timers: dict[int, asyncio.Task] = {}
active_mines: dict[int, dict] = {}  # uid -> mine game state
active_towers: dict[int, dict] = {}  # uid -> tower game state

TOWER_CELLS    = 3   # cells per floor
TOWER_HOUSE    = 0.97
TOWER_MAX_FLOORS = 10  # default fallback; actual value loaded from DB per-game

def tower_mult(floor: int) -> float:
    """Multiplier for tower floor. Diminishing returns: big jumps early, small jumps late."""
    if floor <= 0: return 1.0
    # Formula gives: floor1=1.24x, floor5=2.13x, floor10=2.81x with decreasing increments
    raw = 1.0 + floor * 0.28 - floor * (floor - 1) * 0.010
    return round(TOWER_HOUSE * max(1.0, raw), 4)

def mines_mult(safe_opened: int, bombs: int, max_mult: float = 7.0) -> float:
    """Geometric multiplier — matches client formula exactly.
    mult(0)          = 1.0   (game start)
    mult(safe_total) = max_mult  (all diamonds collected — exact maximum)
    Intermediate steps: smooth power curve, always < max_mult.
    """
    safe_total = 25 - bombs
    if safe_opened <= 0:               return 1.0
    if safe_total <= 0:                return round(max_mult, 4)
    if safe_opened >= safe_total:      return round(max_mult, 4)
    if max_mult <= 1.0:               return round(max_mult, 4)
    return round(max_mult ** (safe_opened / safe_total), 4)

def bet_luck_factor(bet: int) -> float:
    """Higher bets get less luck protection. Bet<=100: full. Bet 1000: ~0.65. Bet 10000: ~0.40."""
    import math
    if bet <= 100: return 1.0
    return max(0.15, 1.0 - 0.17 * math.log10(bet / 100))

# ════════════════════════════════════════
#  ЕДИНАЯ СИСТЕМА УДАЧИ (одинаково во ВСЕХ режимах)
#  luck игрока:  -1 = авто (только коэффициенты) · 0 = всегда проигрыш · 100 = всегда выигрыш
#                1..99: 50 = нейтрально, >50 — подкрутка в плюс, <50 — в минус
#  k = глобальный коэффициент × коэффициент режима (0…2, 1.0 = нейтрально):
#      для «авто»: k<1 → с шансом (1-k) раунд проигрышный; k>1 → с шансом (k-1) выигрышный
#      для 1..99:  шанс подкрутки = |luck-50|/50 × k
#  Результат решается ОДИН раз на раунд и на сервере: "win" | "lose" | None (честная игра).
# ════════════════════════════════════════
async def luck_roll(uid: int, game: str):
    luck = await db.get_luck(uid)
    if luck == 100: return "win"
    if luck == 0:   return "lose"
    k = await db.get_global_luck_coeff()
    if game in db.LUCK_KEYS:                       # у рулетки/мин/башни есть свой коэффициент поверх глобального
        k *= await db.get_game_luck_coeff(game)
    dev = (k - 1.0) if luck < 0 else ((luck - 50) / 50.0) * k
    p = min(1.0, abs(dev))
    res = None if (p <= 0 or _rng.random() >= p) else ("win" if dev > 0 else "lose")
    logger.info(f"luck_roll uid={uid} game={game} luck={luck} k={k:.2f} p={p:.2f} -> {res}")
    return res

_QM = "?"
_EMPTY = ""

async def log_error(context: str, error: str):
    """Ошибка -> ветка «Ошибки» в админ-панели (и, как раньше, в тред админ-логов группы). Время показывает сама панель."""
    await log(LOG_THREAD_ADMIN,
        f"⚠️ <b>Ошибка</b>\n"
        f"#error\n"
        f"Место: <code>{_html.escape(context)}</code>\n"
        f"Ошибка: <code>{_html.escape(str(error)[:400])}</code>",
        category="errors")

ROULETTE_NUMBERS = [
    (0,"green"),(32,"red"),(15,"black"),(19,"red"),(4,"black"),(21,"red"),
    (2,"black"),(25,"red"),(17,"black"),(34,"red"),(6,"black"),(27,"red"),
    (13,"black"),(36,"red"),(11,"black"),(30,"red"),(8,"black"),(23,"red"),
    (10,"black"),(5,"red"),(24,"black"),(16,"red"),(33,"black"),(1,"red"),
    (20,"black"),(14,"red"),(31,"black"),(9,"red"),(22,"black"),(18,"red"),
    (29,"black"),(7,"red"),(28,"black"),(12,"red"),(35,"black"),(3,"red"),(26,"black")
]

# ════════════════════════════════════════
#  LOGGING HELPERS
# ════════════════════════════════════════

GLOG_CATEGORY_NAMES = {
    LOG_THREAD_USERS:        "users",
    LOG_THREAD_GAMES:        "games",
    LOG_THREAD_WITHDRAW:     "withdraw",
    LOG_THREAD_WITHDRAW_BOT: "withdraw_bot",
    LOG_THREAD_DEPOSIT:      "deposit",
    LOG_THREAD_BROADCAST:    "broadcast",
    LOG_THREAD_ADMIN:        "admin",
    LOG_THREAD_BACKUP:       "backup",
}

async def log(thread_id: int, text: str, reply_markup=None, incognito: bool = False, category: str = None):
    """Send message to log group thread + store a copy in DB for the admin panel. incognito=True skips everything."""
    if incognito or not thread_id:
        return
    try:
        await db.add_glog(thread_id, category or GLOG_CATEGORY_NAMES.get(thread_id, str(thread_id)), text)
    except Exception as e:
        logger.warning(f"glog store error (thread {thread_id}): {e}")
    if not LOG_GROUP_ID:
        return
    try:
        await bot.send_message(
            chat_id=LOG_GROUP_ID,
            message_thread_id=thread_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_notification=True,
        )
    except Exception as e:
        logger.warning(f"Log send error (thread {thread_id}): {e}")

def fire_log(coro):
    """Fire-and-forget: schedule a log coroutine as background task. Never blocks."""
    asyncio.create_task(coro)

async def log_new_user(uid: int, first_name: str, username: str, balance: int):
    safe_name = _html.escape(first_name or "")
    uname = f"@{_html.escape(username)}" if username else "нет"
    await log(LOG_THREAD_USERS,
        f"👤 <b>Новый игрок</b>\n"
        f"ID пользователя: {uid}\n"
        f"Имя: <b>{safe_name}</b> ({uname})\n"
        f"Стартовый баланс: {balance} 🪙\n"
        f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

async def log_game(uid: int, name: str, game: str, bet: int, result: str, gain: int, balance: int):
    emoji = "🏆" if "Выигрыш" in result else "💀"
    safe_name = _html.escape(name or "")
    await log(LOG_THREAD_GAMES,
        f"{emoji} <b>{result}</b> — {game}\n"
        f"ID пользователя: {uid} #game_{game.lower().replace(' ','_')}\n"
        f"Игрок: <b>{safe_name}</b>\n"
        f"Ставка: {bet} 🪙 | Выигрыш: {gain} 🪙\n"
        f"Баланс: {balance} 🪙")

async def log_deposit(uid: int, name: str, amount: int, balance: int, method: str = "Stars"):
    safe_name = _html.escape(name or ""); safe_method = _html.escape(method or "")
    await log(LOG_THREAD_DEPOSIT,
        f"💳 <b>Пополнение баланса</b>\n"
        f"ID пользователя: {uid} #deposit\n"
        f"Игрок: <b>{safe_name}</b>\n"
        f"Сумма: +{amount} 🪙 (через {safe_method})\n"
        f"Новый баланс: {balance} 🪙\n"
        f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

async def log_admin_action(admin_id: int, admin_name: str, action: str, target_uid: int,
                           target_name: str, details: str, incognito: bool = False):
    safe_aname = _html.escape(admin_name or ""); safe_tname = _html.escape(target_name or "")
    safe_details = _html.escape(details or "")
    await log(LOG_THREAD_ADMIN,
        f"🛠 <b>Действие администратора</b>\n"
        f"#admin ID пользователя: {target_uid}\n"
        f"Админ: <b>{safe_aname}</b> (ID: {admin_id})\n"
        f"Действие: {action}\n"
        f"Цель: <b>{safe_tname}</b> (ID: {target_uid})\n"
        f"Детали: {safe_details}\n"
        f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        incognito=incognito)

async def log_withdraw_request(uid: int, name: str, gift_name: str, price: int,
                                recipient_id: int, anonymous: bool, message_text: str,
                                withdraw_id: str):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выдано", callback_data=f"wd_done_{withdraw_id}_{uid}"),
        InlineKeyboardButton(text="❌ Отклонено", callback_data=f"wd_reject_{withdraw_id}_{uid}"),
    ]])
    name, gift_name = _html.escape(name or ""), _html.escape(gift_name or "")
    message_text = _html.escape(message_text) if message_text else message_text
    uname_info = "Аноним 🎭" if anonymous else f"{name} (ID: {uid})"
    await log(LOG_THREAD_WITHDRAW,
        f"📦 <b>Запрос на вывод подарка</b>\n"
        f"ID пользователя: {uid} #withdraw #gift\n"
        f"Покупатель: <b>{uname_info}</b>\n"
        f"Подарок: <b>{gift_name}</b>\n"
        f"Стоимость: {price} ⭐\n"
        f"Получатель ID: <code>{recipient_id}</code>\n"
        + (f"Подпись: <i>{message_text}</i>\n" if message_text and message_text != "auto" else "")
        + f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        reply_markup=kb)

async def log_bot_gift(uid: int, name: str, gift_name: str, gift_emoji: str, price: int,
                       recipient_id: int, anonymous: bool, message_text: str):
    """Log auto-sent bot gift to the bot-withdraw thread."""
    name, gift_name, gift_emoji = _html.escape(name or ""), _html.escape(gift_name or ""), _html.escape(gift_emoji or "")
    message_text = _html.escape(message_text) if message_text else message_text
    uname_info = "Аноним 🎭" if anonymous else f"{name} (ID: {uid})"
    recip_info = f"себе (ID: {uid})" if recipient_id == uid else f"ID: <code>{recipient_id}</code>"
    await log(LOG_THREAD_WITHDRAW_BOT,
        f"🤖 <b>Подарок от бота отправлен</b>\n"
        f"ID пользователя: {uid} #bot_gift\n"
        f"Отправитель: <b>{uname_info}</b>\n"
        f"Подарок: {gift_emoji} <b>{gift_name}</b>\n"
        f"Стоимость: {price} ⭐\n"
        f"Получатель: {recip_info}\n"
        + (f"Подпись: <i>{message_text}</i>\n" if message_text and message_text != "auto" else "")
        + f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

# ════════════════════════════════════════
#  CALLBACK: Вывод (Выдано / Отклонено)
# ════════════════════════════════════════

@dp.callback_query(F.data.startswith("wd_"))
async def on_withdraw_cb(cb: CallbackQuery):
    parts = cb.data.split("_")  # wd_done_<wid>_<uid>
    action = parts[1]  # done / reject
    uid = int(parts[3]) if len(parts) > 3 else 0
    u = await db.get_user(uid) if uid else None
    name = u.get("first_name","?") if u else "?"

    if action == "done":
        text = f"✅ <b>Выдано!</b> Обработал: {_html.escape(cb.from_user.first_name or _EMPTY)}"
        status = "выдан"
    else:
        text = f"❌ <b>Отклонено.</b> Отклонил: {_html.escape(cb.from_user.first_name or _EMPTY)}"
        status = "отклонён"
        # Refund if rejected (optional — commented out; uncomment if needed)
        # if u: await db.add_to_balance(uid, price)  # requires storing price

    try:
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.reply(text, parse_mode="HTML")
    except Exception: pass

    # Notify user
    if uid:
        try:
            emoji = "✅" if action == "done" else "❌"
            await bot.send_message(uid,
                f"{emoji} Ваш запрос на подарок <b>{status}</b>.\n"
                f"Если есть вопросы — напишите владельцу.",
                parse_mode="HTML")
        except Exception: pass

    await cb.answer()

# ════════════════════════════════════════
#  BROADCAST via log group
# ════════════════════════════════════════

pending_broadcasts: dict[str, dict] = {}  # bid -> {from_uid, message}

@dp.callback_query(F.data.startswith("bc_"))
async def on_broadcast_cb(cb: CallbackQuery):
    parts = cb.data.split("_", 2)
    action = parts[1]
    bid = parts[2] if len(parts) > 2 else ""

    if action == "send" and bid in pending_broadcasts:
        bdata = pending_broadcasts.pop(bid)
        orig_msg: Message = bdata["message"]
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.message.reply("📤 Рассылка запущена...", parse_mode="HTML")
        except Exception: pass

        users = await db.get_all_users()
        sent, fail = 0, 0
        for u in users:
            try:
                await orig_msg.copy_to(u["user_id"])
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                fail += 1
        try:
            await cb.message.reply(
                f"✅ <b>Рассылка завершена</b>\n📤 Отправлено: {sent}\n❌ Ошибок: {fail}",
                parse_mode="HTML")
        except Exception: pass

    elif action == "cancel" and bid in pending_broadcasts:
        pending_broadcasts.pop(bid, None)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.message.reply("❌ Рассылка отменена.")
        except Exception: pass

    await cb.answer()

# Handler: admin sends message to broadcast thread
@dp.message(F.message_thread_id == LOG_THREAD_BROADCAST)
async def on_broadcast_msg(message: Message):
    if message.from_user.id not in ADMIN_IDS + DEV_IDS:
        return
    if message.text and message.text.startswith("/"):
        return  # skip commands

    bid = str(int(time.time()))
    pending_broadcasts[bid] = {"from_uid": message.from_user.id, "message": message}

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Разослать всем", callback_data=f"bc_send_{bid}"),
        InlineKeyboardButton(text="❌ Отменить", callback_data=f"bc_cancel_{bid}"),
    ]])
    _sname = _html.escape(message.from_user.first_name or _QM)
    await message.reply(
        f"📢 <b>Подтвердите рассылку</b>\n"
        f"Отправитель: {_sname}\n"
        f"Получателей: {len(await db.get_all_users())} чел.",
        parse_mode="HTML",
        reply_markup=kb)

# ════════════════════════════════════════
#  BOT HANDLERS
# ════════════════════════════════════════

@dp.message(CommandStart())
async def cmd_start(message: Message):
    user = message.from_user

    # ── 1. DB — wrapped so any DB error returns gracefully ──
    try:
        existed = await db.get_user(user.id)
        u = await db.ensure_user(user.id, user.username or "", user.first_name or "")
    except Exception as e:
        logger.error(f"[cmd_start] DB error uid={user.id}: {e}")
        try:
            await message.answer("❌ Временная ошибка сервера. Попробуйте ещё раз.")
        except Exception: pass
        return

    # ── 2. Ban check — wrapped ──
    try:
        if await db.is_banned(user.id):
            await message.answer(
                "⛔ <b>Вы заблокированы.</b>\n"
                "Обратитесь к администратору, если считаете это ошибкой.",
                parse_mode="HTML")
            return
    except Exception as e:
        logger.warning(f"[cmd_start] is_banned error: {e}")

    # ── 3. SEND GREETING — always, before any logging ──
    try:
        safe_name = _html.escape(user.first_name or "Игрок")
        is_new = not existed
        greeting = (
            f"🎉 <b>Добро пожаловать в TopLuck Casino!</b>\n\n"
            f"👋 Привет, <b>{safe_name}</b>!\n\n"
            f"🍀 Испытай удачу в рулетке, участвуй в PVP-розыгрышах и покупай подарки!\n\n"
            f"💰 Стартовый баланс: <b>{u['balance']}</b> монет\n"
            f"⭐ 10 монет = 1 Telegram Star\n\n"
            f"Нажми кнопку ниже чтобы начать:"
        ) if is_new else (
            f"👋 С возвращением, <b>{safe_name}</b>!\n\n"
            f"🍀 <b>TopLuck Casino</b> ждёт тебя!\n\n"
            f"💰 Баланс: <b>{u['balance']}</b> монет\n\n"
            f"Открывай казино:"
        )
        kb_inline = None
        if WEBAPP_URL and WEBAPP_URL.startswith("https://"):
            kb_inline = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🎰 Открыть TopLuck Casino", web_app=WebAppInfo(url=WEBAPP_URL))]])
        await message.answer(greeting, reply_markup=kb_inline, parse_mode="HTML")
    except Exception as e:
        logger.error(f"[cmd_start] answer error uid={user.id}: {e}")

    # ── 4. All side-effects AFTER greeting, fire-and-forget ──

    # Referral — only credit for brand-new users (existed=False means new)
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_") and not existed:
        asyncio.create_task(_handle_referral(user, parts[1]))

    if len(parts) > 1 and parts[1].startswith("gift_request"):
        for admin_id in ADMIN_IDS:
            asyncio.create_task(_safe_send(admin_id,
                f"📦 Пользователь <b>{_html.escape(user.first_name or _QM)}</b> (ID: <code>{user.id}</code>) "
                f"написал боту по заявке на подарок."))

    # Log new user — background task, NEVER blocks greeting
    if not existed:
        fire_log(log_new_user(user.id, user.first_name or "", user.username or "", u.get("balance", 10)))

async def _safe_send(uid: int, text: str, parse_mode: str = "HTML"):
    """Send a message safely without raising."""
    try:
        await bot.send_message(uid, text, parse_mode=parse_mode)
    except Exception as e:
        logger.warning(f"[_safe_send] uid={uid}: {e}")

async def _handle_referral(user, param: str):
    """Handle referral bonus in background."""
    try:
        ref_id = int(param.split("_")[1])
        if ref_id == user.id:
            return
        ref_u = await db.get_user(ref_id)
        if not ref_u:
            return
        nb = await db.add_to_balance(ref_id, 10)
        await db.add_history(ref_id, "ref", 10, f"Реферал: {user.first_name or chr(63)}")
        await db.set_referrer(user.id, ref_id)
        await db.add_xp(ref_id, 50)  # +50 XP for each referral
        try:
            ref_u2 = await db.get_user(ref_id)
            ref_name = ref_u2.get("first_name","?") if ref_u2 else "?"
            fire_log(log_deposit(ref_id, ref_name, 10, nb, f"Реферал (+{user.first_name or chr(63)})"))
        except Exception: pass
        _rname = _html.escape(user.first_name or _QM)
        await _safe_send(ref_id,
            f"🎉 По вашей ссылке зарегистрировался <b>{_rname}</b>!\n"
            f"💰 +10 монет → баланс: <b>{nb}</b>")
    except Exception as e:
        logger.warning(f"[_handle_referral]: {e}")

@dp.message(Command("help"))
async def cmd_help(message: Message):
    uid = message.from_user.id
    is_admin = uid in ADMIN_IDS
    is_dev   = uid in DEV_IDS

    user_cmds = (
        "🎮 <b>Команды пользователя:</b>\n"
        "/start — открыть казино\n"
        "/help — список команд\n"
    )
    admin_cmds = (
        "\n🛠 <b>Команды администратора:</b>\n"
        "/admin — открыть панель управления\n"
        "/info &lt;id&gt; — информация о пользователе\n"
        "/ban &lt;id&gt; [причина] — заблокировать пользователя\n"
        "/unban &lt;id&gt; — разблокировать пользователя\n"
        "/message &lt;id&gt; &lt;текст&gt; — отправить сообщение пользователю\n"
    ) if is_admin else ""
    dev_cmds = (
        "\n💻 <b>Команды разработчика:</b>\n"
        "/database — получить копию базы данных\n"
        "/logs — получить файл логов\n"
    ) if is_dev else ""

    await message.answer(
        f"📋 <b>Команды TopLuck Casino</b>\n\n"
        + user_cmds + admin_cmds + dev_cmds,
        parse_mode="HTML")

@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id not in ADMIN_IDS + DEV_IDS: return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🛠 Открыть панель", web_app=WebAppInfo(url=ADMIN_URL))]])
    await message.answer("🛠 <b>Панель управления TopLuck</b>", reply_markup=kb, parse_mode="HTML")

# ── Admin commands ──

@dp.message(Command("info"))
async def cmd_info(message: Message):
    if message.from_user.id not in ADMIN_IDS + DEV_IDS: return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /info <id>"); return
    try:
        uid = int(parts[1].strip())
    except ValueError:
        await message.answer("Неверный ID"); return

    u = await db.get_user(uid)
    if not u:
        await message.answer(f"❌ Пользователь {uid} не найден."); return

    hist = await db.get_history(uid, limit=5)
    recent = "\n".join([f"  • {h['type']}: {h['amount']} — {h['detail']}" for h in hist]) or "  нет"
    reg = datetime.fromtimestamp(u.get("created_at",0)).strftime("%d.%m.%Y %H:%M") if u.get("created_at") else "?"
    luck = "Авто" if u["luck_pct"] < 0 else (f"ВСЕГДА ВЫИГРЫВАЕТ" if u["luck_pct"]==100 else f"{u['luck_pct']}%")
    banned = "✅ ДА" if await db.is_banned(uid) else "Нет"

    await message.answer(
        f"👤 <b>Информация о пользователе</b>\n\n"
        f"ID: <code>{uid}</code>\n"
        f"Имя: <b>{u.get('first_name','')}</b>\n"
        f"Username: {'@'+u['username'] if u.get('username') else 'нет'}\n"
        f"Зарегистрирован: {reg}\n\n"
        f"💰 Баланс: <b>{u['balance']}</b> 🪙\n"
        f"🎲 Игр: {u['spins']} | 🏆 Побед: {u['wins']}\n"
        f"📈 Выиграно: {u['total_won']} | 📉 Проиграно: {u['total_lost']}\n"
        f"🍀 Удача: {luck}\n"
        f"⛔ Заблокирован: {banned}\n\n"
        f"📋 Последние 5 операций:\n{recent}",
        parse_mode="HTML")

# Pulls every sticker from an official Telegram sticker pack (NFT_STICKER_PACK env var)
# via the official Bot API — no scraping, no third-party services.
async def sync_nft_pack():
    if not NFT_STICKER_PACK:
        return 0
    try:
        pack = await bot.get_sticker_set(NFT_STICKER_PACK)
    except Exception as e:
        logger.warning(f"NFT pack sync failed ({NFT_STICKER_PACK}): {e}")
        return 0
    added = 0
    for i, st in enumerate(pack.stickers, start=1):
        name = f"{pack.title} #{i}" + (f" {st.emoji}" if st.emoji else "")
        ok = await db.add_nft(name, st.file_id, bool(st.is_video), bool(st.is_animated),
                               added_by=0, file_unique_id=st.file_unique_id, source="pack")
        if ok: added += 1
    logger.info(f"NFT pack sync: {added} new / {len(pack.stickers)} total in '{NFT_STICKER_PACK}'")
    return added

_pending_nft = {}  # admin_id -> {file_id, is_video, is_animated, ts}

@dp.message(F.sticker)
async def on_admin_sticker(message: Message):
    if message.from_user.id not in ADMIN_IDS: return
    st = message.sticker
    _pending_nft[message.from_user.id] = {
        "file_id": st.file_id, "file_unique_id": st.file_unique_id,
        "is_video": bool(st.is_video), "is_animated": bool(st.is_animated),
        "ts": time.time(),
    }
    await message.reply("🖼 Стикер получен! Пришлите следующим сообщением название этого NFT (например «Пепе» или «Факел»).")

@dp.message(F.text, ~F.text.startswith("/"))
async def on_admin_nft_name(message: Message):
    uid = message.from_user.id
    if uid not in ADMIN_IDS: return
    pending = _pending_nft.get(uid)
    if not pending or time.time() - pending["ts"] > 600:
        return  # not currently waiting for an NFT name from this admin
    name = message.text.strip()
    if not name: return
    ok = await db.add_nft(name, pending["file_id"], pending["is_video"], pending["is_animated"], uid,
                           file_unique_id=pending.get("file_unique_id",""), source="manual")
    del _pending_nft[uid]
    await message.reply(f"✅ NFT «{name}» добавлен в галерею магазина." if ok else "⚠️ Такой стикер уже есть в галерее.")

@dp.message(Command("ban"))
async def cmd_ban(message: Message):
    if message.from_user.id not in ADMIN_IDS: return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        await message.answer("Использование: /ban <id> [причина]"); return
    try:
        uid = int(parts[1].strip())
    except ValueError:
        await message.answer("Неверный ID"); return
    reason = parts[2].strip() if len(parts) > 2 else "Без причины"

    u = await db.get_user(uid)
    name = u.get("first_name","?") if u else "?"
    await db.set_banned(uid, True, reason)
    await message.answer(f"⛔ Пользователь <b>{name}</b> (ID: {uid}) заблокирован.\nПричина: {reason}", parse_mode="HTML")

    try:
        await bot.send_message(uid,
            f"⛔ <b>Вы заблокированы в TopLuck Casino.</b>\nПричина: {reason}", parse_mode="HTML")
    except Exception: pass

    await log_admin_action(message.from_user.id, message.from_user.first_name,
        "BAN", uid, name, f"Причина: {reason}")

@dp.message(Command("unban"))
async def cmd_unban(message: Message):
    if message.from_user.id not in ADMIN_IDS: return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /unban <id>"); return
    try:
        uid = int(parts[1].strip())
    except ValueError:
        await message.answer("Неверный ID"); return

    u = await db.get_user(uid)
    name = u.get("first_name","?") if u else "?"
    await db.set_banned(uid, False)
    await message.answer(f"✅ Пользователь <b>{name}</b> (ID: {uid}) разблокирован.", parse_mode="HTML")
    try:
        await bot.send_message(uid, "✅ Вы разблокированы в TopLuck Casino.", parse_mode="HTML")
    except Exception: pass
    await log_admin_action(message.from_user.id, message.from_user.first_name,
        "UNBAN", uid, name, "—")

@dp.message(Command("message"))
async def cmd_message(message: Message):
    if message.from_user.id not in ADMIN_IDS: return
    # /message <id> <text>
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("Использование: /message <id> <текст>"); return
    try:
        uid = int(parts[1].strip())
    except ValueError:
        await message.answer("Неверный ID"); return
    text = parts[2]

    try:
        await bot.send_message(uid,
            f"📩 <b>Сообщение от администрации TopLuck:</b>\n\n{text}", parse_mode="HTML")
        await message.answer(f"✅ Сообщение отправлено пользователю {uid}.")
    except TelegramForbiddenError:
        await message.answer(f"❌ Пользователь {uid} заблокировал бота.")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

# ── Dev commands ──

@dp.message(Command("database"))
async def cmd_database(message: Message):
    if message.from_user.id not in DEV_IDS:
        await message.answer("⛔ Нет доступа."); return
    db_path = Path(os.getenv("DB_PATH", "casino.db"))
    if not db_path.exists():
        await message.answer("❌ Файл БД не найден."); return
    await message.answer_document(
        BufferedInputFile(db_path.read_bytes(), filename=f"casino_{datetime.now().strftime('%Y%m%d_%H%M')}.db"),
        caption=f"🗄 База данных TopLuck Casino\n{datetime.now().strftime('%d.%m.%Y %H:%M')}")

@dp.message(Command("logs"))
async def cmd_logs(message: Message):
    if message.from_user.id not in DEV_IDS:
        await message.answer("⛔ Нет доступа."); return
    # Search for log file in multiple locations
    possible = ["topluck.log", "bot.log", "app.log", "/tmp/topluck.log",
                str(BASE / "topluck.log"), str(BASE / "bot.log")]
    log_path = None
    for p in possible:
        if Path(p).exists():
            log_path = Path(p); break
    if not log_path:
        # Try Python logging file handler
        import logging
        for h in logging.root.handlers:
            if hasattr(h, 'baseFilename') and Path(h.baseFilename).exists():
                log_path = Path(h.baseFilename); break
    if not log_path:
        await message.answer(
            "ℹ️ Файл логов не найден.\n"
            "Логи пишутся в stdout. Для сохранения запустите:\n"
            "<code>python bot.py 2>&1 | tee topluck.log</code>",
            parse_mode="HTML")
        return
    await message.answer_document(
        BufferedInputFile(log_path.read_bytes(), filename=f"logs_{datetime.now().strftime('%Y%m%d_%H%M')}.txt"),
        caption=f"📋 Логи TopLuck Casino\n{datetime.now().strftime('%d.%m.%Y %H:%M')}")

# ── Payments ──

@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def on_payment(message: Message):
    sp = message.successful_payment
    pl = sp.invoice_payload
    parts = pl.split("_")
    if parts[0] == "coins" and len(parts) == 3:
        uid = int(parts[1])
        if sp.currency != "XTR" or (message.from_user and message.from_user.id != uid):
            logger.warning(f"[payment] отклонён: currency={sp.currency} from={getattr(message.from_user,'id',None)} payload={pl}")
            return
        if not await db.register_payment(sp.telegram_payment_charge_id):
            logger.warning(f"[payment] повтор {sp.telegram_payment_charge_id} — пропущен")
            return
        amount = int(sp.total_amount)          # доверяем сумме от Telegram, а не payload
        coins = amount * 10  # 1 star = 10 coins
        nb = await db.add_to_balance(uid, coins)
        await db.add_history(uid, "deposit", coins, f"Пополнение через Stars ({amount} ⭐)")
        await message.answer(f"✅ Оплата прошла!\n⭐ {amount} Stars → 💰 +{coins} монет\nБаланс: <b>{nb}</b>", parse_mode="HTML")
        u = await db.get_user(uid)
        name = u.get("first_name","?") if u else "?"
        fire_log(log_deposit(uid, name, amount, nb, "Telegram Stars"))

# ════════════════════════════════════════
#  DAILY BACKUP at 00:00
# ════════════════════════════════════════

async def daily_backup():
    while True:
        now = datetime.now()
        # Seconds until next 00:00
        secs = ((24 - now.hour - 1) * 3600 + (60 - now.minute - 1) * 60 + (60 - now.second))
        await asyncio.sleep(secs)
        await send_backup()
        try:
            n = await db.prune_glogs(30)
            if n: logger.info(f"[maintenance] удалено старых логов: {n}")
        except Exception as e:
            logger.warning(f"prune_glogs: {e}")

async def send_backup():
    db_path = Path(os.getenv("DB_PATH", "casino.db"))
    log_path = Path("topluck.log")
    ts = datetime.now().strftime('%d.%m.%Y %H:%M')
    caption = f"💾 <b>Автобэкап TopLuck Casino</b>\nВремя: {ts}"

    if db_path.exists():
        snap = Path("cache") / "backup_snapshot.db"
        try:
            snap.parent.mkdir(exist_ok=True)
            if snap.exists(): snap.unlink()
            await db.snapshot(str(snap))                         # согласованная копия, а не сырой файл при включённом WAL
            raw = await asyncio.to_thread(snap.read_bytes)
            fname = f"casino_{ts.replace(':','').replace(' ','_')}.db"
            if len(raw) > 45 * 1024 * 1024:                      # лимит Telegram — 50 МБ
                import gzip
                raw = await asyncio.to_thread(gzip.compress, raw, 6); fname += ".gz"
            if len(raw) > 49 * 1024 * 1024:
                logger.error(f"Backup DB слишком большой даже в архиве: {len(raw)//1048576} МБ")
            else:
                await bot.send_document(chat_id=LOG_GROUP_ID, message_thread_id=LOG_THREAD_BACKUP,
                    document=BufferedInputFile(raw, filename=fname), caption=caption, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"Backup DB error: {e}")
        finally:
            try: snap.unlink()
            except Exception: pass

    if log_path.exists():
        try:
            await bot.send_document(
                chat_id=LOG_GROUP_ID,
                message_thread_id=LOG_THREAD_BACKUP,
                document=BufferedInputFile(log_path.read_bytes(), filename=f"logs_{ts.replace(':','').replace(' ','_')}.txt"),
                caption=f"📋 Логи на {ts}")
        except Exception as e:
            logger.warning(f"Backup logs error: {e}")

# ════════════════════════════════════════
#  HTTP API
# ════════════════════════════════════════

async def api_user(req: web.Request):
    uid = int(req.match_info["uid"])
    u = await db.get_user(uid)
    if not u: return web.json_response({"error":"not found"}, status=404)
    return web.json_response(u)

async def api_ensure_user(req: web.Request):
    data = await req.json()
    uid = int(data.get("user_id", 0))
    if not uid: return web.json_response({"error":"no uid"}, status=400)
    username   = _clean_name(data.get("username", ""), 40)
    first_name = _clean_name(data.get("first_name", ""), 64)
    _sig = req.get("tg_user") or {}
    if _sig and int(_sig.get("id", 0)) == uid:                  # данные из подписи Telegram, а не из тела запроса
        username   = _clean_name(_sig.get("username", ""), 40)
        first_name = _clean_name(_sig.get("first_name", ""), 64)
    # Check if user exists before ensure (to detect new registrations)
    existed = await db.get_user(uid)
    u = await db.ensure_user(uid, username, first_name)
    # Log new users who register through the mini app (not via /start)
    if not existed:
        await log_new_user(uid, first_name, username, u.get("balance", 10))
    return web.json_response(u)

async def api_history(req: web.Request):
    uid = int(req.match_info["uid"])
    return web.json_response(await db.get_history(uid))

async def api_invoice(req: web.Request):
    uid    = int(req.rel_url.query.get("uid", 0))
    amount = max(10, min(int(req.rel_url.query.get("amount", 50)), 10000))
    if not uid: return web.json_response({"error":"no uid"}, status=400)
    try:
        await bot.send_invoice(chat_id=uid, title=f"💰 {amount} монет",
            description=f"Пополнение баланса на {amount} монет",
            payload=f"coins_{uid}_{amount}", currency="XTR",
            prices=[LabeledPrice(label=f"{amount} монет", amount=amount)])
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

_gifts_cache = {"ts": 0.0, "data": None}
_GIFTS_TTL = 300   # каталог подарков меняется редко — не дёргаем Telegram на каждый заход

# ── Медиа подарков: при старте и раз в час качаем актуальные подарки и сохраняем лёгкими файлами ──
#   .tgs (Lottie)  -> анимированный WebP (нужен пакет rlottie-python), .webm -> как есть, статика -> .webp
#   Браузеру отдаём через /api/gift_media/<file_id>.<ext> — это обычная <img>/<video>, без Lottie на клиенте.
GIFT_MEDIA_DIR = Path(__file__).parent / "cache" / "gift_media"
GIFT_SYNC_INTERVAL = 3600
GIFT_WEBP_SIZE, GIFT_WEBP_FPS, GIFT_WEBP_MAX_FRAMES, GIFT_WEBP_QUALITY = 128, 20, 60, 65
_rlottie_warned = False

def _media_for(file_id):
    """-> {'media_url','media_type'} если файл уже подготовлен, иначе {}."""
    if not file_id: return {}
    for ext, typ in (("webp", "image"), ("webm", "video")):
        if (GIFT_MEDIA_DIR / f"{file_id}.{ext}").exists():
            return {"media_url": f"/api/gift_media/{file_id}.{ext}", "media_type": typ}
    return {}

def _tgs_to_webp(data: bytes, out: Path, size: int = None, fps: int = None,
                 max_frames: int = None, quality: int = None) -> bool:
    """Синхронно (вызывается в потоке): TGS -> анимированный WebP."""
    size = size or GIFT_WEBP_SIZE; fps = fps or GIFT_WEBP_FPS
    max_frames = max_frames or GIFT_WEBP_MAX_FRAMES; quality = quality or GIFT_WEBP_QUALITY
    global _rlottie_warned
    try:
        import gzip
        from rlottie_python import LottieAnimation
    except Exception:
        if not _rlottie_warned:
            _rlottie_warned = True
            logger.warning("Для конвертации подарков в WebP установите: pip install rlottie-python (пока работает старый Lottie-режим)")
        return False
    try:
        anim = LottieAnimation.from_data(gzip.decompress(data).decode("utf-8"))
        total = max(1, anim.lottie_animation_get_totalframe())
        src_fps = anim.lottie_animation_get_framerate() or 60
        dur = total / src_fps
        n = max(2, min(max_frames, round(dur * fps)))
        frames = [anim.render_pillow_frame(frame_num=min(total - 1, int(i * total / n)),
                                           width=size, height=size).convert("RGBA") for i in range(n)]
        tmp = out.with_suffix(".tmp")
        frames[0].save(tmp, format="WEBP", save_all=True, append_images=frames[1:], duration=max(20, int(1000 * dur / n)),
                       loop=0, quality=quality, method=4, alpha_quality=85)
        tmp.replace(out)
        return True
    except Exception as e:
        logger.warning(f"tgs->webp failed: {e}")
        return False

# ── Эмодзи интерфейса (assets/emoji): *.tgs -> лёгкий анимированный WebP рядом с исходником ──
EMOJI_DIR = Path(__file__).parent / "assets" / "emoji"
EMOJI_WEBP_SIZE, EMOJI_WEBP_FPS, EMOJI_WEBP_MAX_FRAMES, EMOJI_WEBP_QUALITY = 96, 24, 72, 80

def _sync_emoji_blocking() -> int:
    done = 0
    for src in sorted(EMOJI_DIR.glob("*.tgs")):
        out = src.with_suffix(".webp")
        try:
            if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
                continue
            if _tgs_to_webp(src.read_bytes(), out, EMOJI_WEBP_SIZE, EMOJI_WEBP_FPS,
                            EMOJI_WEBP_MAX_FRAMES, EMOJI_WEBP_QUALITY):
                done += 1
        except Exception as e:
            logger.warning(f"emoji {src.name}: {e}")
    return done

async def sync_emoji_assets(timeout: float = 60.0):
    """Вызывается при старте до поднятия веба: эмодзи сразу доступны как WebP (на главной нет «мигания»)."""
    if not EMOJI_DIR.exists(): return
    try:
        n = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, _sync_emoji_blocking), timeout)
        logger.info(f"Эмодзи: сконвертировано {n} анимаций в WebP")
    except asyncio.TimeoutError:
        logger.warning("Конвертация эмодзи не уложилась в %.0f с — продолжит работу в фоне", timeout)
    except Exception as e:
        logger.warning(f"sync_emoji_assets: {e}")

async def ensure_media(file_id, is_animated, is_video) -> bool:
    if not file_id: return False
    GIFT_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    if _media_for(file_id): return True
    f = await bot.get_file(file_id)
    buf = await bot.download_file(f.file_path)
    data = buf.read() if hasattr(buf, "read") else buf
    if is_animated:
        return await asyncio.get_running_loop().run_in_executor(None, _tgs_to_webp, data, GIFT_MEDIA_DIR / f"{file_id}.webp")
    ext = "webm" if is_video else "webp"
    (GIFT_MEDIA_DIR / f"{file_id}.{ext}").write_bytes(data)
    return True

async def _fetch_gifts_list():
    result = await bot.get_available_gifts()
    gifts_list = []
    for gift in result.gifts:
        st = gift.sticker
        gifts_list.append({
            "id": gift.id,
            "emoji": st.emoji if st else "🎁",
            "sticker_file_id": st.file_id if st else None,
            "sticker_is_animated": bool(st.is_animated) if st else False,  # .tgs (Lottie)
            "sticker_is_video":    bool(st.is_video) if st else False,     # .webm
            "star_count": gift.star_count,
            "total_count": gift.total_count,
            "remaining_count": gift.remaining_count,
            "is_limited": gift.total_count is not None,
            "can_be_upgraded": getattr(gift, "can_be_upgraded", False),
        })
    gifts_list.sort(key=lambda g: (g["star_count"] or 0))     # в магазине — от дешёвых к дорогим
    _gifts_cache["data"] = {"gifts": gifts_list}; _gifts_cache["ts"] = time.time()
    return gifts_list

async def sync_gift_media():
    gifts = await _fetch_gifts_list()
    items = [(g["sticker_file_id"], g["sticker_is_animated"], g["sticker_is_video"]) for g in gifts if g["sticker_file_id"]]
    try:                                         # стикеры «от владельца» (NFT) тоже готовим заранее
        for n in await db.get_nfts():
            if n.get("sticker_file_id"): items.append((n["sticker_file_id"], bool(n.get("is_animated")), bool(n.get("is_video"))))
    except Exception: pass
    done = failed = 0
    for fid, anim, vid in items:
        try:
            if _media_for(fid): continue
            ok = await ensure_media(fid, anim, vid)
            done += 1 if ok else 0; failed += 0 if ok else 1
        except Exception as e:
            failed += 1; logger.warning(f"gift media {fid[:12]}…: {e}")
        await asyncio.sleep(0.05)
    keep = {f"{fid}.{e}" for fid, _, _ in items for e in ("webp", "webm")}   # чистим устаревшее (подарков уже нет)
    if GIFT_MEDIA_DIR.exists():
        for fp in GIFT_MEDIA_DIR.iterdir():
            if fp.name not in keep and fp.suffix in (".webp", ".webm", ".tmp"):
                try: fp.unlink()
                except Exception: pass
    logger.info(f"gift media sync: {len(items)} стикеров, новых {done}, ошибок {failed}")

async def gift_media_loop():
    while True:
        try: await sync_gift_media()
        except Exception as e: logger.warning(f"gift media sync failed: {e}")
        await asyncio.sleep(GIFT_SYNC_INTERVAL)

async def api_gift_media(req: web.Request):
    name = req.match_info["name"]
    if not re.fullmatch(r"[A-Za-z0-9_\-]{5,200}\.(webp|webm)", name):
        return web.Response(status=400)
    fp = GIFT_MEDIA_DIR / name
    if not fp.exists(): return web.Response(status=404)
    ctype = "video/webm" if name.endswith(".webm") else "image/webp"
    return web.Response(body=fp.read_bytes(), content_type=ctype,
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

def _gifts_with_media(gifts):
    return [{**g, **_media_for(g.get("sticker_file_id"))} for g in gifts]

async def api_get_gifts(req: web.Request):
    hdr = {"Cache-Control": "public, max-age=120"}
    if _gifts_cache["data"] is not None and time.time() - _gifts_cache["ts"] < _GIFTS_TTL:
        return web.json_response({"gifts": _gifts_with_media(_gifts_cache["data"]["gifts"])}, headers=hdr)
    try:
        gifts_list = await _fetch_gifts_list()
        return web.json_response({"gifts": _gifts_with_media(gifts_list)}, headers=hdr)
    except Exception as e:
        if _gifts_cache["data"] is not None:       # Telegram недоступен — отдаём последний удачный каталог
            return web.json_response({"gifts": _gifts_with_media(_gifts_cache["data"]["gifts"])})
        logger.error(f"get_available_gifts: {e}")
        return web.json_response({"error": str(e), "gifts": []}, status=500)

# Proxies a Telegram sticker file (.tgs — gzipped Lottie JSON) to the browser.
# Keeps the bot token server-side; the frontend just fetches /api/sticker/{file_id}.
_STICKER_DIR = Path(__file__).parent / "cache" / "stickers"
_sticker_mem: dict[str, tuple[bytes, str]] = {}
_STICKER_MEM_MAX = 300

def _sticker_ctype(path: str) -> str:
    path = (path or "").lower()
    if path.endswith(".webm"): return "video/webm"
    if path.endswith(".webp"): return "image/webp"
    if path.endswith(".png"):  return "image/png"
    if path.endswith((".jpg", ".jpeg")): return "image/jpeg"
    return "application/octet-stream"          # .tgs (gzipped Lottie)

async def api_sticker(req: web.Request):
    file_id = req.match_info["file_id"]
    if not file_id.replace("_", "").replace("-", "").isalnum() or len(file_id) > 200:
        return web.json_response({"error": "bad id"}, status=400)
    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    hit = _sticker_mem.get(file_id)
    if hit is None:                                    # диск
        f_ = _STICKER_DIR / file_id
        m_ = _STICKER_DIR / (file_id + ".ct")
        if f_.exists() and m_.exists():
            hit = (f_.read_bytes(), m_.read_text())
    if hit is None:                                    # Telegram (один раз на стикер за всё время)
        try:
            f = await bot.get_file(file_id)
            buf = await bot.download_file(f.file_path)
            data = buf.read() if hasattr(buf, "read") else buf
            hit = (data, _sticker_ctype(f.file_path))
            _STICKER_DIR.mkdir(parents=True, exist_ok=True)
            (_STICKER_DIR / file_id).write_bytes(data)
            (_STICKER_DIR / (file_id + ".ct")).write_text(hit[1])
        except Exception as e:
            logger.warning(f"sticker proxy error ({file_id}): {e}")
            return web.json_response({"error": "sticker unavailable"}, status=404)
    if len(_sticker_mem) >= _STICKER_MEM_MAX:
        _sticker_mem.pop(next(iter(_sticker_mem)))
    _sticker_mem[file_id] = hit
    return web.Response(body=hit[0], content_type=hit[1], headers=headers)

# ── NFT GALLERY (admin-curated, populated by forwarding stickers to the bot) ──
async def api_nft_gallery(req: web.Request):
    nfts = await db.get_nfts()
    return web.json_response({"nfts": [{**n, **_media_for(n.get("sticker_file_id"))} for n in nfts]})

async def api_admin_delete_nft(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    nft_id = int(req.match_info["nft_id"])
    await db.delete_nft(nft_id)
    return web.json_response({"ok": True})

async def api_admin_resync_nft_pack(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    if not NFT_STICKER_PACK:
        return web.json_response({"error": "NFT_STICKER_PACK не задан в .env"}, status=400)
    added = await sync_nft_pack()
    return web.json_response({"ok": True, "added": added, "pack": NFT_STICKER_PACK})

_gift_locks: dict[int, asyncio.Lock] = {}

async def api_gift_buy(req: web.Request):
    """Сериализуем покупки подарков одного игрока: проверка баланса -> отправка подарка
    (реальные Stars бота!) -> списание. Без лока параллельные запросы дарили подарки бесплатно."""
    uid = req.get("tg_uid") or 0
    lock = _gift_locks.setdefault(int(uid), asyncio.Lock())
    async with lock:
        return await _api_gift_buy_inner(req)

async def _gift_info(gift_id: str):
    """Цена/эмодзи подарка — ТОЛЬКО из каталога на сервере (раньше цену присылал клиент и её можно было занизить)."""
    if gift_id == "random_nft":
        return {"stars": 400, "emoji": "💎", "name": "Рандомный НФТ"}
    gl = None
    if _gifts_cache["data"] is not None and time.time() - _gifts_cache["ts"] < _GIFTS_TTL:
        gl = _gifts_cache["data"]["gifts"]
    else:
        try: gl = await _fetch_gifts_list()
        except Exception: gl = (_gifts_cache["data"] or {}).get("gifts") or []
    for g in gl:
        if str(g.get("id")) == gift_id:
            em = g.get("emoji") or "🎁"
            return {"stars": int(g.get("star_count") or 0), "emoji": em, "name": em}
    return None

async def _api_gift_buy_inner(req: web.Request):
    try:
        data = await req.json()
        uid = int(data.get("user_id", 0))
        recipient_id = int(data.get("recipient_id") or uid)
    except Exception:
        return web.json_response({"error": "bad request"}, status=400)
    gift_id   = str(data.get("gift_id", ""))[:200]
    source    = str(data.get("source", "bot"))
    anonymous = bool(data.get("anonymous", False))
    message_text = data.get("message")
    message_text = str(message_text).strip()[:255] if message_text else None

    if not uid or recipient_id <= 0: return web.json_response({"error": "bad request"}, status=400)
    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "user not found"}, status=404)
    if await db.is_banned(uid):
        return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)

    info = await _gift_info(gift_id) if gift_id else None
    if not info or info["stars"] <= 0:
        return web.json_response({"error": "❌ Этот подарок больше недоступен."}, status=400)
    price = info["stars"] * 10           # 1 звезда = 10 монет
    gift_emoji, gift_name = info["emoji"], info["name"]
    _sig = req.get("tg_user") or {}
    sender_name = None if anonymous else (_clean_name(_sig.get("first_name")) if int(_sig.get("id", 0)) == uid else "") or _clean_name(u.get("first_name"))
    e_name, e_gift = _html.escape(sender_name or "?"), _html.escape(gift_name)

    async def _refund():
        try: await db.add_to_balance(uid, price)
        except Exception as e: logger.error(f"gift refund failed uid={uid}: {e}")

    if source == "bot" and gift_id != "random_nft":
        caption = None
        if message_text and message_text != "auto":
            caption = message_text[:255]
        elif not anonymous and sender_name:
            caption = f"От {sender_name} 🎁"
        if await db.try_debit(uid, price) is None:             # списываем ДО отправки (реальные Stars бота)
            return web.json_response({"error": "Недостаточно монет на балансе!"}, status=400)
        try:
            await bot.send_gift(user_id=recipient_id, gift_id=gift_id, text=caption)
        except TelegramForbiddenError:
            await _refund()
            return web.json_response({"error": "❌ Пользователь заблокировал бота. Монеты не списаны."}, status=400)
        except TelegramBadRequest as e:
            await _refund()
            s_ = str(e).lower()
            fire_log(log_error("api_gift_buy/bot", str(e)))
            if "not enough stars" in s_ or "insufficient" in s_ or "STARGIFT_USAGE_LIMITED" in str(e):
                return web.json_response({"error": "⚠️ У бота недостаточно звёзд. Монеты не списаны."}, status=400)
            if "gift_id_invalid" in s_ or "invalid gift" in s_:
                return web.json_response({"error": "❌ Этот подарок больше недоступен. Монеты не списаны."}, status=400)
            return web.json_response({"error": "❌ Не удалось отправить подарок. Монеты не списаны."}, status=400)
        except Exception as e:
            await _refund()
            fire_log(log_error("api_gift_buy/bot/unexpected", str(e)))
            return web.json_response({"error": "❌ Ошибка сервера. Монеты не списаны."}, status=500)

        new_bal = int((await db.get_user(uid) or {}).get("balance", 0))
        await db.add_history(uid, "gift_sent", price, f"Подарок → {recipient_id}: {gift_emoji} (⭐{price})")
        uname = (await db.get_user(uid) or {}).get("first_name", "?")
        _bg_name = gift_name if gift_name.startswith(gift_emoji) else f"{gift_emoji} {gift_name}"
        fire_log(log_bot_gift(uid, sender_name or uname, _bg_name, gift_emoji, price,
                              recipient_id, anonymous, message_text))
        return web.json_response({"ok": True, "new_balance": new_bal})

    # Подарок от владельца (заявка на ручную выдачу)
    if recipient_id != uid:
        try:
            await bot.send_chat_action(chat_id=recipient_id, action="typing")
        except TelegramForbiddenError:
            return web.json_response({"error": "❌ Получатель заблокировал бота. Монеты не списаны."}, status=400)
        except Exception: pass
    new_bal = await db.try_debit(uid, price)
    if new_bal is None:
        return web.json_response({"error": "Недостаточно монет на балансе!"}, status=400)
    await db.add_history(uid, "gift_sent", price, f"Заявка владельцу: {gift_emoji} {gift_name} (⭐{price})")

    withdraw_id = str(int(time.time()))
    _display_name = gift_name if gift_name.startswith(gift_emoji) else f"{gift_emoji} {gift_name}"
    fire_log(log_withdraw_request(uid, sender_name or "?", _display_name,
                                  price, recipient_id, anonymous, message_text, withdraw_id))
    sender_info = "Аноним 🎭" if anonymous else f"{e_name} (ID: {uid})"
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id,
                f"📦 <b>Заявка на подарок</b>\n"
                f"Покупатель: {sender_info}\n"
                f"Подарок: {gift_emoji} <b>{e_gift}</b> ({price} ⭐)\n"
                f"Получатель: <code>{recipient_id}</code>",
                parse_mode="HTML")
        except Exception: pass
    try:
        await bot.send_message(uid,
            f"📨 <b>Заявка принята!</b>\n\nВы заказали: {gift_emoji} <b>{e_gift}</b> ({price} ⭐)\n"
            f"Владелец получил уведомление.",
            parse_mode="HTML")
    except Exception: pass
    return web.json_response({"ok": True, "new_balance": new_bal})

EURO_MULT = {"red":2,"black":2,"green":14,"even":2,"odd":2,"low":2,"high":2,
             "dozen1":3,"dozen2":3,"dozen3":3,"col1":3,"col2":3,"col3":3}
EURO_COL1 = {n for n in range(1,37) if n % 3 == 1}
EURO_COL2 = {n for n in range(1,37) if n % 3 == 2}
EURO_COL3 = {n for n in range(1,37) if n % 3 == 0}

def _euro_check(n, c, bt):
    if bt == "red":    return c == "red"
    if bt == "black":  return c == "black"
    if bt == "green":  return c == "green"
    if bt == "even":   return n != 0 and n % 2 == 0
    if bt == "odd":    return n % 2 == 1
    if bt == "low":    return 1 <= n <= 18
    if bt == "high":   return 19 <= n <= 36
    if bt == "dozen1": return 1 <= n <= 12
    if bt == "dozen2": return 13 <= n <= 24
    if bt == "dozen3": return 25 <= n <= 36
    if bt == "col1":   return n in EURO_COL1
    if bt == "col2":   return n in EURO_COL2
    if bt == "col3":   return n in EURO_COL3
    return False

async def api_spin(req: web.Request):
    data = await req.json()
    uid = int(data.get("user_id", 0))

    # bets: [{type, amount}, ...] — supports multiple simultaneous bet types.
    # Falls back to the old single bet/bet_type shape for backward compatibility.
    raw_bets = data.get("bets")
    try:
        if not isinstance(raw_bets, list) or not raw_bets:
            raw_bets = [{"type": data.get("bet_type",""), "amount": int(data.get("bet",0))}]
        bets = []
        for b in raw_bets[:13]:
            if not isinstance(b, dict): continue
            bt, amt = b.get("type",""), int(b.get("amount",0))
            if bt in EURO_MULT and 0 < amt <= 10**9:
                bets.append({"type": bt, "amount": amt})
    except Exception:
        return web.json_response({"error":"bad bets"}, status=400)
    if not bets:
        return web.json_response({"error":"Выберите тип ставки!"}, status=400)

    u = await db.get_user(uid)
    if not u: return web.json_response({"error":"user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error":"⛔ Вы заблокированы."}, status=403)
    if len(bets) > 13: return web.json_response({"error":"too many bets"}, status=400)
    total_cost = sum(b["amount"] for b in bets)
    # Атомарное списание ставки (защита от параллельных запросов / двойной траты)
    if total_cost <= 0 or await db.try_debit(uid, total_cost) is None:
        return web.json_response({"error":"invalid bet"}, status=400)

    roll = await luck_roll(uid, "european_roulette")

    def net_profit(n, c):
        return sum((b["amount"] * EURO_MULT[b["type"]] - b["amount"]) if _euro_check(n,c,b["type"]) else -b["amount"]
                   for b in bets)

    favorable   = [(n,c) for n,c in ROULETTE_NUMBERS if net_profit(n,c) > 0]
    unfavorable = [(n,c) for n,c in ROULETTE_NUMBERS if net_profit(n,c) <= 0]

    if roll == "win" and favorable:      rn, rc = _rng.choice(favorable)
    elif roll == "lose" and unfavorable: rn, rc = _rng.choice(unfavorable)
    else:                                rn, rc = _rng.choice(ROULETTE_NUMBERS)

    ridx = next(i for i,(n,c) in enumerate(ROULETTE_NUMBERS) if n==rn and c==rc)

    per_bet, total_gain = [], 0
    for b in bets:
        bwon = _euro_check(rn, rc, b["type"])
        bgain = b["amount"] * EURO_MULT[b["type"]] if bwon else 0
        total_gain += bgain
        per_bet.append({"type": b["type"], "amount": b["amount"], "won": bwon, "gain": bgain})

    profit = total_gain - total_cost
    won = profit > 0
    new_bal = await db.add_to_balance(uid, total_gain)   # ставка уже списана выше
    await db.log_game_result("european_roulette", uid, total_cost, total_gain)

    types_str = "+".join(b["type"] for b in bets)
    if profit >= 0:
        await db.add_history(uid, "win", total_gain, f"Европ. рулетка: {rn} {rc} ({types_str})")
        await db.update_spin_stats(uid, True, total_gain, 0)
        asyncio.create_task(db.add_xp(uid, max(1, profit // 10) if profit>0 else 1))
    else:
        await db.add_history(uid, "lose", total_cost - total_gain, f"Европ. рулетка: {rn} {rc} ({types_str})")
        await db.update_spin_stats(uid, False, total_gain, total_cost - total_gain)
        asyncio.create_task(_passive_ref_income(uid, total_cost - total_gain))
        asyncio.create_task(db.add_xp(uid, max(1, total_cost // 100)))

    u2 = await db.get_user(uid)
    name = u2.get("first_name","?") if u2 else "?"
    fire_log(log_game(uid, name, "Европейская рулетка", total_cost,
                      "Выигрыш" if won else "Проигрыш", total_gain, new_bal))

    return web.json_response({
        "result_n": rn, "result_c": rc, "result_index": ridx,
        "won": won, "gain": total_gain, "cost": total_cost, "profit": profit,
        "bets": per_bet, "new_balance": new_bal,
    })

async def _enrich_bets(bets):
    enriched = []
    for b in bets:
        u = await db.get_user(b["user_id"])
        name = (u.get("first_name") or u.get("username") or f"ID{b['user_id']}") if u else f"ID{b['user_id']}"
        enriched.append({**b, "player_name": name})
    return enriched

async def api_gta_lobby(req: web.Request):
    lobby = await db.get_open_lobby()
    if not lobby:
        lid = await db.create_lobby(); lobby = await db.get_lobby(lid)
    bets = await _enrich_bets(await db.get_lobby_bets(lobby["id"]))
    return web.json_response({"lobby": lobby, "bets": bets})

async def api_gta_bet(req: web.Request):
    data = await req.json()
    uid, amount = int(data.get("user_id",0)), int(data.get("amount",0))
    u = await db.get_user(uid)
    if not u: return web.json_response({"error":"user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error":"⛔ Вы заблокированы."}, status=403)
    if amount <= 0 or amount > u["balance"]: return web.json_response({"error":"invalid amount"}, status=400)
    lobby = await db.get_open_lobby()
    if not lobby:
        lid = await db.create_lobby(); lobby = await db.get_lobby(lid)
    if lobby["status"] != "open": return web.json_response({"error":"lobby not open"}, status=400)
    if await db.try_debit(uid, amount) is None:
        return web.json_response({"error":"invalid amount"}, status=400)
    try:
        _placed = await db.place_gta_bet(lobby["id"], uid, amount)
    except Exception:
        _placed = False
    if not _placed:                                              # лобби успело закрыться — возвращаем ставку
        await db.add_to_balance(uid, amount)
        return web.json_response({"error": "Раунд уже начался — попробуй ещё раз"}, status=409)
    # History recorded after spin result (win or lose), not during betting
    bets = await db.get_lobby_bets(lobby["id"])
    unique = len({b["user_id"] for b in bets})
    lid = lobby["id"]
    new_deadline = time.time() + GTA_SPIN_DELAY
    await db.set_lobby_deadline(lid, new_deadline)
    if unique >= GTA_MIN_PLAYERS:
        _t = gta_timers.get(lid)
        if _t is None or _t.done():                          # дедлайн уже продлён в БД — таймер сам его подхватит
            gta_timers[lid] = asyncio.create_task(_gta_timer(lid))
    nb = (await db.get_user(uid))["balance"]
    updated_lobby = await db.get_lobby(lid)
    return web.json_response({"success":True,"new_balance":nb,"lobby_id":lid,"players":unique,
        "pot":updated_lobby["pot"],"deadline":new_deadline})

async def api_gta_status(req: web.Request):
    lid = int(req.match_info["lid"])
    lobby = await db.get_lobby(lid)
    if not lobby: return web.json_response({"error":"not found"}, status=404)
    bets = await _enrich_bets(await db.get_lobby_bets(lid))
    return web.json_response({"lobby":lobby,"bets":bets})

async def _gta_timer(lid):
    """Ждёт дедлайн лобби (он продлевается каждой ставкой) и запускает розыгрыш. Таймер никогда не отменяется
    снаружи — раньше отмена посреди розыгрыша могла оставить лобби вечно «крутящимся» вместе со ставками."""
    try:
        while True:
            lobby = await db.get_lobby(lid)
            if not lobby or lobby["status"] != "open": return
            wait = (lobby["deadline"] or 0) - time.time()
            if wait <= 0: break
            await asyncio.sleep(min(wait, 3))
        await _gta_run(lid)
    except Exception:
        logger.exception(f"[pvp] timer lobby {lid}")
    finally:
        gta_timers.pop(lid, None)

async def _gta_refund(lid, why="мало игроков"):
    res = await db.cancel_lobby(lid)
    for uid_, amt in (res or []):
        try: await db.add_history(uid_, "win", amt, f"PVP #{lid}: ставка возвращена ({why})")
        except Exception: pass
    if res: logger.info(f"[pvp] лобби {lid} отменено ({why}), возвращено ставок: {len(res)}")

GTA_SOLO_TIMEOUT = int(os.getenv("GTA_SOLO_TIMEOUT", 180))

async def _gta_janitor():
    """Чинит «залипшие» лобби: после перезапуска бота (таймеры потеряны), упавший розыгрыш, игрок один в лобби."""
    await asyncio.sleep(3)
    while True:
        try:
            now = time.time()
            for lb in await db.get_unfinished_lobbies():
                lid = lb["id"]
                bets = await db.get_lobby_bets(lid)
                if not bets: continue
                uniq = len({b["user_id"] for b in bets})
                last = lb["deadline"] or lb["created_at"] or 0
                if lb["status"] == "spinning":
                    if now - last > 30: await _gta_run(lid, recover=True)
                elif uniq >= GTA_MIN_PLAYERS:
                    if now > last + 10 and lid not in gta_timers:
                        gta_timers[lid] = asyncio.create_task(_gta_timer(lid))
                elif now > last + GTA_SOLO_TIMEOUT:
                    await _gta_refund(lid, "никто не присоединился")
        except Exception:
            logger.exception("[pvp] janitor")
        await asyncio.sleep(20)

async def _gta_run(lid, recover=False):
    lobby = await db.get_lobby(lid)
    if not lobby: return
    if lobby["status"] == "open":
        if not await db.begin_spin(lid): return          # атомарно: дальше ставки не принимаются, банк финальный
    elif not (recover and lobby["status"] == "spinning"):
        return
    bets = await db.get_lobby_bets(lid)
    if not bets:
        await db.cancel_lobby(lid); return
    if len({b["user_id"] for b in bets}) < GTA_MIN_PLAYERS:
        await _gta_refund(lid); return
    pot = total = sum(b["amount"] for b in bets)
    global_k = await db.get_global_luck_coeff()

    luck_map = {}
    for b in bets:
        luck_map[b["user_id"]] = await db.get_luck(b["user_id"])

    player_bets = {}
    for b in bets:
        if b["user_id"] not in player_bets:
            player_bets[b["user_id"]] = b
        else:
            player_bets[b["user_id"]] = {**player_bets[b["user_id"]],
                "amount": player_bets[b["user_id"]]["amount"] + b["amount"]}

    lucky100 = [uid for uid, lk in luck_map.items() if lk == 100]
    unlucky0 = {uid for uid, lk in luck_map.items() if lk == 0}
    eligible = [b for b in player_bets.values() if b["user_id"] not in unlucky0]
    if not eligible:
        eligible = list(player_bets.values())

    if lucky100:
        lucky_eligible = [b for b in eligible if b["user_id"] in set(lucky100)]
        pool = lucky_eligible if lucky_eligible else eligible
        amounts = [b["amount"] for b in pool]
        winner_row = _rng.choices(pool, weights=amounts, k=1)[0]
    else:
        weights = []
        for b in eligible:
            lk = luck_map[b["user_id"]]
            base = b["amount"] / total * 100
            if lk == -1: w = base * (0.3 + global_k * 0.7)
            else:
                ep = max(lk * global_k, 0.1)
                w = base * (ep / 50.0)
            weights.append(max(0.001, w))
        winner_row = _rng.choices(eligible, weights=weights, k=1)[0]

    wid = winner_row["user_id"]

    def _comm(p):
        if p<=500: return max(1,round(p*3/100))
        if p<=2000: return max(1,round(p*5/100))
        return max(1,round(p*8/100))

    commission = _comm(pot)
    payout = pot - commission
    if not await db.settle_lobby(lid, wid, payout, commission):      # выплата + закрытие — одной транзакцией
        return
    for _b in bets:                              # итог партии каждого участника — для карты активности в админке
        await db.log_game_result("gta_roulette", _b["user_id"], _b["amount"], payout if _b["user_id"] == wid else 0)
    await db.add_history(wid,"win",payout,f"PVP #{lid}: банк {pot}, комиссия {commission}")
    await db.update_spin_stats(wid, True, payout, 0)
    wu = await db.get_user(wid)
    wname = wu.get("first_name","?") if wu else "?"
    fire_log(log_game(wid, wname, "PVP", winner_row["amount"], "Выигрыш", payout, wu.get("balance",0) if wu else 0))

    for b in bets:
        if b["user_id"] != wid:
            await db.update_spin_stats(b["user_id"], False, 0, b["amount"])
            await db.add_history(b["user_id"], "lose", b["amount"],
                f"PVP #{lid}: выиграл {wname or wid}")


    # win notification disabled


# ════════════════════════════════════════
#  MINES GAME API
# ════════════════════════════════════════

async def api_mines_start(req: web.Request):
    try:
        data = await req.json()
        uid     = int(data.get("user_id", 0))
        bet     = int(data.get("bet", 0))
        bombs   = int(data.get("bombs", 3))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0: return web.json_response({"error": "invalid uid"}, status=400)
    if bombs < 1 or bombs > 24: return web.json_response({"error": "bombs must be 1–24"}, status=400)
    if bet < 10: return web.json_response({"error": "minimum bet is 10"}, status=400)

    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)
    if u["balance"] < bet: return web.json_response({"error": "Недостаточно монет"}, status=400)

    new_bal = await db.try_debit(uid, bet)
    if new_bal is None: return web.json_response({"error": "Недостаточно монет"}, status=400)

    # Незавершённая прошлая игра считается проигранной (только после успешного списания новой ставки)
    if uid in active_mines:
        await db.add_history(uid, "lose", active_mines[uid]["bet"],
            f"Мины: незавершённая игра (брошена)")
        await db.log_game_result("mines", uid, active_mines[uid]["bet"], 0)

    # Generate bomb positions
    positions = list(range(25))
    _rng.shuffle(positions)
    bomb_set = set(positions[:bombs])
    game_id = str(int(time.time() * 1000))

    active_mines[uid] = {
        "game_id":   game_id,
        "bet":       bet,
        "bombs":     bombs,
        "bomb_set":  bomb_set,
        "revealed":  [],
        "created_at": time.time(),
        "roll":       await luck_roll(uid, "mines"),
    }
    active_mines[uid]["force_step"] = 1 if await db.get_luck(uid) == 0 else _rng.randint(1, 3)

    _max_mult = await db.get_mines_max_mult()
    next_mult = mines_mult(1, bombs, _max_mult)
    return web.json_response({
        "ok": True,
        "game_id": game_id,
        "new_balance": new_bal,
        "bombs": bombs,
        "max_mult": _max_mult,
        "next_mult": next_mult,
        "current_win": 0,
    })

async def api_mines_reveal(req: web.Request):
    try:
        data    = await req.json()
        uid     = int(data.get("user_id", 0))
        cell    = int(data.get("cell", -1))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0 or cell < 0 or cell > 24:
        return web.json_response({"error": "invalid uid or cell"}, status=400)

    game = active_mines.get(uid)
    if not game: return web.json_response({"error": "no active game"}, status=400)

    if cell in game["revealed"] or cell in game["bomb_set"] and False:
        pass  # allow re-check below
    if cell in game["revealed"]:
        return web.json_response({"error": "already revealed"}, status=400)

    is_bomb = cell in game["bomb_set"]
    roll    = game.get("roll")
    step    = len(game["revealed"]) + 1
    if roll == "win" and is_bomb:
        # раунд выигрышный: бомба переезжает на случайную закрытую безопасную клетку
        safe_cells = [i for i in range(25)
                      if i not in game["bomb_set"] and i not in game["revealed"] and i != cell]
        if safe_cells:
            game["bomb_set"].discard(cell); game["bomb_set"].add(_rng.choice(safe_cells)); is_bomb = False
    elif roll == "lose" and not is_bomb and step >= game.get("force_step", 1):
        # раунд проигрышный: бомба «находит» игрока на заранее выбранном шаге
        if game["bomb_set"]:
            game["bomb_set"].discard(_rng.choice(list(game["bomb_set"]))); game["bomb_set"].add(cell); is_bomb = True

    if is_bomb:
        # Lose — reveal all bombs
        del active_mines[uid]
        await db.update_spin_stats(uid, False, 0, game["bet"])
        await db.log_game_result("mines", uid, game["bet"], 0)
        await db.add_history(uid, "lose", game["bet"],
            f"Мины: взрыв ({game['bombs']} бомб)")
        asyncio.create_task(_passive_ref_income(uid, game["bet"]))
        asyncio.create_task(db.add_xp(uid, max(1, game["bet"] // 100)))
        u2 = await db.get_user(uid)
        name = u2.get("first_name","?") if u2 else "?"
        fire_log(log_game(uid, name, "Мины",
            game["bet"], "Проигрыш", 0, u2.get("balance",0) if u2 else 0))
        return web.json_response({
            "is_bomb": True,
            "cell": cell,
            "bomb_positions": list(game["bomb_set"]),
            "revealed": game["revealed"],
            "lost": game["bet"],
        })
    else:
        game["revealed"].append(cell)
        safe_count  = len(game["revealed"])
        _mines_max  = await db.get_mines_max_mult()
        # Geometric formula — same as client. No extra min() needed:
        # mines_mult already caps at max_mult when safe_count == safe_total
        current_mult = mines_mult(safe_count, game["bombs"], _mines_max)
        current_win  = round(game["bet"] * current_mult)
        safe_left    = 25 - game["bombs"] - safe_count
        next_mult    = mines_mult(safe_count + 1, game["bombs"], _mines_max) if safe_left > 0 else None
        # Auto cashout if all safe cells revealed
        if safe_left == 0:
            new_bal = await db.add_to_balance(uid, current_win)
            await db.log_game_result("mines", uid, game["bet"], current_win)
            await db.add_history(uid, "win", current_win,
                f"Мины: все алмазы! x{current_mult} ({game['bombs']} бомб)")
            await db.update_spin_stats(uid, True, current_win, 0)
            del active_mines[uid]
            u2 = await db.get_user(uid)
            name = u2.get("first_name","?") if u2 else "?"
            fire_log(log_game(uid, name, "Мины", game["bet"], "Выигрыш",
                current_win, new_bal))
            return web.json_response({
                "is_bomb": False, "cell": cell,
                "revealed": game["revealed"],
                "current_mult": current_mult, "current_win": current_win,
                "next_mult": None, "auto_cashout": True, "new_balance": new_bal,
            })
        return web.json_response({
            "is_bomb": False, "cell": cell,
            "revealed": game["revealed"],
            "current_mult": current_mult, "current_win": current_win,
            "next_mult": next_mult, "auto_cashout": False,
        })

async def api_mines_cashout(req: web.Request):
    try:
        data = await req.json()
        uid  = int(data.get("user_id", 0))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0: return web.json_response({"error": "invalid uid"}, status=400)

    game = active_mines.get(uid)
    if not game: return web.json_response({"error": "no active game"}, status=400)
    if not game["revealed"]:
        # Nothing revealed → can only quit, refund bet
        new_bal = await db.add_to_balance(uid, game["bet"])
        del active_mines[uid]
        return web.json_response({"ok": True, "won": game["bet"], "new_balance": new_bal,
            "refunded": True, "mult": 1.0})

    safe_count   = len(game["revealed"])
    _mines_max   = await db.get_mines_max_mult()
    mult         = mines_mult(safe_count, game["bombs"], _mines_max)
    won          = round(game["bet"] * mult)
    profit       = won - game["bet"]
    new_bal      = await db.add_to_balance(uid, won)
    await db.log_game_result("mines", uid, game["bet"], won)
    await db.add_history(uid, "win", won,
        f"Мины: кешаут x{mult} ({safe_count} алмазов, {game['bombs']} бомб)")
    await db.update_spin_stats(uid, True, won, 0)
    del active_mines[uid]
    u2   = await db.get_user(uid)
    name = u2.get("first_name","?") if u2 else "?"
    fire_log(log_game(uid, name, "Мины", game["bet"], "Выигрыш", won, new_bal))
    # win notification disabled
    return web.json_response({"ok": True, "won": won, "mult": mult, "new_balance": new_bal})

async def api_mines_status(req: web.Request):
    """Return current game state without revealing bomb positions."""
    try:
        uid = int(req.rel_url.query.get("uid", 0))
    except Exception:
        return web.json_response({"error": "invalid uid"}, status=400)
    game = active_mines.get(uid)
    if not game:
        return web.json_response({"active": False})
    safe_count   = len(game["revealed"])
    _mines_max   = await db.get_mines_max_mult()
    current_mult = min(mines_mult(safe_count, game["bombs"]), _mines_max)
    return web.json_response({
        "active": True,
        "game_id": game["game_id"],
        "bet": game["bet"],
        "bombs": game["bombs"],
        "revealed": game["revealed"],
        "current_mult": current_mult,
        "current_win": round(game["bet"] * current_mult) if safe_count > 0 else 0,
        "next_mult": min(mines_mult(safe_count + 1, game["bombs"]), _mines_max),
    })

# ════════════════════════════════════════
#  AUTH: проверка подписи Telegram initData (HMAC) + админ-права
# ════════════════════════════════════════
import hmac, hashlib
from urllib.parse import parse_qsl

INIT_DATA_MAX_AGE = 24 * 3600   # initData старше суток не принимаем

def validate_init_data_user(init_data: str, token: str, max_age: int = INIT_DATA_MAX_AGE):
    """Возвращает dict пользователя из подписанного Telegram initData (id, first_name, photo_url…) или None."""
    if not init_data or not token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = pairs.pop("hash", "")
        if not recv_hash:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        u = json.loads(pairs.get("user", "{}"))
        return u if int(u.get("id", 0)) else None
    except Exception:
        return None

def validate_init_data(init_data: str, token: str, max_age: int = INIT_DATA_MAX_AGE):
    """Возвращает user_id из подписанного Telegram initData или None."""
    u = validate_init_data_user(init_data, token, max_age)
    return int(u["id"]) if u else None

_photo_seen: dict[int, str] = {}

def _is_admin(req):
    """Админ = подтверждённый подписью Telegram user_id из ADMIN_IDS/DEV_IDS.
    Заголовки X-Admin-Uid / X-Admin-Key БОЛЬШЕ не доверяются."""
    uid = req.get("tg_uid")
    return bool(uid) and (uid in ADMIN_IDS or uid in DEV_IDS)

def _is_dev(req):
    uid = req.get("tg_uid")
    return bool(uid) and uid in DEV_IDS

def _actor_uid(req) -> int:
    return int(req.get("tg_uid") or 0)

# Публичные API без авторизации
_PUBLIC_API = {"/api/bot_info", "/api/status", "/api/plinko_mults", "/api/gifts",
               "/api/mines/settings", "/api/notify_not_telegram"}

# Страницы/файлы, которые доступны всегда (даже в техработах)
_ALWAYS_OPEN_PAGES = {"admin_panel.html", "maintenance.html", "banned.html",
                      "not_telegram.html", "index.html"}
# Файлы, которые вообще не должны раздаваться
_BLOCKED_STATIC = {"dev_snippet.html", "telegram_mini_app.html"}

_PAGE_TO_GAME = {
    "european_roulette.html": "european_roulette", "gta_roulette.html": "gta_roulette",
    "mines.html": "mines", "tower.html": "tower", "blackjack.html": "blackjack",
    "plinko.html": "plinko", "rocket.html": "rocket", "cases.html": "cases",
}
_GAMENAME_TO_GAME = {"Блэкджек": "blackjack", "Plinko": "plinko",
                     "Ракета": "rocket"}

def _api_game_key(path: str, body: dict):
    if path == "/api/spin": return "european_roulette"
    if path.startswith("/api/gta/"): return "gta_roulette"
    if path.startswith("/api/mines/") and path != "/api/mines/settings": return "mines"
    if path.startswith("/api/tower/"): return "tower"
    if path.startswith("/api/plinko/"): return "plinko"
    if path.startswith("/api/blackjack/"): return "blackjack"
    if path.startswith("/api/rocket/"): return "rocket"
    if path.startswith("/api/cases/"): return "cases"
    return None

# API, доступные во время техработ (всё остальное блокируется для обычных игроков)
_MAINT_API_OK = ("/api/admin/", "/api/dev/", "/api/user/", "/api/ensure_user")

# ── Лимиты запросов и per-user лок на денежных эндпоинтах ──
from collections import deque as _deque
_rl_hits: dict = {}
def _rate_ok(key, limit: int, window: float) -> bool:
    now = time.monotonic()
    q = _rl_hits.get(key)
    if q is None:
        if len(_rl_hits) > 20000:                                   # чистим старые ключи
            for k in [k for k, v in _rl_hits.items() if not v or now - v[-1] > 600]:
                _rl_hits.pop(k, None)
        q = _rl_hits[key] = _deque()
    while q and now - q[0] > window: q.popleft()
    if len(q) >= limit: return False
    q.append(now); return True

_uid_locks: dict[int, asyncio.Lock] = {}
def _uid_lock(uid: int) -> asyncio.Lock:
    if len(_uid_locks) > 5000:
        for k in [k for k, l in _uid_locks.items() if not l.locked()]: _uid_locks.pop(k, None)
    return _uid_locks.setdefault(int(uid), asyncio.Lock())

# Эндпоинты, меняющие баланс/состояние игры: выполняем строго по одному на игрока (нет гонок
# «двойной кешаут», «два старта подряд», «ставка в закрывающееся лобби»).
_LOCKED_PREFIXES = ("/api/spin", "/api/mines/start", "/api/mines/reveal", "/api/mines/cashout",
                    "/api/tower/", "/api/blackjack/", "/api/rocket/", "/api/plinko/", "/api/cases/open",
                    "/api/gta/bet", "/api/gift/buy", "/api/promo/", "/api/tasks/complete", "/api/daily/claim")

def _clean_name(v, n: int = 64) -> str:
    v = "".join(ch for ch in str(v or "") if ch.isprintable())
    return v.strip()[:n]

@web.middleware
async def guard_middleware(req: web.Request, handler):
    path = req.path
    # ── статика / страницы ──
    if not path.startswith("/api/"):
        name = path.rsplit("/", 1)[-1].lower()
        if name in _BLOCKED_STATIC:
            return web.Response(text="Not found", status=404)
        if name.endswith(".html") or path in ("/", "/tower"):
            if name not in _ALWAYS_OPEN_PAGES and path != "/admin":
                st = await db.get_site_status()
                game = _PAGE_TO_GAME.get(name) or ("tower" if path == "/tower" else None)
                if st["maintenance"] or (game and game in st["disabled_games"]):
                    html_ = (BASE / "maintenance.html").read_text("utf-8")
                    return web.Response(text=html_, content_type="text/html",
                                        charset="utf-8", status=503,
                                        headers={"Cache-Control": "no-store"})
        return await handler(req)

    # ── API ──
    _tg_user = validate_init_data_user(req.headers.get("X-Tg-Init-Data", ""), BOT_TOKEN)
    tg_uid = int(_tg_user["id"]) if _tg_user else None
    req["tg_uid"] = tg_uid
    req["tg_user"] = _tg_user or {}
    _ip = (req.headers.get("X-Forwarded-For") or req.remote or "?").split(",")[0].strip()[:45]
    if _tg_user and _tg_user.get("photo_url") and _photo_seen.get(tg_uid) != _tg_user["photo_url"]:
        _photo_seen[tg_uid] = _tg_user["photo_url"]           # аватарка из подписанных данных Telegram — для админки
        asyncio.create_task(db.set_photo_url(tg_uid, _tg_user["photo_url"]))
    is_staff = bool(tg_uid) and (tg_uid in ADMIN_IDS or tg_uid in DEV_IDS)

    if path == "/api/notify_not_telegram":                       # публичный, шлёт сообщение владельцу — режем спам
        if not _rate_ok(("nt", _ip), 3, 600) or not _rate_ok(("nt", "*"), 30, 600):
            return web.json_response({"ok": False}, status=429)
    if path in _PUBLIC_API or path.startswith("/api/sticker/") or path.startswith("/api/gift_media/"):
        if not _rate_ok(("pub", _ip), 900, 60):
            return web.json_response({"error": "Слишком много запросов"}, status=429)
        return await handler(req)
    if not tg_uid:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not is_staff:
        if not _rate_ok(("u", tg_uid), 900, 60) or (req.method == "POST" and path.startswith(_LOCKED_PREFIXES) and not _rate_ok(("m", tg_uid), 300, 60)):
            return web.json_response({"error": "Слишком много запросов, подожди секунду"}, status=429)

    if path.startswith("/api/admin/") or path.startswith("/api/dev/"):
        if not is_staff:
            return web.json_response({"error": "forbidden"}, status=403)
        return await handler(req)

    # JSON-тело читаем один раз (aiohttp кеширует его для хендлера)
    body = {}
    if req.method in ("POST", "PUT", "PATCH", "DELETE") and req.can_read_body:
        try:
            body = await req.json()
            if not isinstance(body, dict): body = {}
        except Exception:
            body = {}

    # Игрок может действовать только от своего имени
    claimed = []
    for v in (req.match_info.get("uid"), req.rel_url.query.get("uid"), body.get("user_id")):
        if v not in (None, "", 0, "0"):
            try: claimed.append(int(v))
            except Exception: return web.json_response({"error": "bad uid"}, status=400)
    if any(c != tg_uid for c in claimed) and tg_uid not in DEV_IDS:
        return web.json_response({"error": "forbidden"}, status=403)

    # Техработы / закрытые игры (админам можно)
    if not is_staff:
        st = await db.get_site_status()
        if st["maintenance"] and not path.startswith(_MAINT_API_OK):
            return web.json_response({"error": st["message"] or "Технические работы",
                                      "maintenance": True}, status=503)
        game = _api_game_key(path, body)
        if game and game in st["disabled_games"]:
            return web.json_response({"error": "Игра временно закрыта",
                                      "maintenance": True, "game": game}, status=503)
    if req.method == "POST" and path.startswith(_LOCKED_PREFIXES):      # GET-опросы (rocket/state, mines/status) не блокируем
        async with _uid_lock(tg_uid):
            return await handler(req)
    return await handler(req)

async def api_admin_get_global_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"coeff": await db.get_global_luck_coeff()})

async def api_admin_set_global_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); coeff = float(data.get("coeff",1.0))
    incognito = bool(data.get("incognito", False))
    await db.set_global_luck_coeff(coeff)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid)
            aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_GLOBAL_LUCK", 0, "Все игроки",
            f"Глобальный коэффициент удачи → {coeff}", incognito=False))
    return web.json_response({"ok":True,"coeff":coeff})

async def api_admin_revenue(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    from_ts = float(req.rel_url.query.get("from",0)); to_ts = float(req.rel_url.query.get("to",9999999999))
    data = await db.get_revenue(from_ts, to_ts)
    data["games"] = await db.get_game_stats(from_ts, to_ts)
    return web.json_response(data)

async def api_admin_users(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response(await db.get_all_users_by_join())

async def api_admin_set_balance(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json(); uid = int(data["user_id"]); new_bal = int(data["balance"]); old = int(data.get("old_balance",0))
    except Exception as e:
        return web.json_response({"error":f"invalid params:{e}"}, status=400)
    if uid <= 0 or new_bal < 0: return web.json_response({"error":"invalid uid or balance"}, status=400)
    incognito = bool(data.get("incognito", False))
    old = await db.set_balance(uid, new_bal)          # реальный баланс на момент записи (а не устаревшее значение из админки)
    logger.info(f"[admin] set_balance by={_actor_uid(req)} uid={uid} {old}->{new_bal}")
    delta = new_bal - old
    if delta > 0:
        await db.add_history(uid, "deposit", delta, "Пополнение администратором")
        if not incognito:
            tu2 = await db.get_user(uid); tname2 = tu2.get("first_name","?") if tu2 else "?"
            fire_log(log_deposit(uid, tname2, delta, new_bal, "Пополнение администратором"))
    elif delta < 0:
        await db.add_history(uid, "admin_deduct", abs(delta), f"Списание администратором: {old}→{new_bal}")
    if not incognito:
        try:
            admin_uid = _actor_uid(req)
            au = await db.get_user(admin_uid)
            aname = au.get("first_name","Admin") if au else "Admin"
        except: aname = "Admin"; admin_uid = 0
        tu = await db.get_user(uid)
        tname = tu.get("first_name","?") if tu else "?"
        action = f"SET_BALANCE {old}→{new_bal} (delta: {delta:+d})"
        fire_log(log_admin_action(admin_uid, aname, action, uid, tname, f"Новый баланс: {new_bal} 🪙"))
    return web.json_response({"success":True,"balance":new_bal})

async def api_admin_set_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json(); uid = int(data["user_id"]); luck = int(data["luck"])
    except Exception as e:
        return web.json_response({"error":f"invalid params:{e}"}, status=400)
    if uid <= 0 or not (-1 <= luck <= 100): return web.json_response({"error":"invalid uid or luck"}, status=400)
    incognito = bool(data.get("incognito", False))
    await db.set_luck(uid, luck)
    # Only log to admin group, no user-visible history entry
    if not incognito:
        try:
            admin_uid = _actor_uid(req)
            au = await db.get_user(admin_uid)
            aname = au.get("first_name","Admin") if au else "Admin"
        except: aname = "Admin"; admin_uid = 0
        tu = await db.get_user(uid)
        tname = tu.get("first_name","?") if tu else "?"
        luck_str = "Авто" if luck < 0 else ("ВСЕГДА ВЫИГ." if luck==100 else f"{luck}%")
        fire_log(log_admin_action(admin_uid, aname, f"SET_LUCK → {luck_str}", uid, tname, f"Удача: {luck_str}"))

    return web.json_response({"success":True})

async def api_admin_ban(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json(); uid = int(data["user_id"])
    except Exception as e:
        return web.json_response({"error":f"invalid params:{e}"}, status=400)
    if uid <= 0: return web.json_response({"error":"invalid uid"}, status=400)
    banned = bool(data.get("banned", True)); incognito = bool(data.get("incognito", False))
    reason = str(data.get("reason","—"))
    await db.set_banned(uid, banned, reason)
    try:
        if banned:
            await bot.send_message(uid, f"⛔ <b>Вы заблокированы в TopLuck Casino.</b>\nПричина: {_html.escape(reason)}\nОбратитесь к администратору если считаете это ошибкой.", parse_mode="HTML")
        else:
            await bot.send_message(uid, "✅ <b>Вы разблокированы в TopLuck Casino.</b>\nДобро пожаловать обратно!", parse_mode="HTML")
    except Exception as e: logger.warning(f"[api_admin_ban] notify uid={uid}: {e}")
    if not incognito:
        try:
            admin_uid = _actor_uid(req)
            au = await db.get_user(admin_uid); aname = au.get("first_name","Admin") if au else "Admin"
        except: aname = "Admin"; admin_uid = 0
        tu = await db.get_user(uid); tname = tu.get("first_name","?") if tu else "?"
        fire_log(log_admin_action(admin_uid, aname, "BAN" if banned else "UNBAN", uid, tname, reason))
    return web.json_response({"success":True})

async def api_admin_send_message(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json(); uid = int(data.get("user_id",0)); text = str(data.get("text","")).strip()
    except Exception as e:
        return web.json_response({"error":f"invalid params:{e}"}, status=400)
    if not uid or not text: return web.json_response({"error":"no uid or text"}, status=400)
    try:
        await bot.send_message(uid, f"📩 <b>Сообщение от администрации TopLuck:</b>\n\n{_html.escape(text)}", parse_mode="HTML")
        try:
            admin_uid = _actor_uid(req)
            au = await db.get_user(admin_uid); aname = au.get("first_name","Admin") if au else "Admin"
        except: aname="Admin"; admin_uid=0
        u_t = await db.get_user(uid); tname = u_t.get("first_name","?") if u_t else "?"
        fire_log(log_admin_action(admin_uid, aname, "SEND_MESSAGE", uid, tname, f"Текст: {text[:100]}{'…' if len(text)>100 else ''}"))
        return web.json_response({"ok": True})
    except TelegramForbiddenError:
        return web.json_response({"error": f"❌ Пользователь {uid} заблокировал бота."}, status=400)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def api_admin_is_dev(req):
    try:
        uid = _actor_uid(req)
        return web.json_response({"is_dev": uid in DEV_IDS})
    except:
        return web.json_response({"is_dev": False})

async def api_status(req):
    """Публичный статус: техработы и закрытые игры."""
    return web.json_response(await db.get_site_status())

async def api_admin_get_maintenance(req):
    st = await db.get_site_status()
    st["games"] = db.GAME_KEYS
    return web.json_response(st)

async def api_admin_set_maintenance(req):
    data = await req.json()
    maint = data.get("maintenance")
    msg = data.get("message")
    games = data.get("disabled_games")
    if games is not None and not isinstance(games, list):
        return web.json_response({"error": "disabled_games must be a list"}, status=400)
    await db.set_site_status(
        maintenance=None if maint is None else bool(maint),
        message=msg, disabled_games=games)
    st = await db.get_site_status()
    if not bool(data.get("incognito", False)):
        uid = _actor_uid(req)
        u = await db.get_user(uid)
        aname = u.get("first_name", "Admin") if u else "Admin"
        fire_log(log_admin_action(uid, aname, "SET_MAINTENANCE", 0, "Все игроки",
            f"Техработы: {'ВКЛ' if st['maintenance'] else 'выкл'} · закрыто игр: {len(st['disabled_games'])} "
            f"({', '.join(st['disabled_games']) or '—'})", incognito=False))
    return web.json_response({"ok": True, **st})

async def api_admin_get_game_luck(req):
    game = req.rel_url.query.get("game", "")
    if game not in db.LUCK_KEYS: return web.json_response({"error": "unknown game"}, status=400)
    return web.json_response({"game": game, "coeff": await db.get_game_luck_coeff(game)})

async def api_admin_set_game_luck(req):
    data = await req.json()
    game = str(data.get("game", ""))
    if game not in db.LUCK_KEYS: return web.json_response({"error": "unknown game"}, status=400)
    try: coeff = float(data.get("coeff", 1.0))
    except Exception: return web.json_response({"error": "bad coeff"}, status=400)
    await db.set_game_luck_coeff(game, coeff)
    if not bool(data.get("incognito", False)):
        uid = _actor_uid(req); u = await db.get_user(uid)
        fire_log(log_admin_action(uid, u.get("first_name", "Admin") if u else "Admin", "SET_GAME_LUCK", 0,
                 "Все игроки", f"Удача {game} → {coeff}", incognito=False))
    return web.json_response({"ok": True, "game": game, "coeff": await db.get_game_luck_coeff(game)})

async def api_admin_user_activity(req):
    try:
        uid = int(req.rel_url.query.get("uid", 0)); days = max(7, min(400, int(req.rel_url.query.get("days", 147))))
        tz = int(req.rel_url.query.get("tz", 0))
    except Exception:
        return web.json_response({"error": "bad params"}, status=400)
    return web.json_response({"days": await db.get_user_activity(uid, time.time() - days * 86400 - 86400, tz)})

_AVATAR_DIR = Path(__file__).parent / "cache" / "avatars"
async def api_admin_avatar(req):
    try: uid = int(req.match_info["uid"])
    except Exception: return web.Response(status=400)
    f_ = _AVATAR_DIR / f"{uid}.jpg"; miss = _AVATAR_DIR / f"{uid}.none"
    hdr = {"Cache-Control": "private, max-age=86400"}
    if f_.exists() and time.time() - f_.stat().st_mtime < 86400:
        return web.Response(body=f_.read_bytes(), content_type="image/jpeg", headers=hdr)
    if miss.exists() and time.time() - miss.stat().st_mtime < 3600:
        return web.Response(status=404)
    data = None
    try:                                           # 1) фото из подписанных данных Telegram (user.photo_url)
        url = await db.get_photo_url(uid)
        if url:
            import aiohttp
            async with aiohttp.ClientSession() as sess:
                async with sess.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                    if r.status == 200: data = await r.read()
    except Exception as e:
        logger.info(f"avatar via photo_url failed for {uid}: {e}")
    if not data:                                   # 2) запасной путь — Bot API
        try:
            ph = await bot.get_user_profile_photos(uid, limit=1)
            if ph.total_count:
                sizes = ph.photos[0]; pick = sizes[min(1, len(sizes) - 1)]
                tf = await bot.get_file(pick.file_id); buf = await bot.download_file(tf.file_path)
                data = buf.read() if hasattr(buf, "read") else buf
        except Exception as e:
            logger.info(f"avatar via bot api failed for {uid}: {e}")
    try: _AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    except Exception: pass
    if data:
        try: f_.write_bytes(data)
        except Exception: pass
        return web.Response(body=data, content_type="image/jpeg", headers=hdr)
    try: miss.write_text("1")
    except Exception: pass
    return web.Response(status=404)

# ── СЕРИЯ ЗАХОДОВ ──
DAILY_REWARDS = [0, 0, 0, 0, 0, 0, 0]      # монет за серию нет: каждый день серии даёт только 1 ключ от кейса (длина списка = длина цикла, 7-й день — «веха»)
DAILY_TZ_MIN = 180                          # границы суток считаем по UTC+3 (меняется одной цифрой)

def _daily_dates():
    from datetime import datetime, timedelta
    now = datetime.utcnow() + timedelta(minutes=DAILY_TZ_MIN)
    return now.strftime("%Y-%m-%d"), (now - timedelta(days=1)).strftime("%Y-%m-%d")

def _daily_secs_left() -> int:
    """Сколько секунд осталось до конца текущих суток (когда серия «сгорает» / появляется новая награда)."""
    from datetime import datetime, timedelta
    now = datetime.utcnow() + timedelta(minutes=DAILY_TZ_MIN)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((nxt - now).total_seconds()))

async def api_daily_get(req):
    """Состояние серии БЕЗ получения награды — награду игрок забирает кнопкой."""
    uid = int(req.get("tg_uid") or 0)
    today, yest = _daily_dates()
    res = await db.get_daily(uid, today, yest, DAILY_REWARDS)
    if res is None: return web.json_response({"error": "no user"}, status=404)
    return web.json_response({"ok": True, "seconds_left": _daily_secs_left(), **res})

async def api_daily_claim(req):
    uid = int(req.get("tg_uid") or 0)
    if await db.is_banned(uid): return web.json_response({"error": "banned"}, status=403)
    today, yest = _daily_dates()
    res = await db.claim_daily(uid, today, yest, DAILY_REWARDS)
    if res is None: return web.json_response({"error": "no user"}, status=404)
    return web.json_response({"ok": True, "seconds_left": _daily_secs_left(), **res})


# ════════════════════════════════════════
#  КЕЙСЫ
#  Все решения (приз, удача) — только на сервере, клиент лишь рисует результат.
#  prizes: (приз в монетах, вес). ref — «стоимость» кейса для понятия выигрыш/проигрыш:
#      приз < ref  → проигрыш · приз == ref → возврат · приз > ref → выигрыш
# ════════════════════════════════════════
CASES = {
    "streak": {
        "name": "Кейс серии", "icon": "🔑", "currency": "keys", "price": 1, "ref": 1, "max_qty": 5,
        "desc": "Каждый день серии — по ключу. Копи ключи и открывай до 5 кейсов за раз.",
        "prizes": [(0, 445), (1, 300), (2, 140), (3, 60), (5, 30), (10, 17), (25, 6), (100, 2)],
    },
    "coins": {
        "name": "Кейс удачи", "icon": "🧰", "currency": "coins", "price": 50, "ref": 50, "max_qty": 5,
        "desc": "Открывается за 50 монет. Можно остаться ни с чем — можно сорвать куш.",
        "prizes": [(0, 215), (10, 150), (25, 130), (40, 110), (50, 100), (60, 110), (75, 70),
                   (100, 60), (150, 35), (250, 15), (1000, 4), (2500, 1)],
    },
}

def _case_public(cid: str) -> dict:
    c = CASES[cid]
    tw = sum(w for _, w in c["prizes"])
    return {"id": cid, "name": c["name"], "icon": c["icon"], "currency": c["currency"], "price": c["price"],
            "ref": c["ref"], "max_qty": c["max_qty"], "desc": c["desc"],
            "prizes": [{"v": v, "chance": round(w * 100 / tw, 2)} for v, w in c["prizes"]]}

def _case_pick(c: dict, mode):
    """mode: "win" | "lose" | None (честный взвешенный выбор)."""
    ref = c["ref"]
    pool = c["prizes"]
    if mode == "win":
        sub = [(v, w) for v, w in pool if v > ref]
        pool = sub or pool
    elif mode == "lose":
        sub = [(v, w) for v, w in pool if v < ref]
        pool = sub or pool
    tw = sum(w for _, w in pool)
    r = _rng.random() * tw
    acc = 0.0
    for v, w in pool:
        acc += w
        if r < acc: return v
    return pool[-1][0]

async def luck_rolls(uid: int, game: str, n: int) -> list:
    """То же, что luck_roll, но сразу на n открытий (удача читается из БД один раз)."""
    luck = await db.get_luck(uid)
    if luck == 100: return ["win"] * n
    if luck == 0:   return ["lose"] * n
    k = await db.get_global_luck_coeff()
    if game in db.LUCK_KEYS:
        k *= await db.get_game_luck_coeff(game)
    dev = (k - 1.0) if luck < 0 else ((luck - 50) / 50.0) * k
    p = min(1.0, abs(dev))
    mode = "win" if dev > 0 else "lose"
    return [mode if (p > 0 and _rng.random() < p) else None for _ in range(n)]

async def api_cases_info(req):
    uid = int(req.get("tg_uid") or 0)
    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "no user"}, status=404)
    return web.json_response({"ok": True, "balance": u["balance"], "keys": await db.get_case_keys(uid),
                              "keys_cap": db.CASE_KEYS_CAP,
                              "cases": [_case_public(cid) for cid in CASES]})

async def api_cases_open(req):
    uid = int(req.get("tg_uid") or 0)
    try:
        data = await req.json()
        cid = str(data.get("case", ""))
        qty = int(data.get("qty", 1))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    c = CASES.get(cid)
    if not c: return web.json_response({"error": "unknown case"}, status=400)
    if qty < 1 or qty > c["max_qty"]: return web.json_response({"error": "bad qty"}, status=400)
    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)

    # 1) атомарно списываем ключи / монеты
    cost = 0
    if c["currency"] == "keys":
        keys_left = await db.try_spend_keys(uid, qty)
        if keys_left is None: return web.json_response({"error": "Не хватает ключей"}, status=400)
    else:
        cost = c["price"] * qty
        if await db.try_debit(uid, cost) is None:
            return web.json_response({"error": "Недостаточно монет"}, status=400)
        keys_left = await db.get_case_keys(uid)

    # 2) сервер решает, что выпало (с учётом удачи)
    modes = await luck_rolls(uid, "cases", qty)
    prizes = [_case_pick(c, m) for m in modes]
    total = sum(prizes)

    # 3) начисляем выигрыш и пишем статистику
    new_bal = await db.add_to_balance(uid, total) if total > 0 else (await db.get_user(uid))["balance"]
    await db.log_game_result("cases", uid, cost, total)
    ref_total = c["ref"] * qty
    if total > ref_total:
        await db.add_history(uid, "win", total, f"{c['name']} ×{qty}: выпало {total} 🪙")
    elif total < ref_total and cost > 0:
        await db.add_history(uid, "lose", cost - total, f"{c['name']} ×{qty}: выпало {total} 🪙")
    elif total > 0:
        await db.add_history(uid, "win", total, f"{c['name']} ×{qty}: выпало {total} 🪙")
    await db.update_spin_stats(uid, total > cost, total, max(0, cost - total))
    name = u.get("first_name", "?")
    fire_log(log_game(uid, name, "Кейсы", cost, "Выигрыш" if total > cost else "Проигрыш", total, new_bal))
    return web.json_response({"ok": True, "prizes": prizes, "total": total, "cost": cost, "ref_total": ref_total,
                              "balance": new_bal, "keys": keys_left})

# Static
BASE = Path(__file__).parent
async def serve_html(f):
    p = BASE / f
    if p.exists(): return web.Response(text=p.read_text("utf-8"), content_type="text/html", charset="utf-8")
    return web.Response(text="Not found", status=404)
async def serve_app(req):   return await serve_html("index.html")
async def api_admin_activity(req):
    """Recent game activity across all users — replaces Telegram group log spam."""
    if not _is_admin(req):
        return web.json_response({'error': 'forbidden'}, status=403)
    try:
        limit = max(10, min(500, int(req.rel_url.query.get('limit', 100))))
        return web.json_response({'activity': await db.get_recent_activity(limit)})
    except Exception as e:
        logger.exception("admin_activity failed")
        return web.json_response({'error': 'internal error'}, status=500)


async def api_bot_info(req):
    """Public endpoint: returns bot username for referral links etc."""
    return web.json_response({"username": BOT_USERNAME})


async def serve_admin(req): return await serve_html("admin_panel.html")
async def health(req):      return web.Response(text="OK")
_STATIC_EXTS = {".css",".png",".jpg",".jpeg",".js",".svg",".html",".ico",".webp"}
_CT = {".css":"text/css",".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",
       ".js":"application/javascript",".svg":"image/svg+xml",".html":"text/html",
       ".ico":"image/x-icon",".webp":"image/webp"}
_TEXTUAL = {".css", ".js", ".svg", ".html"}
_static_cache: dict[str, tuple[float, int, bytes, str]] = {}    # path -> (mtime, size, body, etag)

async def serve_static(req):
    filename = req.match_info.get("filename", "")
    try:
        target = (BASE / filename).resolve()
        target.relative_to(BASE.resolve())
    except Exception:
        return web.Response(text="Forbidden", status=403)
    if not target.exists() or not target.is_file():
        return web.Response(text="Not found", status=404)
    ext = target.suffix.lower()
    if ext not in _STATIC_EXTS or target.name.lower() in _BLOCKED_STATIC:
        return web.Response(text="Forbidden", status=403)
    st = target.stat()
    key = str(target)
    c = _static_cache.get(key)
    if not c or c[0] != st.st_mtime or c[1] != st.st_size:
        body = target.read_bytes()
        c = (st.st_mtime, st.st_size, body, '"%x-%x"' % (int(st.st_mtime), st.st_size))
        _static_cache[key] = c
    etag = c[3]
    # картинки/шрифты/svg: кешируем надолго (раньше без заголовков — перекачивались при каждом переходе)
    # html/css/js: всегда сверяем ETag (304 — мгновенно), чтобы обновления доезжали сразу
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico"):
        cache = "public, max-age=2592000, stale-while-revalidate=86400"
    else:
        cache = "no-cache"
    headers = {"ETag": etag, "Cache-Control": cache}
    if req.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers=headers)
    resp = web.Response(body=c[2], content_type=_CT.get(ext, "application/octet-stream"), headers=headers)
    if ext in _TEXTUAL:
        resp.enable_compression()
    return resp

# ════════════════════════════════════════
#  TOWER GAME API
# ════════════════════════════════════════

async def api_tower_start(req: web.Request):
    try:
        data = await req.json()
        uid  = int(data.get("user_id", 0))
        bet  = int(data.get("bet", 0))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0: return web.json_response({"error": "invalid uid"}, status=400)
    if bet < 10: return web.json_response({"error": "minimum bet is 10"}, status=400)

    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)
    if u["balance"] < bet: return web.json_response({"error": "Недостаточно монет"}, status=400)

    new_bal = await db.try_debit(uid, bet)
    if new_bal is None: return web.json_response({"error": "Недостаточно монет"}, status=400)

    # Незавершённая прошлая игра считается проигранной — только после успешного списания новой ставки
    if uid in active_towers:
        old = active_towers[uid]
        await db.log_game_result("tower", uid, old["bet"], 0)
        await db.add_history(uid, "lose", old["bet"],
            f"Башня: незавершённая игра (брошена, этаж {old.get('floor', 1)})")

    active_towers[uid] = {
        "bet":        bet,
        "floor":      1,
        "created_at": time.time(),
        "roll":       await luck_roll(uid, "tower"),
    }
    active_towers[uid]["force_step"] = 1 if await db.get_luck(uid) == 0 else _rng.randint(1, 3)

    tower_max_start = await db.get_tower_max_floors()
    return web.json_response({
        "ok":          True,
        "new_balance": new_bal,
        "next_mult":   tower_mult(1),
        "tower_max":   tower_max_start,
    })


async def api_tower_step(req: web.Request):
    """Player picks a cell on the current floor."""
    try:
        data    = await req.json()
        uid     = int(data.get("user_id", 0))
        floor   = int(data.get("floor", 0))
        cell    = int(data.get("cell", -1))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0 or cell < 0 or cell >= TOWER_CELLS:
        return web.json_response({"error": "invalid uid or cell"}, status=400)

    game = active_towers.get(uid)
    if not game: return web.json_response({"error": "no active game"}, status=400)
    if floor != game["floor"]:
        return web.json_response({"error": "wrong floor"}, status=400)
    tower_max = await db.get_tower_max_floors()
    if floor > tower_max:
        return web.json_response({"error": "tower completed"}, status=400)

    bomb_idx = _rng.randint(0, TOWER_CELLS - 1)  # fresh random each floor (SystemRandom)

    # Apply luck
    roll       = game.get("roll")
    is_bomb    = (cell == bomb_idx)
    luck_saved = False
    if roll == "win" and is_bomb:
        is_bomb    = False
        luck_saved = True   # бомба была под нажатой клеткой — скрываем её у клиента
    elif roll == "lose" and not is_bomb and floor >= game.get("force_step", 1):
        is_bomb = True

    # bomb_cell to send to client (-1 = hidden because luck saved the player)
    display_bomb_cell = -1 if luck_saved else bomb_idx

    if is_bomb:
        del active_towers[uid]
        await db.update_spin_stats(uid, False, 0, game["bet"])
        await db.log_game_result("tower", uid, game["bet"], 0)
        await db.add_history(uid, "lose", game["bet"],
            f"Башня: взрыв на этаже {floor}")
        asyncio.create_task(_passive_ref_income(uid, game["bet"]))
        asyncio.create_task(db.add_xp(uid, max(1, game["bet"] // 100)))
        u2 = await db.get_user(uid)
        name = u2.get("first_name", "?") if u2 else "?"
        fire_log(log_game(uid, name, "Башня", game["bet"], "Проигрыш", 0,
                          u2.get("balance", 0) if u2 else 0))
        return web.json_response({
            "is_bomb":   True,
            "bomb_cell": display_bomb_cell,
            "floor":     floor,
            "lost":      game["bet"],
        })
    else:
        game["floor"] = floor + 1
        mult        = tower_mult(floor)
        current_win = round(game["bet"] * mult)
        reached_top = floor >= tower_max

        if reached_top:
            # Auto cashout at top floor
            new_bal = await db.add_to_balance(uid, current_win)
            profit = current_win - game["bet"]
            await db.log_game_result("tower", uid, game["bet"], current_win)
            await db.add_history(uid, "win", current_win,
                f"Башня: кешаут этаж {floor} ×{mult}")
            await db.update_spin_stats(uid, True, current_win, 0)
            del active_towers[uid]
            u2   = await db.get_user(uid)
            name = u2.get("first_name", "?") if u2 else "?"
            fire_log(log_game(uid, name, "Башня", game["bet"], "Выигрыш", current_win, new_bal))
            # win notification disabled
            return web.json_response({
                "is_bomb": False, "bomb_cell": display_bomb_cell, "floor": floor,
                "mult": mult, "current_win": current_win,
                "reached_top": True, "new_balance": new_bal,
            })

        return web.json_response({
            "is_bomb":     False,
            "bomb_cell":   display_bomb_cell,
            "floor":       floor,
            "mult":        mult,
            "current_win": current_win,
            "reached_top": False,
            "next_mult":   tower_mult(floor + 1),
            "tower_max":   tower_max,
        })


async def api_tower_cashout(req: web.Request):
    try:
        data = await req.json()
        uid  = int(data.get("user_id", 0))
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if uid <= 0: return web.json_response({"error": "invalid uid"}, status=400)

    game = active_towers.get(uid)
    if not game: return web.json_response({"error": "no active game"}, status=400)

    completed_floor = game["floor"] - 1  # floors passed
    if completed_floor <= 0:
        # Nothing cleared yet — refund
        new_bal = await db.add_to_balance(uid, game["bet"])
        del active_towers[uid]
        return web.json_response({"ok": True, "won": game["bet"],
                                   "new_balance": new_bal, "refunded": True, "mult": 1.0})

    mult        = tower_mult(completed_floor)
    won         = round(game["bet"] * mult)
    profit      = won - game["bet"]
    new_bal     = await db.add_to_balance(uid, won)
    await db.log_game_result("tower", uid, game["bet"], won)
    await db.add_history(uid, "win", won,
        f"Башня: кешаут этаж {completed_floor} ×{mult}")
    await db.update_spin_stats(uid, True, won, 0)
    del active_towers[uid]
    u2   = await db.get_user(uid)
    name = u2.get("first_name", "?") if u2 else "?"
    fire_log(log_game(uid, name, "Башня", game["bet"], "Выигрыш", won, new_bal))
    return web.json_response({"ok": True, "won": won, "mult": mult, "new_balance": new_bal})


async def serve_tower(req):  return await serve_html("tower.html")


async def api_admin_get_tower_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"coeff": await db.get_tower_luck_coeff()})

async def api_admin_set_tower_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); coeff = float(data.get("coeff",1.0))
    incognito = bool(data.get("incognito", False))
    await db.set_tower_luck_coeff(coeff)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid)
            aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_TOWER_LUCK", 0, "Все игроки",
            f"Коэффициент удачи башни → {coeff}", incognito=False))
    return web.json_response({"ok":True,"coeff":coeff})

async def api_admin_get_mines_max_mult(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"max_mult": await db.get_mines_max_mult()})

async def api_admin_set_mines_max_mult(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); val = float(data.get("max_mult", 25.0))
    incognito = bool(data.get("incognito", False))
    await db.set_mines_max_mult(val)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid)
            aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_MINES_MAX_MULT", 0, "Все игроки",
            f"Макс. коэф. мин → {val}x", incognito=False))
    return web.json_response({"ok":True,"max_mult":val})

async def api_admin_get_tower_max_floors(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"max_floors": await db.get_tower_max_floors()})

async def api_admin_set_tower_max_floors(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); val = int(data.get("max_floors", 10))
    incognito = bool(data.get("incognito", False))
    await db.set_tower_max_floors(val)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid)
            aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_TOWER_MAX_FLOORS", 0, "Все игроки",
            f"Макс. этажей башни → {val}", incognito=False))
    return web.json_response({"ok":True,"max_floors":val})

async def api_admin_get_tower_max_mult(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"max_mult": await db.get_tower_max_mult()})

async def api_admin_set_tower_max_mult(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); val = float(data.get("max_mult", 5.0))
    incognito = bool(data.get("incognito", False))
    await db.set_tower_max_mult(val)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid)
            aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_TOWER_MAX_MULT", 0, "Все игроки",
            f"Макс. коэф. башни → ×{val}", incognito=False))
    return web.json_response({"ok":True,"max_mult":val})

# ── EURO LUCK ──
async def api_admin_get_euro_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"coeff": await db.get_euro_luck_coeff()})

async def api_admin_set_euro_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); coeff = float(data.get("coeff", 1.0))
    incognito = bool(data.get("incognito", False))
    await db.set_euro_luck_coeff(coeff)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid); aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_EURO_LUCK", 0, "Все игроки",
            f"Коэффициент рулетки → {coeff}", incognito=False))
    return web.json_response({"ok": True, "coeff": coeff})

# ── MINES LUCK ──
async def api_admin_get_mines_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"coeff": await db.get_mines_luck_coeff()})

async def api_admin_set_mines_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); coeff = float(data.get("coeff", 1.0))
    incognito = bool(data.get("incognito", False))
    await db.set_mines_luck_coeff(coeff)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid); aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_MINES_LUCK", 0, "Все игроки",
            f"Коэффициент мин → {coeff}", incognito=False))
    return web.json_response({"ok": True, "coeff": coeff})

# ── BLACKJACK LUCK ──
async def api_admin_get_blackjack_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response({"coeff": await db.get_blackjack_luck_coeff()})

async def api_admin_set_blackjack_luck(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    data = await req.json(); coeff = float(data.get("coeff", 1.0))
    incognito = bool(data.get("incognito", False))
    await db.set_blackjack_luck_coeff(coeff)
    if not incognito:
        try:
            uid = _actor_uid(req)
            u = await db.get_user(uid); aname = u.get("first_name","Admin") if u else "Admin"
        except: aname = "Admin"; uid = 0
        fire_log(log_admin_action(uid, aname, "SET_BLACKJACK_LUCK", 0, "Все игроки",
            f"Коэффициент блэкджека → {coeff}", incognito=False))
    return web.json_response({"ok": True, "coeff": coeff})

# ── GROUP LOGS (in-panel copy of the Telegram log group) ──
async def api_admin_glogs(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    category = req.rel_url.query.get("category", "all")
    limit = max(1, min(2000, int(req.rel_url.query.get("limit", 300))))
    rows = await db.get_glogs(category, limit)
    counts = await db.get_glog_counts()
    return web.json_response({"items": rows, "counts": counts})

# ── PUBLIC: mines settings (для игровой страницы без авторизации) ──
async def api_mines_settings_public(req):
    return web.json_response({
        "max_mult": await db.get_mines_max_mult(),
        "mines_luck_coeff": await db.get_mines_luck_coeff(),
    })

# ── PROMO CODES ──
async def api_admin_promo_list(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    return web.json_response(await db.get_all_promos())

async def api_admin_promo_create(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data       = await req.json()
        code       = str(data.get("code","")).strip().upper()
        reward     = int(data.get("reward", 0))
        uses_left  = data.get("uses_left")          # None = unlimited
        expires_at = data.get("expires_at")          # None = eternal
        if uses_left  is not None: uses_left  = int(uses_left)
        if expires_at is not None: expires_at = float(expires_at)
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if not code or len(code) < 3:
        return web.json_response({"error": "code must be ≥ 3 chars"}, status=400)
    existing = await db.get_promo(code)
    if existing:
        return web.json_response({"error": "Промокод уже существует"}, status=409)
    await db.create_promo(code, reward, uses_left, expires_at)
    try:
        uid = _actor_uid(req)
        u = await db.get_user(uid); aname = u.get("first_name","Admin") if u else "Admin"
    except: aname = "Admin"; uid = 0
    fire_log(log_admin_action(uid, aname, "CREATE_PROMO", 0, "—",
        f"Промокод: {code}, награда: {reward}, лимит: {uses_left}"))
    return web.json_response({"ok": True, "code": code})

async def api_admin_promo_update(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json()
        code = str(data.get("code","")).strip().upper()
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if not code: return web.json_response({"error": "no code"}, status=400)
    existing = await db.get_promo(code)
    if not existing: return web.json_response({"error": "not found"}, status=404)
    fields = {}
    if "reward"     in data: fields["reward"]     = int(data["reward"])
    if "uses_left"  in data: fields["uses_left"]  = data["uses_left"]  # None ok
    if "expires_at" in data: fields["expires_at"] = data["expires_at"] # None ok
    await db.update_promo(code, **fields)
    return web.json_response({"ok": True})

async def api_admin_promo_delete(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    try:
        data = await req.json()
        code = str(data.get("code","")).strip().upper()
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if not code: return web.json_response({"error": "no code"}, status=400)
    await db.delete_promo(code)
    return web.json_response({"ok": True})

async def api_admin_promo_activations(req):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    code = req.match_info.get("code","").upper()
    if not code: return web.json_response({"error":"no code"}, status=400)
    acts = await db.get_promo_activations(code)
    # Enrich with user data
    result = []
    for a in acts:
        u = await db.get_user(a["user_id"])
        result.append({**a,
            "first_name": u.get("first_name","") if u else "",
            "username":   u.get("username","")   if u else "",
        })
    return web.json_response(result)

# Public promo activation endpoint (called from mini-app)
async def api_promo_activate(req):
    try:
        data = await req.json()
        uid  = int(data.get("user_id", 0))
        code = str(data.get("code","")).strip().upper()
    except Exception as e:
        return web.json_response({"error": f"invalid params: {e}"}, status=400)
    if not uid or not code:
        return web.json_response({"error": "missing uid or code"}, status=400)
    u = await db.get_user(uid)
    if not u: return web.json_response({"error": "user not found"}, status=404)
    if await db.is_banned(uid): return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)

    promo = await db.get_promo(code)
    if not promo:
        return web.json_response({"error": "❌ Промокод не найден"}, status=404)

    now = time.time()
    if promo["expires_at"] is not None and promo["expires_at"] < now:
        return web.json_response({"error": "❌ Промокод истёк"}, status=400)
    if promo["uses_left"] is not None and promo["uses_left"] <= 0:
        return web.json_response({"error": "❌ Промокод исчерпан"}, status=400)

    already = await db.has_activated_promo(uid, code)
    if already:
        return web.json_response({"error": "❌ Вы уже активировали этот промокод"}, status=400)

    reward = promo["reward"]
    _st = await db.activate_promo(uid, code, reward)             # финальная атомарная проверка (гонки)
    if _st != "ok":
        _msg = {"used": "❌ Вы уже активировали этот промокод", "exhausted": "❌ Промокод исчерпан",
                "expired": "❌ Промокод истёк", "missing": "❌ Промокод не найден"}.get(_st, "❌ Не удалось активировать")
        return web.json_response({"error": _msg}, status=400)
    new_bal = await db.add_to_balance(uid, reward)
    await db.add_history(uid, "promo", reward,
        f"Промокод: {code} ({'+' if reward>=0 else ''}{reward} 🪙)")
    return web.json_response({"ok": True, "reward": reward, "new_balance": new_bal})


async def _passive_ref_income(uid: int, loss_amount: int):
    """Give 10% of a user's loss to their referrer."""
    try:
        ref_id = await db.get_referrer(uid)
        if not ref_id or loss_amount < 10:
            return
        bonus = max(1, loss_amount // 10)
        new_bal = await db.add_to_balance(ref_id, bonus)
        await db.add_history(ref_id, "ref_passive", bonus,
            f"10% с проигрыша реферала (UID {uid})")
        await _safe_send(ref_id,
            f"💸 +{bonus} монет — 10% с проигрыша реферала!\n"
            f"Баланс: <b>{new_bal}</b>")
    except Exception as e:
        logger.debug(f"[passive_ref_income]: {e}")

# ── TASKS API ──
async def api_tasks(req: web.Request):
    uid = int(req.query.get("user_id", 0))
    tasks = await db.get_tasks(active_only=True)
    done  = set(await db.get_user_tasks(uid)) if uid else set()
    return web.json_response({
        "tasks": [{**t, "completed": t["id"] in done} for t in tasks]
    })

_TASK_CH_RE = re.compile(r"^(?:https?://)?(?:t\.me/|telegram\.me/)?@?([A-Za-z][A-Za-z0-9_]{4,31})/?(?:\?.*)?$")

async def _verify_task(uid: int, task: dict):
    """(ok, сообщение). Для заданий «вступить в канал» реально проверяем членство через Bot API.
    Если проверить нельзя (приватная ссылка, бот не админ канала) — не блокируем, но пишем предупреждение."""
    if str(task.get("type", "")) != "channel":
        return True, ""
    m = _TASK_CH_RE.match(str(task.get("target", "")).strip())
    if not m:
        return True, ""
    try:
        cm = await bot.get_chat_member("@" + m.group(1), uid)
    except Exception as e:
        logger.warning(f"[task verify] не удалось проверить @{m.group(1)}: {e}")
        return True, ""
    st = str(getattr(cm, "status", ""))
    st = st.split(".")[-1].lower()
    if st in ("creator", "administrator", "member") or (st == "restricted" and getattr(cm, "is_member", False)):
        return True, ""
    return False, "Сначала вступи в канал, потом нажми «Забрать»"

async def api_task_complete(req: web.Request):
    data    = await req.json()
    uid     = int(data.get("user_id", 0))
    task_id = int(data.get("task_id", 0))
    if not uid or not task_id:
        return web.json_response({"error": "bad params"}, status=400)
    task = await db.get_task(task_id)
    if not task or not task["active"]:
        return web.json_response({"error": "task not found"}, status=404)
    if await db.is_banned(uid):
        return web.json_response({"error": "⛔ Вы заблокированы."}, status=403)
    ok_, why = await _verify_task(uid, task)
    if not ok_:
        return web.json_response({"error": why}, status=400)
    newly_done = await db.complete_task(uid, task_id)
    if not newly_done:
        return web.json_response({"error": "already completed"}, status=409)
    reward = task["reward"]
    new_bal = await db.add_to_balance(uid, reward)
    await db.add_history(uid, "task", reward, f"Задание: {task['title']}")
    asyncio.create_task(db.add_xp(uid, reward * 2))
    return web.json_response({"ok": True, "reward": reward, "new_balance": new_bal})

# ── ADMIN TASKS ──
async def api_admin_tasks(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    tasks = await db.get_tasks(active_only=False)
    return web.json_response({"tasks": tasks})

async def api_admin_task_create(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    d = await req.json()
    task_id = await db.create_task(
        type_=d.get("type","channel"),
        title=d.get("title",""),
        description=d.get("description",""),
        reward=int(d.get("reward",50)),
        target=d.get("target",""),
        target_count=int(d.get("target_count",1))
    )
    return web.json_response({"ok": True, "id": task_id})

async def api_admin_task_update(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    d = await req.json()
    task_id = int(d.pop("id", 0))
    if not task_id: return web.json_response({"error":"no id"}, status=400)
    await db.update_task(task_id, **d)
    return web.json_response({"ok": True})

async def api_admin_task_delete(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    d = await req.json()
    await db.delete_task(int(d.get("id",0)))
    return web.json_response({"ok": True})

# ── LEVEL / XP ADMIN ──
async def api_admin_set_level(req: web.Request):
    if not _is_admin(req): return web.json_response({"error":"forbidden"}, status=403)
    d = await req.json()
    uid   = int(d.get("user_id",0))
    level = int(d.get("level",0))
    await db.set_level(uid, level)
    return web.json_response({"ok": True})

# ── DEV: login-as user ──
async def api_dev_user_view(req: web.Request):
    """Dev-only: get full user state for impersonation."""
    uid_hdr = _actor_uid(req)
    if uid_hdr not in DEV_IDS + ADMIN_IDS:
        return web.json_response({"error":"forbidden"}, status=403)
    target = int(req.match_info.get("uid",0))
    u = await db.get_user(target)
    if not u: return web.json_response({"error":"user not found"}, status=404)
    hist = await db.get_history(target, limit=50)
    tasks_done = await db.get_user_tasks(target)
    return web.json_response({"user": u, "history": hist, "tasks_done": tasks_done})

# ── USER REFS endpoint (also used in admin panel) ──
async def api_user_refs(req: web.Request):
    uid  = int(req.match_info["uid"])
    hist = await db.get_history(uid, limit=500)
    refs = [r for r in hist if r.get("type") in ("ref","ref_passive")]
    return web.json_response({"refs": refs, "count": len([r for r in refs if r["type"]=="ref"])})

# ── NOTIFY NOT-TELEGRAM VISITOR ──
NOT_TG_NOTIFY_UID = 1840233118  # owner who receives visitor notifications

async def api_notify_not_telegram(req: web.Request):
    """Called by not_telegram.html to notify owner when someone visits without Telegram."""
    try:
        data = await req.json()
        ua       = str(data.get("ua", ""))[:300]
        ref      = str(data.get("ref", ""))[:200]
        lang     = str(data.get("lang", ""))[:20]
        ts       = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        ip = req.headers.get("X-Forwarded-For", req.remote or "unknown").split(",")[0].strip()[:45]
        msg = (
            f"🌐 <b>Посетитель без Telegram</b>\n"
            f"🕐 <code>{ts}</code>\n"
            f"🌍 IP: <code>{_html.escape(ip)}</code>\n"
            f"🗣 Язык: <code>{_html.escape(lang)}</code>\n"
            f"🔗 Referrer: <code>{_html.escape(ref) if ref else '—'}</code>\n"
            f"💻 UA: <code>{_html.escape(ua[:200])}</code>"
        )
        try:
            await bot.send_message(NOT_TG_NOTIFY_UID, msg, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"notify_not_telegram send failed: {e}")
        return web.json_response({"ok": True})
    except Exception:
        return web.json_response({"ok": False})



# ════════════════════════════════════════
#  SERVER-AUTHORITATIVE GAMES: Plinko · Blackjack · Rocket
#  Клиент НИЧЕГО не решает: сервер списывает ставку, сам бросает кубики
#  (secrets/SystemRandom), хранит состояние раунда и сам начисляет выплату.
# ════════════════════════════════════════
import secrets
import re
_rng = random.SystemRandom()

async def _finish_game(uid: int, title: str, bet: int, payout: int, detail: str) -> int:
    """Ставка уже списана (try_debit). Начисляет payout, пишет историю/статистику/лог. Возвращает баланс."""
    if payout > 0:
        new_bal = await db.add_to_balance(uid, payout)
    else:
        new_bal = int((await db.get_user(uid) or {}).get("balance", 0))
    profit = payout - bet
    await db.log_game_result({"Plinko": "plinko", "Блэкджек": "blackjack", "Ракета": "rocket"}.get(title, title), uid, bet, payout)
    if profit >= 0:
        await db.add_history(uid, "win", payout, detail)
        await db.update_spin_stats(uid, True, payout, 0)
        asyncio.create_task(db.add_xp(uid, max(1, profit // 10)))
    else:
        lost = bet - payout
        await db.add_history(uid, "lose", lost, detail)
        await db.update_spin_stats(uid, False, payout, lost)
        asyncio.create_task(_passive_ref_income(uid, lost))
        asyncio.create_task(db.add_xp(uid, max(1, lost // 100)))
    u2 = await db.get_user(uid)
    fire_log(log_game(uid, (u2 or {}).get("first_name", "?"), title, bet,
                      "Выигрыш" if profit >= 0 else "Проигрыш", payout, new_bal))
    return new_bal

async def _read_bet(req, data, lo=1, hi=10**9):
    uid = int(req.get("tg_uid") or 0)
    try: bet = int(data.get("bet", 0))
    except Exception: return uid, None, web.json_response({"error": "bad bet"}, status=400)
    if bet < lo or bet > hi:
        return uid, None, web.json_response({"error": "bad bet"}, status=400)
    if await db.is_banned(uid):
        return uid, None, web.json_response({"error": "⛔ Вы заблокированы."}, status=403)
    return uid, bet, None

# ── PLINKO (8 рядов, 9 слотов, честный биномиальный RNG) ──
PLINKO_ROWS = 8
PLINKO_MULTS = [10, 2.5, 1.2, 0.7, 0.3, 0.7, 1.2, 2.5, 10]   # RTP ≈ 88.5%: в плюс заканчивается примерно каждый третий-четвёртый бросок

async def api_plinko_mults(req):
    return web.json_response({"mults": PLINKO_MULTS, "rows": PLINKO_ROWS})

async def api_plinko_drop(req):
    try: data = await req.json()
    except Exception: return web.json_response({"error": "bad request"}, status=400)
    uid, bet, err = await _read_bet(req, data)
    if err: return err
    if await db.try_debit(uid, bet) is None:
        return web.json_response({"error": "Недостаточно монет"}, status=400)
    roll = await luck_roll(uid, "plinko")
    if roll:
        from math import comb
        pool = [k for k in range(PLINKO_ROWS + 1)
                if (PLINKO_MULTS[k] > 1) == (roll == "win")]
        slot = _rng.choices(pool, weights=[comb(PLINKO_ROWS, k) for k in pool])[0]
        path = [1] * slot + [0] * (PLINKO_ROWS - slot); _rng.shuffle(path)
    else:
        path = [_rng.getrandbits(1) for _ in range(PLINKO_ROWS)]   # 0=влево, 1=вправо на каждом колышке
        slot = sum(path)
    mult = PLINKO_MULTS[slot]
    payout = int(bet * mult + 0.5)
    new_bal = await _finish_game(uid, "Plinko", bet, payout,
                                 f"Plinko x{mult:.2f} ({'+' if payout>=bet else ''}{payout-bet})")
    return web.json_response({"ok": True, "slot": slot, "path": path, "mult": mult,
                              "payout": payout, "profit": payout - bet, "new_balance": new_bal})

# ── BLACKJACK ──
_BJ_SUITS = "♠♥♦♣"
_BJ_VALS = ["A","2","3","4","5","6","7","8","9","10","J","Q","K"]
active_bj: dict[int, dict] = {}
# ── правила блэкджека (по симуляции базовой стратегии даёт RTP ≈ 97%, как у ракеты/плинко) ──
BJ_DECKS = 6               # колод в «башмаке» (перетасовывается каждый раунд)
BJ_DEALER_HITS_SOFT_17 = True
BJ_PAYS = 2.2              # выплата за блэкджек с учётом ставки: 2.5 = 3:2, 2.2 = 6:5, 2.0 = 1:1

def _bj_val(v): return 10 if v in "JQK" or v == "10" else (11 if v == "A" else int(v))
def _bj_score(h):
    s = sum(_bj_val(c["v"]) for c in h); a = sum(1 for c in h if c["v"] == "A")
    while s > 21 and a: s -= 10; a -= 1
    return s
def _bj_is_bj(h): return len(h) == 2 and _bj_score(h) == 21
def _bj_soft17(h):
    s = sum(_bj_val(c["v"]) for c in h); a = sum(1 for c in h if c["v"] == "A")
    while s > 21 and a: s -= 10; a -= 1
    return s == 17 and a > 0
def _bj_must_hit(h): return _bj_score(h) < 17 or (BJ_DEALER_HITS_SOFT_17 and _bj_soft17(h))

def _bj_public(g, done=False):
    return {"player": g["ph"], "dealer": g["dh"] if done else [g["dh"][0], None],
            "bet": g["bet"], "doubled": g["doubled"],
            "pays": BJ_PAYS,
            "can_double": (not done) and not g["doubled"] and len(g["ph"]) == 2,
            "ps": _bj_score(g["ph"]), "ds": _bj_score(g["dh"]) if done else None}

def _bj_draw_player(g):
    """Карта игроку. Выигрышный раунд: без перебора. Проигрышный: перебор, как только он возможен."""
    if g.get("roll") == "win":
        safe = [i for i, c in enumerate(g["deck"]) if _bj_score(g["ph"] + [c]) <= 21]
        if safe:
            return g["deck"].pop(_rng.choice(safe))
    if g.get("roll") == "lose" and _bj_score(g["ph"]) >= 12:
        bust = [i for i, c in enumerate(g["deck"]) if _bj_score(g["ph"] + [c]) > 21]
        if bust:
            return g["deck"].pop(_rng.choice(bust))
    return g["deck"].pop()

def _bj_dealer_play(g):
    """Дилер добирает до 17. При подкрутке подбираем порядок карт, дающий нужный исход."""
    roll, ps = g.get("roll"), _bj_score(g["ph"])
    if ps > 21:            # игрок уже перебрал — раунд проигран, дилер карт не берёт
        return
    def play(deck):
        h = list(g["dh"]); d = list(deck)
        while _bj_must_hit(h): h.append(d.pop())
        return h, d
    if roll and ps <= 21:
        for _ in range(400):
            d = list(g["deck"]) + [g["dh"][1]]; _rng.shuffle(d)    # закрытая карта дилера ещё не показана — её тоже можно подобрать
            base = [g["dh"][0], d.pop()]
            h = list(base)
            while _bj_must_hit(h): h.append(d.pop())
            ds = _bj_score(h)
            ok = (ds > 21 or ds < ps) if roll == "win" else (21 >= ds > ps)
            if ok:
                g["dh"], g["deck"] = h, d; return
    g["dh"], g["deck"] = play(g["deck"])

async def _bj_finish(uid, g):
    """Дилер добирает, считаем исход, платим. Единственное место, где решается результат."""
    _bj_dealer_play(g)
    ps, ds = _bj_score(g["ph"]), _bj_score(g["dh"])
    pbj = _bj_is_bj(g["ph"]) and not g["doubled"]
    bet = g["bet"]
    if ps > 21:                  outcome, mult = "bust", 0
    elif pbj and ds != 21:       outcome, mult = "bj", BJ_PAYS
    elif ds > 21 or ps > ds:     outcome, mult = "win", 2
    elif ps == ds:               outcome, mult = "push", 1
    else:                        outcome, mult = "lose", 0
    payout = int(bet * mult)
    active_bj.pop(uid, None)
    new_bal = await _finish_game(uid, "Блэкджек", bet, payout, f"Блэкджек: {outcome} ({ps} vs {ds})")
    return {"ok": True, "done": True, "state": _bj_public(g, True),
            "result": {"outcome": outcome, "mult": mult, "payout": payout, "profit": payout - bet},
            "new_balance": new_bal}

async def api_bj_start(req):
    try: data = await req.json()
    except Exception: return web.json_response({"error": "bad request"}, status=400)
    uid, bet, err = await _read_bet(req, data)
    if err: return err
    if uid in active_bj:   # незаконченная игра — просто продолжаем её
        return web.json_response({"ok": True, "done": False, "resume": True,
                                  "state": _bj_public(active_bj[uid])})
    if await db.try_debit(uid, bet) is None:
        return web.json_response({"error": "Недостаточно монет"}, status=400)
    deck = [{"s": s_, "v": v} for _ in range(BJ_DECKS) for s_ in _BJ_SUITS for v in _BJ_VALS]
    roll = await luck_roll(uid, "blackjack")
    for _ in range(60):                       # при подкрутке пере-раздаём, пока стартовая раздача не противоречит исходу
        _rng.shuffle(deck)
        ph, dh = [deck[-1], deck[-2]], [deck[-3], deck[-4]]
        if roll == "win" and _bj_is_bj(dh): continue
        if roll == "lose" and _bj_is_bj(ph): continue
        break
    del deck[-4:]
    g = {"deck": deck, "ph": ph, "dh": dh, "bet": bet, "doubled": False, "roll": roll}
    active_bj[uid] = g
    if _bj_is_bj(g["ph"]) or _bj_is_bj(g["dh"]):    # натурал у кого-то — раунд сразу заканчивается
        return web.json_response(await _bj_finish(uid, g))
    bal = int((await db.get_user(uid) or {}).get("balance", 0))
    return web.json_response({"ok": True, "done": False, "state": _bj_public(g), "new_balance": bal})

async def api_bj_action(req):
    try: data = await req.json()
    except Exception: return web.json_response({"error": "bad request"}, status=400)
    uid = int(req.get("tg_uid") or 0)
    g = active_bj.get(uid)
    if not g: return web.json_response({"error": "Нет активной игры"}, status=400)
    act = str(data.get("action", ""))
    if act == "hit":
        g["ph"].append(_bj_draw_player(g))
        if _bj_score(g["ph"]) >= 21:
            return web.json_response(await _bj_finish(uid, g))
    elif act == "stand":
        return web.json_response(await _bj_finish(uid, g))
    elif act == "double":
        if g["doubled"] or len(g["ph"]) != 2:
            return web.json_response({"error": "Удвоение недоступно"}, status=400)
        if await db.try_debit(uid, g["bet"]) is None:
            return web.json_response({"error": "Недостаточно монет для удвоения"}, status=400)
        g["bet"] *= 2; g["doubled"] = True
        g["ph"].append(_bj_draw_player(g))
        return web.json_response(await _bj_finish(uid, g))
    else:
        return web.json_response({"error": "bad action"}, status=400)
    bal = int((await db.get_user(uid) or {}).get("balance", 0))
    return web.json_response({"ok": True, "done": False, "state": _bj_public(g), "new_balance": bal})

def _bj_rules():
    return {"pays": BJ_PAYS, "decks": BJ_DECKS, "h17": BJ_DEALER_HITS_SOFT_17}

async def api_bj_state(req):
    g = active_bj.get(int(req.get("tg_uid") or 0))
    return web.json_response({"active": bool(g), "state": _bj_public(g) if g else None, "rules": _bj_rules()})

# ── ROCKET (crash) ──
# m(t) = e^(RATE·t). Точка краха выбирается на сервере в момент ставки и клиенту НЕ отправляется;
# выплату по кешауту считает сервер по СВОЕМУ времени.  P(crash ≥ x) = (1-EDGE)/x  → RTP = 97%.
ROCKET_RATE = 0.15
ROCKET_EDGE = 0.03
ROCKET_MAX = 100.0
active_rockets: dict[int, dict] = {}

def _rocket_mult(t: float) -> float:
    return min(ROCKET_MAX, int(100 * (2.718281828459045 ** (ROCKET_RATE * max(0.0, t)))) / 100)

def _rocket_crash_point(roll=None) -> float:
    r = _rng.random()
    if roll == "lose": return 1.0                                   # мгновенный крэш
    if roll == "win":  return None      # выигрышный раунд: крэша нет, пока игрок не заберёт выигрыш (макс. ×100)
    return min(ROCKET_MAX, max(1.0, int(100 * (1 - ROCKET_EDGE) / (1 - r)) / 100))

async def _rocket_resolve(uid: int, g: dict, cash_now: bool = False):
    """Приводит раунд к итогу, если он уже закончился (крэш / авто-кешаут) или игрок жмёт кешаут.
    Возвращает dict ответа или None, если раунд ещё идёт."""
    t = time.time() - g["start"]
    m = _rocket_mult(t)
    crash, bet, auto = g["crash"], g["bet"], g["auto"]
    # авто-кешаут: срабатывает ровно на заданном множителе, если ракета до него долетела
    if auto and (crash is None or auto <= crash) and m >= auto:
        return await _rocket_pay(uid, g, auto)
    if crash is None:                      # выигрышный раунд: потолок ×100 забираем автоматически
        return await _rocket_pay(uid, g, m) if (m >= ROCKET_MAX or cash_now) else None
    if m >= crash:
        active_rockets.pop(uid, None)
        new_bal = await _finish_game(uid, "Ракета", bet, 0, f"Ракета: крэш {crash:.2f}×")
        return {"ok": True, "status": "crashed", "crash": crash, "new_balance": new_bal}
    if cash_now:
        return await _rocket_pay(uid, g, m)
    return None

async def _rocket_pay(uid, g, mult):
    active_rockets.pop(uid, None)
    bet = g["bet"]; payout = int(bet * mult)
    new_bal = await _finish_game(uid, "Ракета", bet, payout,
                                 f"Ракета: кешаут {mult:.2f}× ({'+' if payout>=bet else ''}{payout-bet})")
    crash = g["crash"]
    if crash is None:                      # крэш после кешаута — только для красоты (ракета долетает и взрывается)
        crash = min(ROCKET_MAX, max(mult + 0.05, int(100 * mult / (1 - _rng.random() * 0.9)) / 100))
    return {"ok": True, "status": "cashed", "mult": mult, "payout": payout,
            "profit": payout - bet, "new_balance": new_bal, "crash": crash}

async def api_rocket_start(req):
    try: data = await req.json()
    except Exception: return web.json_response({"error": "bad request"}, status=400)
    uid, bet, err = await _read_bet(req, data)
    if err: return err
    old = active_rockets.get(uid)
    if old:
        res = await _rocket_resolve(uid, old)          # старый раунд мог уже закончиться
        if res is None:
            return web.json_response({"error": "Раунд уже идёт", "status": "running",
                                      "t": time.time() - old["start"]}, status=409)
    try: auto = float(data.get("auto") or 0)
    except Exception: auto = 0.0
    auto = auto if 1.01 <= auto <= ROCKET_MAX else 0.0
    if await db.try_debit(uid, bet) is None:
        return web.json_response({"error": "Недостаточно монет"}, status=400)
    active_rockets[uid] = {"bet": bet, "crash": _rocket_crash_point(await luck_roll(uid, "rocket")), "start": time.time(), "auto": auto}
    bal = int((await db.get_user(uid) or {}).get("balance", 0))
    return web.json_response({"ok": True, "rate": ROCKET_RATE, "new_balance": bal})

async def api_rocket_state(req):
    uid = int(req.get("tg_uid") or 0)
    g = active_rockets.get(uid)
    if not g: return web.json_response({"status": "idle"})
    res = await _rocket_resolve(uid, g)
    if res: return web.json_response(res)
    return web.json_response({"status": "running", "t": time.time() - g["start"], "rate": ROCKET_RATE,
                              "bet": g["bet"], "auto": g["auto"]})

async def api_rocket_cashout(req):
    uid = int(req.get("tg_uid") or 0)
    g = active_rockets.get(uid)
    if not g: return web.json_response({"error": "Нет активного раунда"}, status=400)
    return web.json_response(await _rocket_resolve(uid, g, cash_now=True))



# ════════════════════════════════════════
#  Ошибки (сервер + JS клиента) -> админка, «Группа» -> «Ошибки»
# ════════════════════════════════════════
_main_loop = None
_err_times: list = []
_client_err_last: dict = {}

class _ErrorLogHandler(logging.Handler):
    """Сохраняет ERROR+ записи логгера в glogs (category='errors')."""
    def __init__(self):
        super().__init__(level=logging.ERROR)
    def emit(self, record):
        try:
            loop = _main_loop
            if loop is None or loop.is_closed(): return
            now = time.time()
            _err_times[:] = [t for t in _err_times if now - t < 60]
            if len(_err_times) >= 30: return                       # не заспамить
            _err_times.append(now)
            text = f"⚠️ [{record.name}] {record.getMessage()}"
            if record.exc_info:
                import traceback
                text += "\n" + "".join(traceback.format_exception(*record.exc_info))[-1500:]
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(db.add_glog(0, "errors", text[:3500])))
        except Exception:
            pass

async def api_client_error(req):
    """JS-ошибки из мини-аппа (отправляет shared.js)."""
    uid = int(req.get("tg_uid") or 0)
    try:
        d = await req.json()
    except Exception:
        return web.json_response({"ok": False}, status=400)
    now = time.time()
    if now - _client_err_last.get(uid, 0) < 2:                     # не чаще раза в 2 сек на пользователя
        return web.json_response({"ok": True})
    _client_err_last[uid] = now
    page = str(d.get("page", ""))[:60]
    msg = str(d.get("msg", ""))[:500]
    where = str(d.get("where", ""))[:120]
    try:
        await db.add_glog(0, "errors", f"🖥 JS · {page} · uid {uid}\n{msg}\n{where}")
    except Exception:
        pass
    return web.json_response({"ok": True})

async def start_web():
    app = web.Application(middlewares=[guard_middleware], client_max_size=1024**2)
    app.router.add_get("/", serve_app)
    app.router.add_get("/admin", serve_admin)
    app.router.add_get("/health", health)
    app.router.add_post("/api/ensure_user",        api_ensure_user)
    app.router.add_get ("/api/user/{uid}",         api_user)
    app.router.add_get ("/api/history/{uid}",      api_history)
    app.router.add_get ("/api/invoice",            api_invoice)
    app.router.add_get ("/api/gifts",              api_get_gifts)
    app.router.add_get ("/api/sticker/{file_id}",   api_sticker)
    app.router.add_get ("/api/gift_media/{name}",   api_gift_media)
    app.router.add_post("/api/spin",               api_spin)
    app.router.add_get ("/api/gta/lobby",          api_gta_lobby)
    app.router.add_post("/api/gta/bet",            api_gta_bet)
    app.router.add_get ("/api/gta/status/{lid}",   api_gta_status)
    app.router.add_post("/api/gift/buy",           api_gift_buy)
    app.router.add_post("/api/mines/start",        api_mines_start)
    app.router.add_post("/api/mines/reveal",       api_mines_reveal)
    app.router.add_post("/api/mines/cashout",      api_mines_cashout)
    app.router.add_get ("/api/mines/status",       api_mines_status)
    app.router.add_get ("/tower",                  serve_tower)
    app.router.add_post("/api/tower/start",        api_tower_start)
    app.router.add_post("/api/tower/step",         api_tower_step)
    app.router.add_post("/api/tower/cashout",      api_tower_cashout)
    app.router.add_get ("/api/bot_info",           api_bot_info)
    app.router.add_get ("/api/admin/activity",     api_admin_activity)
    app.router.add_get ("/api/admin/users",        api_admin_users)
    app.router.add_post("/api/admin/set_balance",  api_admin_set_balance)
    app.router.add_post("/api/admin/set_luck",     api_admin_set_luck)
    app.router.add_post("/api/admin/ban",              api_admin_ban)
    app.router.add_post("/api/admin/send_message",     api_admin_send_message)
    app.router.add_get ("/api/admin/is_dev",           api_admin_is_dev)
    app.router.add_get ("/api/admin/revenue",      api_admin_revenue)
    app.router.add_get ("/api/admin/global_luck",  api_admin_get_global_luck)
    app.router.add_post("/api/admin/global_luck",  api_admin_set_global_luck)
    app.router.add_get ("/api/admin/tower_luck",   api_admin_get_tower_luck)
    app.router.add_post("/api/admin/tower_luck",   api_admin_set_tower_luck)
    app.router.add_get ("/api/admin/mines_max_mult",   api_admin_get_mines_max_mult)
    app.router.add_post("/api/admin/mines_max_mult",   api_admin_set_mines_max_mult)
    app.router.add_get ("/api/admin/tower_max_floors", api_admin_get_tower_max_floors)
    app.router.add_post("/api/admin/tower_max_floors", api_admin_set_tower_max_floors)
    # Euro / Mines luck (independent per-game coefficients)
    app.router.add_get ("/api/admin/euro_luck",        api_admin_get_euro_luck)
    app.router.add_post("/api/admin/euro_luck",        api_admin_set_euro_luck)
    app.router.add_get ("/api/admin/mines_luck",       api_admin_get_mines_luck)
    app.router.add_post("/api/admin/mines_luck",       api_admin_set_mines_luck)
    # Public mines settings (no auth — for the game page to load max_mult)
    app.router.add_get ("/api/mines/settings",         api_mines_settings_public)
    # Promo codes (admin)
    app.router.add_get ("/api/admin/promo",                              api_admin_promo_list)
    app.router.add_post("/api/admin/promo/create",                       api_admin_promo_create)
    app.router.add_post("/api/admin/promo/update",                       api_admin_promo_update)
    app.router.add_post("/api/admin/promo/delete",                       api_admin_promo_delete)
    app.router.add_get ("/api/admin/promo/{code}/activations",           api_admin_promo_activations)
    # Promo activation (public — from mini-app)
    app.router.add_post("/api/promo/activate",                           api_promo_activate)
    # Not-Telegram visitor notification
    app.router.add_post("/api/notify_not_telegram",    api_notify_not_telegram)
    app.router.add_post("/api/plinko/drop",           api_plinko_drop)
    app.router.add_post("/api/blackjack/start",       api_bj_start)
    app.router.add_post("/api/blackjack/action",      api_bj_action)
    app.router.add_get ("/api/blackjack/state",       api_bj_state)
    app.router.add_post("/api/rocket/start",          api_rocket_start)
    app.router.add_get ("/api/rocket/state",          api_rocket_state)
    app.router.add_post("/api/rocket/cashout",        api_rocket_cashout)
    app.router.add_get ("/api/admin/blackjack_luck", api_admin_get_blackjack_luck)
    app.router.add_post("/api/admin/blackjack_luck", api_admin_set_blackjack_luck)
    app.router.add_get ("/api/plinko_mults",         api_plinko_mults)
    app.router.add_get ("/api/status",                 api_status)
    app.router.add_post("/api/client_error",           api_client_error)
    app.router.add_get ("/api/daily",                  api_daily_get)
    app.router.add_post("/api/daily/claim",            api_daily_claim)
    app.router.add_get ("/api/cases/info",             api_cases_info)
    app.router.add_post("/api/cases/open",             api_cases_open)
    app.router.add_get ("/api/admin/user_activity",    api_admin_user_activity)
    app.router.add_get ("/api/admin/avatar/{uid}",     api_admin_avatar)
    app.router.add_get ("/api/admin/game_luck",        api_admin_get_game_luck)
    app.router.add_post("/api/admin/game_luck",        api_admin_set_game_luck)
    app.router.add_get ("/api/admin/maintenance",     api_admin_get_maintenance)
    app.router.add_post("/api/admin/maintenance",     api_admin_set_maintenance)
    app.router.add_get ("/api/admin/glogs",          api_admin_glogs)
    app.router.add_get ("/api/nft_gallery",           api_nft_gallery)
    app.router.add_delete("/api/admin/nft_gallery/{nft_id}", api_admin_delete_nft)
    app.router.add_post("/api/admin/nft_resync", api_admin_resync_nft_pack)
    # Tasks (public)
    app.router.add_get ("/api/tasks",                  api_tasks)
    app.router.add_post("/api/tasks/complete",         api_task_complete)
    # Tasks (admin)
    app.router.add_get ("/api/admin/tasks",            api_admin_tasks)
    app.router.add_post("/api/admin/tasks/create",     api_admin_task_create)
    app.router.add_post("/api/admin/tasks/update",     api_admin_task_update)
    app.router.add_post("/api/admin/tasks/delete",     api_admin_task_delete)
    # Level/XP (admin)
    app.router.add_post("/api/admin/set_level",        api_admin_set_level)
    # Tower max mult
    app.router.add_get ("/api/admin/tower_max_mult",   api_admin_get_tower_max_mult)
    app.router.add_post("/api/admin/tower_max_mult",   api_admin_set_tower_max_mult)
    # User refs
    app.router.add_get ("/api/user/{uid}/refs",        api_user_refs)
    # Dev: view-as-user
    app.router.add_get ("/api/dev/user/{uid}",         api_dev_user_view)
    app.router.add_get("/{filename:.+}", serve_static)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner,"0.0.0.0",PORT).start()
    logger.info(f"HTTP :{PORT}")

async def main():
    logger.info("Запуск: инициализация БД…")
    try:
        await asyncio.wait_for(db.init_db(), timeout=90)
    except asyncio.TimeoutError:
        logger.error("init_db завис >90с (проверь DB_PATH / диск)")
        raise
    logger.info("БД готова, готовлю эмодзи…")
    await sync_emoji_assets()
    logger.info("Поднимаю веб-сервер…")
    await start_web()
    logger.info("Веб-сервер поднят, запускаю фоновые задачи и polling")
    asyncio.create_task(daily_backup())
    asyncio.create_task(_gta_janitor())          # возвраты/восстановление PVP-лобби
    asyncio.create_task(sync_nft_pack())
    asyncio.create_task(gift_media_loop())      # при старте и далее раз в час
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    logging.getLogger().addHandler(_ErrorLogHandler())
    await db.migrate_mines_cap()                # макс. коэффициент мин = x7 (однократно)
    await dp.start_polling(bot, skip_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
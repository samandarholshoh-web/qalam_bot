import asyncio
from contextlib import closing
import html
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
import pyotp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("qalam_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
  raise ValueError("BOT_TOKEN topilmadi!")

try:
  ADMIN_ID = int((os.getenv("ADMIN_ID") or "9271026986").strip().strip("\"'"))
except ValueError:
  ADMIN_ID = 9271026986

TOTP_SECRET = (
    os.getenv("TOTP_SECRET", "")
    .strip()
    .strip("\"'")
    .replace(" ", "")
    .upper()
)
CLICK_CARD = os.getenv("CLICK_CARD", "9860 0801 1915 0045").strip()
CARD_HOLDER = os.getenv("CARD_HOLDER", "QALAM XIZMATI").strip()
DB_PATH = os.getenv(
    "DB_PATH", "/data/bot_data.db" if os.path.isdir("/data") else "bot_data.db"
).strip()

MINI_APP_URL = (
    os.getenv("MINI_APP_URL") or os.getenv("WEBAPP_URL") or ""
).strip()
INSTAGRAM_URL = os.getenv("INSTAGRAM_URL", "").strip()
TELEGRAM_URL = os.getenv("TELEGRAM_URL", "").strip()

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

_USED_TOTP_CODES: Set[Tuple[str, int]] = set()


class AuthStates(StatesGroup):
  waiting_admin_code = State()


class PaymentFlow(StatesGroup):
  waiting_amount = State()
  waiting_receipt = State()


SHOP_PRODUCTS: Dict[str, int] = {
    "📘 HSK 1 kaligrafiya kitobi — 20 000 so'm": 20000,
    "📘 HSK 1 lug'ati — 15 000 so'm": 15000,
    "🖥️ HSK 1 dars taqdimotlari — 30 000 so'm": 30000,
    "📘 HSK 2 kaligrafiya kitobi — 20 000 so'm": 20000,
    "📘 HSK 2 lug'ati — 15 000 so'm": 15000,
    "🖥️ HSK 2 dars taqdimotlari — 30 000 so'm": 30000,
}


# ==========================================================
# GOOGLE AUTHENTICATOR (TOTP)
# ==========================================================
def _cleanup_used_totp(current_step: int) -> None:
  expired = {item for item in _USED_TOTP_CODES if current_step - item[1] > 3}
  _USED_TOTP_CODES.difference_update(expired)


def verify_totp_code(code: str) -> bool:
  if not TOTP_SECRET:
    logger.error(
        "TOTP_SECRET muhit o'zgaruvchisi bo'sh! Hosting sozlamalarini"
        " tekshiring."
    )
    return False
  cleaned = code.strip().replace(" ", "")
  if not (cleaned.isdigit() and len(cleaned) == 6):
    return False
  try:
    totp = pyotp.TOTP(TOTP_SECRET)
    now = time.time()
    step = int(now // totp.interval)
    _cleanup_used_totp(step)

    if (cleaned, step) in _USED_TOTP_CODES or (
        cleaned,
        step - 1,
    ) in _USED_TOTP_CODES:
      logger.warning("Bu TOTP kodi allaqachon ishlatilgan.")
      return False

    if totp.verify(cleaned, for_time=now, valid_window=2):
      _USED_TOTP_CODES.add((cleaned, step))
      return True
    logger.warning("Kiritilgan TOTP kod mos kelmadi.")
    return False
  except Exception as exc:
    logger.warning("TOTP tekshiruvida xatolik: %s", exc)
    return False


# ==========================================================
# MA'LUMOTLAR BAZASI (SQLite)
# ==========================================================
def _get_conn() -> sqlite3.Connection:
  conn = sqlite3.connect(DB_PATH, timeout=15.0)
  conn.execute("PRAGMA journal_mode=WAL;")
  conn.execute("PRAGMA synchronous=NORMAL;")
  return conn


def init_db() -> None:
  db_dir = os.path.dirname(DB_PATH)
  if db_dir:
    os.makedirs(db_dir, exist_ok=True)
  with closing(_get_conn()) as conn:
    with conn:
      conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    created_at INTEGER
                )
                """)
      conn.execute("""
                CREATE TABLE IF NOT EXISTS receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    reason TEXT,
                    amount INTEGER,
                    photo_file_id TEXT,
                    status TEXT DEFAULT 'pending',
                    created_at INTEGER
                )
                """)


def ensure_user(user: types.User) -> None:
  now_ts = int(time.time())
  name = (user.full_name or "").strip()
  uname = user.username or ""
  with closing(_get_conn()) as conn:
    with conn:
      conn.execute(
          """
                INSERT INTO users (user_id, username, full_name, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name
                """,
          (user.id, uname, name, now_ts),
      )


def save_receipt(user_id: int, reason: str, amount: int, photo_file_id: str) -> int:
  with closing(_get_conn()) as conn:
    with conn:
      cur = conn.execute(
          """
                INSERT INTO receipts (user_id, reason, amount, photo_file_id, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
          (user_id, reason, amount, photo_file_id, int(time.time())),
      )
      return int(cur.lastrowid)


def get_receipt(receipt_id: int) -> Optional[Dict[str, Any]]:
  with closing(_get_conn()) as conn:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM receipts WHERE id = ?",
        (receipt_id,),
    ).fetchone()
    return dict(row) if row else None


def update_receipt_status(receipt_id: int, status: str) -> None:
  with closing(_get_conn()) as conn:
    with conn:
      conn.execute(
          "UPDATE receipts SET status = ? WHERE id = ?", (status, receipt_id)
      )


def get_user_receipts(user_id: int) -> List[Dict[str, Any]]:
  with closing(_get_conn()) as conn:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM receipts WHERE user_id = ? ORDER BY id DESC LIMIT 15",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_pending_receipts(limit: int = 5) -> List[Dict[str, Any]]:
  with closing(_get_conn()) as conn:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
            SELECT id, user_id, reason, amount, photo_file_id, created_at
            FROM receipts
            WHERE status = 'pending'
            ORDER BY id DESC
            LIMIT ?
            """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_bot_stats() -> Tuple[int, int, int, int]:
  with closing(_get_conn()) as conn:
    total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    approved_receipts = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE status = 'approved'"
    ).fetchone()[0]
    pending_receipts = conn.execute(
        "SELECT COUNT(*) FROM receipts WHERE status = 'pending'"
    ).fetchone()[0]
    approved_sum = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM receipts WHERE status = 'approved'"
    ).fetchone()[0]
  return (
      int(total_users),
      int(approved_receipts),
      int(pending_receipts),
      int(approved_sum),
  )


def _is_valid_https_url(url: str) -> bool:
  return url.startswith("https://") and len(url) > len("https://")


# ==========================================================
# KLAVIATURALAR
# ==========================================================
def main_menu_keyboard() -> ReplyKeyboardMarkup:
  first_btn = (
      KeyboardButton(text="📱 Ilovani ochish", web_app=WebAppInfo(url=MINI_APP_URL))
      if _is_valid_https_url(MINI_APP_URL)
      else KeyboardButton(text="📱 Ilovani ochish")
  )
  return ReplyKeyboardMarkup(
      keyboard=[
          [first_btn],
          [KeyboardButton(text="🛒 Do'kon"), KeyboardButton(text="💳 To'lov")],
          [KeyboardButton(text="📸 Instagram"), KeyboardButton(text="✈️ Telegram")],
          [KeyboardButton(text="🔐 Admin")],
      ],
      resize_keyboard=True,
  )


def shop_keyboard() -> ReplyKeyboardMarkup:
  rows = [[KeyboardButton(text=product)] for product in SHOP_PRODUCTS]
  rows.append([KeyboardButton(text="🏠 Bosh menyu")])
  return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def payment_menu_keyboard() -> ReplyKeyboardMarkup:
  return ReplyKeyboardMarkup(
      keyboard=[
          [KeyboardButton(text="📅 Oylik o'qish to'lovi")],
          [
              KeyboardButton(text="🧾 Mening cheklarim"),
              KeyboardButton(text="🏠 Bosh menyu"),
          ],
      ],
      resize_keyboard=True,
  )


def cancel_keyboard() -> ReplyKeyboardMarkup:
  return ReplyKeyboardMarkup(
      keyboard=[[KeyboardButton(text="❌ Bekor qilish")]],
      resize_keyboard=True,
  )


def social_link_inline(label: str, url: str) -> Optional[InlineKeyboardMarkup]:
  if not _is_valid_https_url(url):
    return None
  return InlineKeyboardMarkup(
      inline_keyboard=[[InlineKeyboardButton(text=label, url=url)]]
  )


def admin_receipt_keyboard(uid: int, receipt_id: int) -> InlineKeyboardMarkup:
  return InlineKeyboardMarkup(
      inline_keyboard=[[
          InlineKeyboardButton(
              text="✅ Tasdiqlash",
              callback_data=f"admin_approve:{uid}:{receipt_id}",
          ),
          InlineKeyboardButton(
              text="❌ Rad etish",
              callback_data=f"admin_reject:{uid}:{receipt_id}",
          ),
      ]]
  )


MAIN_MENU_TEXT = (
    "🏠 <b>Bosh menyu</b>\n\n"
    "📱 Darslar, mashqlar, imtihon va reyting endi <b>ilovada</b> — pastdagi"
    " tugmani bosing.\n"
    "🛒 Do'kon va 💳 To'lov — shu botda."
)


def _parse_admin_callback(data: str) -> Optional[Tuple[int, int]]:
  parts = data.split(":")
  if len(parts) < 3:
    return None
  try:
    uid = int(parts[1])
    receipt_id = int(parts[2])
    return uid, receipt_id
  except ValueError:
    return None


def _build_receipt_caption(
    receipt_id: int,
    full_name: str,
    username: Optional[str],
    user_id: int,
    reason: str,
    amount: int,
    status_badge: Optional[str] = None,
) -> str:
  uname = f"@{username}" if username else "yo'q"
  base = (
      f"🧾 <b>Chek (#{receipt_id})</b>\n\n"
      f"👤 Ism: <b>{html.escape(full_name or 'User')}</b>\n"
      f"🔗 Username: {html.escape(uname)}\n"
      f"🆔 ID: <code>{user_id}</code>\n"
      f"📌 Sabab: <b>{html.escape(reason)}</b>\n"
      f"💰 Summa: <b>{amount:,} so'm</b>"
  )
  if status_badge:
    return f"{base}\n\n{status_badge}"
  return base


# ==========================================================
# HANDLERLAR
# ==========================================================
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
  if not message.from_user:
    return
  await state.clear()
  ensure_user(message.from_user)
  await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())


@dp.callback_query(F.data.startswith("admin_approve:"))
async def cb_admin_approve(callback: CallbackQuery) -> None:
  if not callback.from_user or not callback.data:
    return
  if callback.from_user.id != ADMIN_ID:
    await callback.answer("Ruxsat yo'q", show_alert=True)
    return

  parsed = _parse_admin_callback(callback.data)
  if not parsed:
    await callback.answer("Noto'g'ri ma'lumot", show_alert=True)
    return

  uid, receipt_id = parsed
  receipt = get_receipt(receipt_id) if receipt_id > 0 else None
  if receipt and receipt.get("status") != "pending":
    await callback.answer("Bu chek allaqachon ko'rib chiqilgan", show_alert=True)
    return

  if receipt_id > 0:
    update_receipt_status(receipt_id, "approved")

  await callback.answer("Tasdiqlandi!")
  if callback.message and isinstance(callback.message, Message):
    try:
      if receipt:
        new_cap = _build_receipt_caption(
            receipt_id=receipt_id,
            full_name="Foydalanuvchi",
            username=None,
            user_id=uid,
            reason=str(receipt.get("reason") or "To'lov"),
            amount=int(receipt.get("amount") or 0),
            status_badge="✅ <b>TASDIQLANDI</b>",
        )
        await callback.message.edit_caption(caption=new_cap, reply_markup=None)
      else:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
      pass

  try:
    await bot.send_message(
        uid,
        (
            "✅ To'lovingiz administrator tomonidan tasdiqlandi! Ilovadan"
            " foydalanishingiz mumkin."
        ),
    )
  except Exception as exc:
    logger.warning("Foydalanuvchiga tasdiq yuborilmadi (%s): %s", uid, exc)


@dp.callback_query(F.data.startswith("admin_reject:"))
async def cb_admin_reject(callback: CallbackQuery) -> None:
  if not callback.from_user or not callback.data:
    return
  if callback.from_user.id != ADMIN_ID:
    await callback.answer("Ruxsat yo'q", show_alert=True)
    return

  parsed = _parse_admin_callback(callback.data)
  if not parsed:
    await callback.answer("Noto'g'ri ma'lumot", show_alert=True)
    return

  uid, receipt_id = parsed
  receipt = get_receipt(receipt_id) if receipt_id > 0 else None
  if receipt and receipt.get("status") != "pending":
    await callback.answer("Bu chek allaqachon ko'rib chiqilgan", show_alert=True)
    return

  if receipt_id > 0:
    update_receipt_status(receipt_id, "rejected")

  await callback.answer("Rad etildi")
  if callback.message and isinstance(callback.message, Message):
    try:
      if receipt:
        new_cap = _build_receipt_caption(
            receipt_id=receipt_id,
            full_name="Foydalanuvchi",
            username=None,
            user_id=uid,
            reason=str(receipt.get("reason") or "To'lov"),
            amount=int(receipt.get("amount") or 0),
            status_badge="❌ <b>RAD ETILDI</b>",
        )
        await callback.message.edit_caption(caption=new_cap, reply_markup=None)
      else:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
      pass

  try:
    await bot.send_message(
        uid, "❌ Yuborilgan chek rad etildi. Qayta tekshirib yuboring."
    )
  except Exception as exc:
    logger.warning("Foydalanuvchiga rad javobi yuborilmadi (%s): %s", uid, exc)


@dp.message(PaymentFlow.waiting_amount)
async def process_payment_amount(message: Message, state: FSMContext) -> None:
  if not message.from_user:
    return
  ensure_user(message.from_user)
  text = (message.text or "").strip()

  if text in ("❌ Bekor qilish", "🏠 Bosh menyu"):
    await state.clear()
    await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())
    return

  cleaned = text.replace(" ", "").replace(",", "")
  if not cleaned.isdigit() or int(cleaned) <= 0:
    await message.answer(
        "❗️ Iltimos, summani faqat musbat raqam bilan yozing (masalan: 500000).",
        reply_markup=cancel_keyboard(),
    )
    return

  amount = int(cleaned)
  await state.update_data(amount=amount, reason="📅 Oylik o'qish to'lovi")
  await state.set_state(PaymentFlow.waiting_receipt)
  await message.answer(
      f"💳 Karta raqami: <code>{html.escape(CLICK_CARD)}</code>"
      f" (<b>{html.escape(CARD_HOLDER)}</b>)\n"
      "📌 Maqsad: <b>📅 Oylik o'qish to'lovi</b>\n"
      f"💰 Summa: <b>{amount:,} so'm</b>\n\n"
      "To'lovni amalga oshiring va <b>chek rasmini</b> shu yerga yuboring:",
      reply_markup=cancel_keyboard(),
  )


@dp.message(PaymentFlow.waiting_receipt, F.photo)
async def process_receipt_photo(message: Message, state: FSMContext) -> None:
  if not message.from_user or not message.photo:
    return
  ensure_user(message.from_user)
  data = await state.get_data()
  amount = int(data.get("amount") or 0)
  reason = str(data.get("reason") or "To'lov")

  if amount <= 0:
    await state.clear()
    await message.answer(
        (
            "❗️ To'lov summasi topilmadi. Iltimos, to'lov jarayonini boshidan"
            " boshlang."
        ),
        reply_markup=main_menu_keyboard(),
    )
    return

  photo_id = message.photo[-1].file_id
  receipt_id = save_receipt(message.from_user.id, reason, amount, photo_id)
  await state.clear()

  await message.answer(
      "✅ <b>Chekingiz qabul qilindi va adminga yuborildi!</b>\n"
      "Administrator tasdiqlashini kuting.",
      reply_markup=main_menu_keyboard(),
  )

  if ADMIN_ID > 0:
    caption = _build_receipt_caption(
        receipt_id=receipt_id,
        full_name=message.from_user.full_name or "User",
        username=message.from_user.username,
        user_id=message.from_user.id,
        reason=reason,
        amount=amount,
    )
    try:
      await bot.send_photo(
          chat_id=ADMIN_ID,
          photo=photo_id,
          caption=caption,
          reply_markup=admin_receipt_keyboard(message.from_user.id, receipt_id),
      )
    except Exception as exc:
      logger.warning("Adminga chek yuborilmadi: %s", exc)


@dp.message(PaymentFlow.waiting_receipt)
async def process_receipt_non_photo(message: Message, state: FSMContext) -> None:
  if not message.from_user:
    return
  text = (message.text or "").strip()
  if text in ("❌ Bekor qilish", "🏠 Bosh menyu"):
    await state.clear()
    await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())
    return
  await message.answer(
      "❗️ Iltimos, chekni rasm ko'rinishida yuboring yoki «❌ Bekor qilish»"
      " tugmasini bosing.",
      reply_markup=cancel_keyboard(),
  )


@dp.message(AuthStates.waiting_admin_code)
async def process_admin_code(message: Message, state: FSMContext) -> None:
  if not message.from_user:
    return
  text = (message.text or "").strip()
  if text in ("❌ Bekor qilish", "🏠 Bosh menyu"):
    await state.clear()
    await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())
    return

  if message.from_user.id != ADMIN_ID:
    await state.clear()
    await message.answer(
        "❌ Sizda admin bo'limiga kirish huquqi yo'q.",
        reply_markup=main_menu_keyboard(),
    )
    return

  if verify_totp_code(text):
    await state.clear()
    total_u, approved_r, pending_r, approved_sum = get_bot_stats()
    pending_list = get_pending_receipts(limit=5)
    await message.answer(
        "📊 <b>ADMIN PANEL — STATISTIKA</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{total_u}</b> ta\n"
        f"✅ Tasdiqlangan cheklar: <b>{approved_r}</b> ta\n"
        f"💰 Tasdiqlangan tushum: <b>{approved_sum:,} so'm</b>\n"
        f"⏳ Tekshiruvdagi cheklar: <b>{pending_r}</b> ta\n"
        f"💳 Karta: <code>{html.escape(CLICK_CARD)}</code>",
        reply_markup=main_menu_keyboard(),
    )
    for item in pending_list:
      item_id = int(item["id"])
      item_uid = int(item["user_id"])
      cap = _build_receipt_caption(
          receipt_id=item_id,
          full_name="Foydalanuvchi",
          username=None,
          user_id=item_uid,
          reason=str(item["reason"]),
          amount=int(item["amount"]),
          status_badge="⏳ <b>KUTILMOQDA</b>",
      )
      try:
        await bot.send_photo(
            chat_id=ADMIN_ID,
            photo=str(item["photo_file_id"]),
            caption=cap,
            reply_markup=admin_receipt_keyboard(item_uid, item_id),
        )
      except Exception as exc:
        logger.warning("Kutilayotgan chekni yuborishda xato (#%s): %s", item_id, exc)
  else:
    await message.answer(
        "❌ <b>Google Authenticator kodi noto'g'ri, eskirgan yoki"
        " ishlatilgan!</b>\n"
        "Yangi 6 xonali kodni kiriting yoki «❌ Bekor qilish» tugmasini bosing.",
        reply_markup=cancel_keyboard(),
    )


@dp.message(F.text)
async def handle_text(message: Message, state: FSMContext) -> None:
  if not message.from_user or not message.text:
    return
  text = message.text.strip()
  ensure_user(message.from_user)

  if text in ("🏠 Bosh menyu", "❌ Bekor qilish"):
    await state.clear()
    await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())
    return

  if text == "🛒 Do'kon":
    await state.clear()
    await message.answer(
        "🛒 <b>Do'kon</b>\n\n"
        "Kaligrafiya kitoblari, lug'atlar va dars taqdimotlari. Mahsulotni"
        " tanlang 👇\n\n"
        "⚠️ <i>Ushbu qo'llanmalar mualliflik huquqi bilan himoyalangan. "
        "Ularni nusxalash, boshqalarga tarqatish va sotish qat'iyan man"
        " etiladi.</i>",
        reply_markup=shop_keyboard(),
    )
    return

  if text in SHOP_PRODUCTS:
    price = SHOP_PRODUCTS[text]
    await state.update_data(amount=price, reason=text)
    await state.set_state(PaymentFlow.waiting_receipt)
    await message.answer(
        f"💳 Karta raqami: <code>{html.escape(CLICK_CARD)}</code>"
        f" (<b>{html.escape(CARD_HOLDER)}</b>)\n"
        f"📌 Mahsulot: <b>{html.escape(text)}</b>\n"
        f"💰 Summa: <b>{price:,} so'm</b>\n\n"
        "To'lovni amalga oshiring va <b>chek rasmini</b> shu yerga yuboring:",
        reply_markup=cancel_keyboard(),
    )
    return

  if text == "💳 To'lov":
    await state.clear()
    await message.answer(
        "💳 <b>To'lov</b>\n\n"
        "Nima uchun to'laysiz?\n\n"
        "Kartaga pul o'tkazasiz va chek rasmini shu yerga yuborasiz — "
        "administrator tasdiqlagach, kurs ochiladi yoki to'lov hisobingizga"
        " yoziladi.\n\n"
        f"💳 Karta: <code>{html.escape(CLICK_CARD)}</code>"
        f" (<b>{html.escape(CARD_HOLDER)}</b>)",
        reply_markup=payment_menu_keyboard(),
    )
    return

  if text == "📅 Oylik o'qish to'lovi":
    await state.set_state(PaymentFlow.waiting_amount)
    await message.answer(
        "📅 <b>Oylik o'qish to'lovi</b>\n\n"
        "Qancha to'lamoqchisiz? Summani raqam bilan yozing (masalan:"
        " 500000).",
        reply_markup=cancel_keyboard(),
    )
    return

  if text == "🧾 Mening cheklarim":
    receipts = get_user_receipts(message.from_user.id)
    if not receipts:
      await message.answer(
          "🧾 Hali chek yuborilmagan.", reply_markup=payment_menu_keyboard()
      )
      return
    status_map = {
        "pending": "⏳ Tekshiruvda",
        "approved": "✅ Tasdiqlangan",
        "rejected": "❌ Rad etilgan",
    }
    lines = [
        f"• #{r['id']} — <b>{html.escape(str(r['reason']))}</b>"
        f" ({int(r['amount']):,} so'm) —"
        f" {status_map.get(str(r['status']), str(r['status']))}"
        for r in receipts
    ]
    await message.answer(
        "🧾 <b>Mening cheklarim:</b>\n\n" + "\n".join(lines),
        reply_markup=payment_menu_keyboard(),
    )
    return

  if text == "📸 Instagram":
    if not _is_valid_https_url(INSTAGRAM_URL):
      await message.answer(
          "ℹ️ Instagram havolasi (<code>INSTAGRAM_URL</code>) sozlanmagan."
      )
      return
    kb = social_link_inline("📸 Instagram sahifani ochish", INSTAGRAM_URL)
    await message.answer(
        f"📸 <b>Instagram:</b> {html.escape(INSTAGRAM_URL)}", reply_markup=kb
    )
    return

  if text == "✈️ Telegram":
    if not _is_valid_https_url(TELEGRAM_URL):
      await message.answer(
          "ℹ️ Telegram havolasi (<code>TELEGRAM_URL</code>) sozlanmagan."
      )
      return
    kb = social_link_inline("✈️ Telegram kanalni ochish", TELEGRAM_URL)
    await message.answer(
        f"✈️ <b>Telegram:</b> {html.escape(TELEGRAM_URL)}", reply_markup=kb
    )
    return

  if text == "🔐 Admin":
    await state.set_state(AuthStates.waiting_admin_code)
    await message.answer(
        "🔐 <b>Admin bo'limiga kirish</b>\n\n"
        "Google Authenticator ilovasidagi 6 xonali kodni kiriting:",
        reply_markup=cancel_keyboard(),
    )
    return

  if text == "📱 Ilovani ochish":
    if not _is_valid_https_url(MINI_APP_URL):
      await message.answer(
          "ℹ️ Mini Ilova uchun <code>MINI_APP_URL</code> (HTTPS manzil)"
          " sozlang."
      )
      return

  await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard())


async def main() -> None:
  init_db()
  await bot.delete_webhook(drop_pending_updates=False)
  logger.info("Bot ishga tushmoqda...")
  await dp.start_polling(
      bot,
      allowed_updates=dp.resolve_used_update_types(),
  )


if __name__ == "__main__":
  asyncio.run(main())

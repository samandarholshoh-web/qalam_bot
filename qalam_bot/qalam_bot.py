import asyncio
from contextlib import closing
import html
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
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

# Click karta va $1 to'lov sozlamalari
CLICK_CARD = os.getenv("CLICK_CARD", "9860 0801 1915 0045").strip()
CARD_HOLDER = os.getenv("CARD_HOLDER", "QALAM XIZMATI").strip()
CLICK_URL = os.getenv("CLICK_URL", "").strip()

try:
  PROJECT_1USD_UZS = int(
      (os.getenv("PROJECT_1USD_UZS") or "13000")
      .strip()
      .replace(" ", "")
      .replace("_", "")
  )
except ValueError:
  PROJECT_1USD_UZS = 13000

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
    "💎 Yakuniy loyiha ($1)": PROJECT_1USD_UZS,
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
  if not url:
    return False
  try:
    parsed = urlparse(url.strip())
    return parsed.scheme == "https" and bool(parsed.netloc)
  except Exception:
    return False

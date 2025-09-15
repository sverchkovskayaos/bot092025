# todo_bot.py
import os, json, re, asyncio, logging
from datetime import datetime, timedelta, time, timezone
import zoneinfo
import aiosqlite
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatType
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from openai import AsyncOpenAI

# ── Конфиг и логирование ───────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TZ_DEFAULT = os.getenv("TZ_DEFAULT", "Europe/Berlin")
DB_PATH = os.getenv("DB_PATH", "data.db")
REMIND_OFFSET_MIN = int(os.getenv("REMIND_OFFSET_MIN", "10"))

if not TELEGRAM_TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN не задан в окружении")
if not OPENAI_API_KEY:
    logging.warning("OPENAI_API_KEY не задан — NLU не будет работать (используются эвристики)")

bot = Bot(token=TELEGRAM_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
scheduler = AsyncIOScheduler()
oai = AsyncOpenAI(api_key=OPENAI_API_KEY, timeout=20.0, max_retries=2)

# ── Вспомогательные функции времени ───────────────────────────────────────────
def to_tz(dt: datetime | None, tz_name: str) -> datetime | None:
    if dt is None:
        return None
    try:
        return dt.astimezone(zoneinfo.ZoneInfo(tz_name))
    except Exception:
        return dt.astimezone(timezone.utc)

def fmt_dt(dt: datetime | None, tz_name: str) -> str:
    if dt is None:
        return "без срока"
    local = to_tz(dt, tz_name)
    if local is None:
        return "без срока"
    return local.strftime("%d.%m.%Y %H:%M")

def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()

def from_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

# ── Утилита: Row -> dict ──────────────────────────────────────────────────────
def row_to_dict(row: Any) -> dict[str, Any]:
    try:
        keys = row.keys()
        return {k: row[k] for k in keys}
    except Exception:
        try:
            return dict(row)  # type: ignore[arg-type]
        except Exception:
            return {}

# ── БД: SQLite (aiosqlite) ────────────────────────────────────────────────────
CREATE_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY,
  tz TEXT NOT NULL DEFAULT 'Europe/Berlin',
  locale TEXT NOT NULL DEFAULT 'ru'
);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_tg_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  due_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  completed_at TEXT,
  priority INTEGER NOT NULL DEFAULT 2,
  status TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  remind_at TEXT NOT NULL,
  sent_at TEXT
);
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_SQL)
        await db.commit()

async def ensure_user(tg_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        row = await cur.fetchone()
        if not row:
            await db.execute("INSERT INTO users(tg_id, tz, locale) VALUES(?,?,?)", (tg_id, TZ_DEFAULT, "ru"))
            await db.commit()
            cur = await db.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,))
            row = await cur.fetchone()
        return row_to_dict(row) if row else {"tg_id": tg_id, "tz": TZ_DEFAULT, "locale": "ru"}

async def create_task(user_tg_id: int, title: str, due_at: datetime | None, priority: int = 2) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO tasks(user_tg_id,title,due_at,priority) VALUES(?,?,?,?)",
            (user_tg_id, title, iso_utc(due_at) if due_at else None, priority),
        )
        task_id = int(cur.lastrowid)
        await db.commit()
        return task_id

async def create_reminder(task_id: int, remind_at: datetime):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO reminders(task_id, remind_at) VALUES(?,?)", (task_id, iso_utc(remind_at)))
        await db.commit()

async def list_open_tasks(user_tg_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

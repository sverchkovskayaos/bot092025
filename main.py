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
    """Вернёт datetime в указанной TZ или None; устойчиво к ошибкам ZoneInfo."""
    if dt is None:
        return None
    try:
        return dt.astimezone(zoneinfo.ZoneInfo(tz_name))
    except Exception:
        # Фолбэк на UTC, если TZ недоступна (например, в минимальных окружениях)
        return dt.astimezone(timezone.utc)

def fmt_dt(dt: datetime | None, tz_name: str) -> str:
    """Форматирует дату или возвращает 'без срока' при None/ошибке TZ."""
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

# ── Утилита: корректное приведение Row -> dict для aiosqlite ──────────────────
def row_to_dict(row: Any) -> dict[str, Any]:
    """Преобразует aiosqlite.Row в словарь без предупреждений анализаторов."""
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
  due_at TEXT,                         -- ISO8601 (UTC)
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  completed_at TEXT,
  priority INTEGER NOT NULL DEFAULT 2, -- 1=High,2=Medium,3=Low
  status TEXT NOT NULL DEFAULT 'open'  -- open|done|archived
);
CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  remind_at TEXT NOT NULL,             -- ISO8601 (UTC)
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
        # берём lastrowid прямо из курсора после INSERT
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
        cur = await db.execute("""
            SELECT * FROM tasks
            WHERE user_tg_id=? AND status='open'
            ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at
        """, (user_tg_id,))
        rows = await cur.fetchall()
        return [row_to_dict(r) for r in rows]

async def complete_task(task_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE tasks SET status='done', completed_at=datetime('now') WHERE id=?",
            (task_id,),
        )
        await db.commit()
        return cur.rowcount > 0

async def due_reminders() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
        SELECT r.id AS rid, r.remind_at, t.id AS task_id, t.title, t.due_at, t.user_tg_id, u.tz
        FROM reminders r
        JOIN tasks t ON t.id = r.task_id
        JOIN users u ON u.tg_id = t.user_tg_id
        WHERE r.sent_at IS NULL
        """)
        rows = await cur.fetchall()
        return [row_to_dict(r) for r in rows]

async def mark_reminder_sent(reminder_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE reminders SET sent_at=? WHERE id=?",
            (iso_utc(datetime.now(timezone.utc)), reminder_id),
        )
        await db.commit()

# ── NLU: OpenAI JSON (intent + сущности) + фолбэк-эвристики ───────────────────
SYSTEM_PROMPT = """
Ты парсер задач и ассистент по продуктивности. Возвращай ТОЛЬКО валидный JSON по схеме.
Если чего-то нет в сообщении, ставь null. Язык пользователя — русский.
Интерпретируй относительные даты во временной зоне пользователя (передана отдельно).
Старайся извлечь краткий заголовок задачи.
"""

JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["add_task","show_tasks","complete_task","move_task"]},
        "title": {"type": ["string", "null"]},
        "datetime_iso": {"type": ["string", "null"], "description": "ISO8601 c TZ, например 2025-09-13T09:00:00+02:00"},
        "priority": {"type": "string", "enum": ["high","medium","low","auto"], "default": "auto"}
    },
    "required": ["action"]
}

TIME_RE = re.compile(r"(?:в\s*)?(\d{1,2})(?::(\d{2}))?\s*(утра|дня|вечера|ночи)?", re.I)

def _heuristic_dt(text: str, tz: str) -> datetime | None:
    now = datetime.now(zoneinfo.ZoneInfo(tz))
    tl = text.lower()
    base = None
    if "послезавтра" in tl: base = (now + timedelta(days=2)).date()
    elif "завтра" in tl:    base = (now + timedelta(days=1)).date()
    elif "сегодня" in tl:   base = now.date()

    t = None
    m = TIME_RE.search(tl)
    if m:
        hh = int(m.group(1)); mm = int(m.group(2) or 0); mer = (m.group(3) or "").lower()
        if mer in ("дня","вечера") and 1 <= hh <= 11: hh += 12
        t = time(hh, mm)
    if base:
        return datetime.combine(base, t or time(9,0), tzinfo=now.tzinfo)
    return None

def _heuristic_title(text: str) -> str:
    t = re.sub(r"(?i)(сегодня|завтра|послезавтра)", "", text)
    t = TIME_RE.sub("", t)
    return t.strip(" .,:;—-–")

def _priority_num(s: str | None, src_text: str) -> int:
    if s == "high": return 1
    if s == "low":  return 3
    if s == "medium": return 2
    st = (src_text or "").lower()
    if any(w in st for w in ("срочно","дедлайн","важно","клиент","директор")): return 1
    if any(w in st for w in ("сегодня","завтра")): return 2
    return 3

async def nlu_parse(text: str, tz: str) -> dict:
    if not OPENAI_API_KEY:
        dt_ = _heuristic_dt(text, tz)
        return {
            "action": "show_tasks" if any(w in text.lower() for w in ("покажи","список","/tasks")) else "add_task",
            "title": _heuristic_title(text) or text,
            "datetime_iso": dt_.isoformat() if dt_ else None,
            "priority": "auto"
        }

    try:
        if _LastChat.chat_id:
            asyncio.create_task(bot.send_chat_action(_LastChat.chat_id, ChatAction.TYPING))

        resp = await oai.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role":"system","content": SYSTEM_PROMPT},
                {"role":"user", "content": f"TZ: {tz}\nСообщение: {text}\nВерни JSON по схеме: {json.dumps(JSON_SCHEMA, ensure_ascii=False)}"}
            ],
            temperature=0.2,
            max_tokens=300,
        )
        raw = resp.choices[0].message.content.strip()
        data = json.loads(raw)
        action = data.get("action")
        if action not in ("add_task","show_tasks","complete_task","move_task"):
            raise ValueError("invalid action")
        return data
    except Exception as e:
        logging.warning("NLU fallback (%s). Raw parse failed.", e)
        dt_ = _heuristic_dt(text, tz)
        return {
            "action": "show_tasks" if any(w in text.lower() for w in ("покажи","список","/tasks")) else "add_task",
            "title": _heuristic_title(text) or text,
            "datetime_iso": dt_.isoformat() if dt_ else None,
            "priority": "auto"
        }

# ── Telegram UI ────────────────────────────────────────────────────────────────
def kb_task(task_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Готово", callback_data=f"done:{task_id}")]
    ])

def tasks_list_md(tasks: list[dict], tz: str) -> str:
    if not tasks:
        return "Пока задач нет. Напишите, например: «Завтра в 9:00 купить кофе»"
    lines = ["📋 <b>Активные задачи</b>:"]
    for t in tasks:
        due = fmt_dt(from_iso(t.get("due_at")), tz) if t.get("due_at") else "без срока"
        lines.append(f"• {t['title']} — {due}")
    return "\n".join(lines)

# ── Helpers: guard для private и получения user_id ─────────────────────────────
async def _guard_private(m: Message) -> bool:
    """Возвращает True, если чат приватный и можно работать дальше, иначе отправляет подсказку и False."""
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Я работаю только в личных сообщениях. Напишите мне в приват 😊")
        return False
    return True

def _user_id(m: Message) -> int:
    # Здесь вызывается только после _guard_private, так что from_user не None
    assert m.from_user is not None
    return m.from_user.id

# ── Handlers ──────────────────────────────────────────────────────────────────
class _LastChat:
    chat_id: int | None = None
_LastChat.chat_id = None

@dp.message(Command("start"))
async def start_cmd(m: Message):
    if not await _guard_private(m):
        return
    uid = _user_id(m)
    await ensure_user(uid)
    await m.answer("Привет! Я AI To-Do ассистент.\nНапиши: «Завтра в 9 утра созвон с Петром» — я добавлю задачу и напомню за 10 минут.\nПосмотреть дела: /tasks")

@dp.message(Command("tasks"))
@dp.message(F.text.startswith("/tasks"))
async def tasks_cmd(m: Message):
    if not await _guard_private(m):
        return
    uid = _user_id(m)
    user = await ensure_user(uid)
    tasks = await list_open_tasks(user["tg_id"])
    await m.answer(tasks_list_md(tasks, user["tz"]))

@dp.message(F.text)
async def any_text(m: Message):
    if not await _guard_private(m):
        return
    _LastChat.chat_id = m.chat.id
    uid = _user_id(m)
    user = await ensure_user(uid)
    text = (m.text or "").strip()

    parsed = await nlu_parse(text, user["tz"])
    action = parsed.get("action")

    if action == "show_tasks":
        tasks = await list_open_tasks(user["tg_id"])
        return await m.answer(tasks_list_md(tasks, user["tz"]))

    if action == "add_task":
        title = parsed.get("title") or text
        dt_iso = parsed.get("datetime_iso")
        due_at = from_iso(dt_iso)
        prio_num = {"high":1,"medium":2,"low":3}.get(parsed.get("priority") or "medium", 2)

        task_id = await create_task(user["tg_id"], title, due_at, prio_num)
        if due_at:
            await create_reminder(task_id, due_at - timedelta(minutes=REMIND_OFFSET_MIN))

        return await m.answer(
            f"📝 <b>Задача добавлена</b>\n«{title}»\n⏰ {fmt_dt(due_at, user['tz']) if due_at else 'без срока'}\nПриоритет: {['—','Высокий','Средний','Низкий'][prio_num] if prio_num in (1,2,3) else '—'}",
            reply_markup=kb_task(task_id)
        )

    return await m.answer("Я понял сообщение как запрос на задачу. Можешь также написать /tasks, чтобы посмотреть список.")

@dp.callback_query(F.data.startswith("done:"))
async def done_cb(c: CallbackQuery):
    task_id = int(c.data.split(":")[1])
    ok = await complete_task(task_id)
    await c.answer("Готово" if ok else "Не удалось")
    if ok and c.message:
        await c.message.edit_text(c.message.html_text + "\n\n✅ Выполнено")

# ── Планировщик напоминаний ───────────────────────────────────────────────────
async def scan_and_notify():
    now_utc = datetime.now(timezone.utc)
    rows = await due_reminders()
    for r in rows:
        remind_at = from_iso(r.get("remind_at"))
        if remind_at and remind_at.astimezone(timezone.utc) <= now_utc:
            due_at = from_iso(r.get("due_at")) if r.get("due_at") else None
            try:
                await bot.send_message(
                    r["user_tg_id"],
                    f"🔔 Напоминание: {r['title']}\n⏰ {fmt_dt(due_at, r['tz']) if due_at else 'без срока'}"
                )
                await mark_reminder_sent(int(r["rid"]))
            except Exception as e:
                logging.warning("Не удалось отправить напоминание: %s", e)

# ── Точка входа ───────────────────────────────────────────────────────────────
async def main():
    await init_db()
    # Пулл напоминаний каждые 30 сек
    scheduler.add_job(scan_and_notify, "interval", seconds=30)
    scheduler.start()

    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Starting polling ...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

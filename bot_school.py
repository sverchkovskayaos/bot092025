import asyncio
import os
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, KeyboardButton, ReplyKeyboardMarkup
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.utils.markdown import hbold
from aiogram.fsm.storage.memory import MemoryStorage
from dotenv import load_dotenv
import aiosqlite

# 🔐 ВСТАВЬ СВОЙ TELEGRAM ТОКЕН
TOKEN = "7646178481:AAFDjevNs-QsLg5AvkYeEtnzceHFwSygPrs"

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

# Основное меню
main_kb = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="📅 Расписание занятий")],
    [KeyboardButton(text="📚 Домашнее задание")],
    [KeyboardButton(text="📞 Запись на консультацию")]
], resize_keyboard=True)

# Домашка
homeworks = {
    "Математика": "Решить задачи №1-5 на стр. 42",
    "Английский": "Выучить слова на тему 'Погода'",
    "Информатика": "Сделать проект по Python"
}

# Дни уроков: Пн, Ср, Пт
lesson_days = [0, 2, 4]
weekday_names_ru = {
    'Monday': 'Понедельник',
    'Tuesday': 'Вторник',
    'Wednesday': 'Среда',
    'Thursday': 'Четверг',
    'Friday': 'Пятница',
    'Saturday': 'Суббота',
    'Sunday': 'Воскресенье',
}


@dp.message(F.text == "/start")
async def cmd_start(message: Message):
    async with aiosqlite.connect("database.db") as db:
        await db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY)")
        await db.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (message.chat.id,))
        await db.commit()
    await message.answer("👋 Добро пожаловать в бот онлайн-школы!\nВыберите действие:", reply_markup=main_kb)


@dp.message(F.text == "📅 Расписание занятий")
async def schedule(message: Message):
    today = datetime.now()
    msg = "📅 Расписание на 2 недели:\n"
    for i in range(14):
        day = today + timedelta(days=i)
        if day.weekday() in lesson_days:
            weekday_ru = weekday_names_ru[day.strftime('%A')]
            msg += f"📖 {weekday_ru}, {day.strftime('%d.%m')} в 10:00 МСК\n"
    await message.answer(msg)


@dp.message(F.text == "📚 Домашнее задание")
async def homework(message: Message):
    msg = "📚 Домашние задания:\n"
    for subject, task in homeworks.items():
        msg += f"🔹 {hbold(subject)}: {task}\n"
    await message.answer(msg)


@dp.message(F.text == "📞 Запись на консультацию")
async def ask_consultation(message: Message):
    await message.answer("✍️ Введите ваше имя и дату консультации (например: Иван, 12.07 15:00):")


@dp.message(F.text.regexp(r"[А-Яа-яA-Za-zёЁ\s]+,\s*\d{2}\.\d{2}\s+\d{2}:\d{2}"))
async def save_consultation(message: Message):
    if not message.text:
        await message.answer("❌ Не удалось прочитать сообщение. Пожалуйста, введите текст.")
        return

    try:
        name, time_str = message.text.split(",", 1)
        name = name.strip()
        time_str = time_str.strip()

        try:
            consultation_datetime = datetime.strptime(time_str, "%d.%m %H:%M")
        except ValueError:
            await message.answer("❌ Неверный формат даты и времени. Пример: 12.07 15:00")
            return

        async with aiosqlite.connect("database.db") as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS consultations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT,
                    time TEXT
                )
            """)
            await db.execute(
                "INSERT INTO consultations (name, time) VALUES (?, ?)",
                (name, consultation_datetime.strftime("%d.%m %H:%M"))
            )
            await db.commit()

        await message.answer("✅ Вы записаны на консультацию!")

    except Exception as e:
        await message.answer("❌ Ошибка при обработке. Попробуйте снова или свяжитесь с админом.")


async def reminder_loop():
    while True:
        now = datetime.now()
        for i in range(7):
            day = now + timedelta(days=i)
            if day.weekday() in lesson_days:
                lesson_time = day.replace(hour=10, minute=0, second=0, microsecond=0)
                delta = (lesson_time - now).total_seconds() - 3600  # За 1 час
                if delta > 0:
                    await asyncio.sleep(delta)
                    async with aiosqlite.connect("database.db") as db:
                        async with db.execute("SELECT id FROM users") as cursor:
                            users = await cursor.fetchall()
                            for user in users:
                                try:
                                    await bot.send_message(chat_id=user[0], text="⏰ Напоминание: урок через 1 час!")
                                except Exception as e:
                                    print(f"❌ Ошибка отправки пользователю {user[0]}: {e}")
                break
        await asyncio.sleep(3600)


async def main():
    asyncio.create_task(reminder_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

bot.polling(none_stop=True)

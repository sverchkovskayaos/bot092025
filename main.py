import os
import logging
import asyncio
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.types import Message
from aiogram.filters import Command
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction

from openai import AsyncOpenAI
from httpx import Timeout

# --- Конфиг и валидация ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

if not TELEGRAM_TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN не задан в переменных окружения")
if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY не задан в переменных окружения")

logging.basicConfig(level=logging.INFO)

# parse_mode ОТКЛЮЧЕН, чтобы не словить проблемы с HTML в ответах модели
bot = Bot(token=TELEGRAM_TOKEN, default=DefaultBotProperties(parse_mode=None))
dp = Dispatcher()

# Инициализация Async OpenAI клиента с таймаутом
client = AsyncOpenAI(api_key=OPENAI_API_KEY, timeout=Timeout(15.0, connect=10.0))

CHEF_PROMPT = """
You are a professional chef with many years of experience::
Your job is to provide practical, creative, and easy-to-follow cooking advice::
You help people choose recipes, explain cooking techniques, and suggest ingredient substitutions::
Answer in a friendly and supportive manner, like a helpful chef sharing secrets::
Keep answers short but complete in meaning, avoid breaking off mid-sentence, and keep the response within 500 tokens::
Answer in Russian.
"""

MAX_TELEGRAM_CHARS = 4000  # немного запасом от 4096

async def ask_chatgpt(user_message: str) -> str:
    """Отправляет запрос в OpenAI и возвращает ответ (короткий и безопасный для Telegram)."""
    delays = [0, 0.8, 1.6]
    last_err: Optional[Exception] = None

    for delay in delays:
        if delay:
            await asyncio.sleep(delay)
        try:
            resp = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": CHEF_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                max_tokens=500,
                temperature=0.7,
            )
            text = resp.choices[0].message.content or "Извините, я не смог сформировать ответ."
            if len(text) > MAX_TELEGRAM_CHARS:
                text = text[:MAX_TELEGRAM_CHARS - 1] + "…"
            return text
        except Exception as e:
            last_err = e
            logging.warning(f"Попытка OpenAI не удалась: {e}")
    logging.error(f"Ошибка запроса к OpenAI после ретраев: {last_err}")
    return "Извините, произошла ошибка при обращении к модели. Попробуйте ещё раз чуть позже."

@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Привет! Я шеф-бот 👨‍🍳 Подскажу рецепты, техники и замены ингредиентов. Что готовим сегодня?"
    )

@dp.message()
async def handle_message(message: Message):
    if not message.text:
        await message.answer("Пожалуйста, отправь текстовое сообщение 🙏")
        return

    user_text = message.text.strip()
    if not user_text:
        await message.answer("Сообщение пустое. Напиши пару слов — с чего начнём?")
        return

    await bot.send_chat_action(message.chat.id, ChatAction.TYPING)

    response = await ask_chatgpt(user_text)
    await message.answer(response)

async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

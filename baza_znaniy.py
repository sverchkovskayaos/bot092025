import json
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    ContextTypes,
    filters,
)

# 🔐 ВСТАВЬ СВОЙ TELEGRAM ТОКЕН
TELEGRAM_TOKEN = "Токен вашего бота"

# 📥 Загрузка базы знаний из JSON
def load_faq(path="faq_getcourse.json"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"Файл базы знаний {path} не найден.")
        return []

faq = load_faq()

# 🔍 Поиск по ключевым словам в вопросах
def keyword_search(user_input: str):
    user_input_lower = user_input.strip().lower()

    # 1. Точное совпадение
    for item in faq:
        if item["question"].strip().lower() == user_input_lower:
            return item["answer"]

    # 2. Частичное совпадение по ключевым словам
    for item in faq:
        if any(word in item["question"].lower() for word in user_input_lower.split()):
            return item["answer"]

    return "Извините, я не нашёл подходящего ответа."

# 🤖 Обработчик сообщений от пользователя
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_question = update.message.text
    answer = keyword_search(user_question)
    await update.message.reply_text(answer)

# 🚀 Запуск Telegram-бота
def main():
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    print("Бот работает корректно")
    app.run_polling()

if __name__ == "__main__":
    main()


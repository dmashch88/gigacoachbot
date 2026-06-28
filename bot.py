import os
from dotenv import load_dotenv
import sqlite3
import datetime
import schedule
import time
import asyncio
from telegram import Update, ForceReply
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes, CallbackContext
import ollama

load_dotenv()
TOKEN = os.getenv('BOT_TOKEN')
DB_NAME = os.getenv('DATABASE_NAME')

# --- База данных ---
def init_db():
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    # Таблица пользователей
    c.execute("""CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                timezone TEXT,
                goal_text TEXT,
                goal_date TEXT,
                streak_days INTEGER DEFAULT 0,
                repetitions_total INTEGER DEFAULT 0,
                last_morning TIMESTAMP,
                last_evening TIMESTAMP
            )""")
    # Таблица истории сообщений
    c.execute("""CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                message_time TIMESTAMP,
                is_morning BOOLEAN,
                matched BOOLEAN,
                FOREIGN KEY(user_id) REFERENCES users(user_id)
            )""")
    conn.commit()
    conn.close()

# --- Функции Ollama ---
async def ask_ollama(prompt: str) -> str:
    response = await asyncio.to_thread(ollama.generate, model="llama3", prompt=prompt)
    return response.response

# --- Утилиты ---
def get_user_state(user_id: int):
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    return {
        'user_id': row[0],
        'timezone': row[1],
        'goal_text': row[2],
        'goal_date': row[3],
        'streak_days': row[4],
        'repetitions_total': row[5]
    }

def save_history(user_id: int, is_morning: bool, matched: bool):
    now_utc = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("INSERT INTO history (user_id, message_time, is_morning, matched) VALUES (?, ?, ?, ?)",
              (user_id, now_utc, is_morning, matched))
    conn.commit()
    conn.close()

# --- Хендлеры команд ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_html(
        rf"Здравствуйте, {user.mention_html()}!",
        reply_markup=ForceReply(selective=True),
    )
    await update.message.reply_text(
        "Классно, что ты решил добиться своей цели. Как говорят известные авторы Брайан Трейси или Наполеон Хилл - нужно четко сформулировать осязаемую цель.\n\n"
        "Напиши свою главную цель прямо сейчас."
    )
    # Создаем запись о пользователе, если ее нет
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user.id,))
    conn.commit()
    conn.close()

async def handle_goal_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("UPDATE users SET goal_text = ? WHERE user_id = ?", (text, user_id))
    conn.commit()
    conn.close()
    await update.message.reply_text("Отлично! Теперь давай определимся со сроком. До какого числа ты хочешь достичь этой цели? (Например: 31.12.2026)")

async def handle_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    date_str = update.message.text
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("UPDATE users SET goal_date = ? WHERE user_id = ?", (date_str, user_id))
    conn.commit()
    conn.close()
    await update.message.reply_text("Срок зафиксирован. Осталось настроить время. Напиши свой часовой пояс в формате '+3' (для Москвы) или '-5'.")

async def handle_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    tz_input = update.message.text
    # Простая валидация
    if len(tz_input) == 2 and tz_input[0] in ['+', '-'] and tz_input[1].isdigit():
        tz = tz_input
    elif len(tz_input) == 3 and tz_input[0] in ['+', '-'] and tz_input[1:].isdigit():
        tz = tz_input
    else:
        await update.message.reply_text("Неверный формат. Попробуй еще раз, например '+3'.")
        return

    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("UPDATE users SET timezone = ? WHERE user_id = ?", (tz, user_id))
    conn.commit()
    conn.close()

    # Показываем текущее время пользователя
    utc_now = datetime.datetime.utcnow()
    offset_hours = int(tz)
    user_time = utc_now + datetime.timedelta(hours=offset_hours)
    await update.message.reply_text(f"Часовой пояс установлен на {tz} (UTC).\nТекущее время у тебя: {user_time.strftime('%H:%M')}.\n\nЯ буду ждать твоего первого сообщения утром!")

# ... Остальные хендлеры (/help, /stats, /reset) будут добавлены аналогично ...

# --- Фоновые задачи (Job Queue) ---
def check_time_for_all_users(application: Application):
    """Проверяет время для всех активных пользователей"""
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    now_utc = datetime.datetime.utcnow()

    # Проверяем утреннее окно (06:00 - 09:00)
    if 6 <= now_utc.hour < 9:
        for user_row in c.execute("SELECT user_id, timezone, goal_text FROM users"):
            user_id, tz, goal_text = user_row
            offset = int(tz)
            local_hour = (now_utc + datetime.timedelta(hours=offset)).hour
            # Отправляем сообщение только если пользователь еще не писал сегодня утром
            c.execute("SELECT message_time FROM history WHERE user_id=? AND is_morning=1 ORDER BY message_time DESC LIMIT 1", (user_id,))
            last_msg = c.fetchone()
            last_morning_today = False
            if last_msg:
                last_dt = datetime.datetime.strptime(last_msg[0], '%Y-%m-%d %H:%M:%S')
                last_morning_today = last_dt.date() == now_utc.date()

            if not last_morning_today:
                # Здесь логика отправки сообщения через application.bot.send_message
                # Для простоты примера просто печатаем
                print(f"Утро для пользователя {user_id}. Ожидаю цель.")
                # В реальном боте здесь будет send_message с просьбой повторить цель

    # Аналогично для вечернего окна (21:00 - 24:00)
    if 21 <= now_utc.hour or now_utc.hour < 1:
        # Логика вечерней проверки
        pass

    conn.close()

# --- Главная функция ---
def main():
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    # Ручные хендлеры
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_goal_text)) # Первый ответ на цель
    # Нужно добавить контекст или FSM для правильной последовательности шагов...

    # Запускаем бота
    # Вместо polling лучше использовать JobQueue для фоновых задач
    job_queue = app.job_queue
    job_queue.run_repeating(check_time_for_all_users, interval=60, first=0) # Проверка каждую минуту

    print("Бот запущен...")
    app.run_polling()

if __name__ == '__main__':
    main()
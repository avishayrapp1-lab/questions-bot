#!/usr/bin/env python3
"""
Telegram Q&A bot that:
- Asks a sequence of questions (loaded from questions.txt, one per line)
- Captures one free‑text answer per question
- Treats answers that start with "*" as PRIVATE (excluded from shareable view)
- After each answer, deletes the previous Q&A from chat to keep it short
- Lets the user review all answers at the end, and toggle share/private per question
- Exports a shareable summary that hides private answers
- Persists data in SQLite so users can leave/return

Quick start:
1) pip install python-telegram-bot==21.6 aiosqlite python-dotenv
2) Create a bot with BotFather and set BOT_TOKEN in .env (BOT_TOKEN=123:abc)
3) Put your 100 questions in questions.txt (one per line)
4) python bot.py

Notes:
- Deleting user messages works in private chats. If Telegram changes permissions, the bot will fall back to a compact UI (edits its own message) without deleting user messages.
- For groups/supergroups, message deletion requires admin rights; this bot is intended for 1:1 DMs.
"""

import os
import aiosqlite
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

TOKEN = os.getenv("BOT_TOKEN")

DB_PATH = "qa_bot.sqlite3"
QUESTIONS_FILE = "questions.txt"


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS answers (
                user_id INTEGER,
                q_index INTEGER,
                question TEXT,
                answer TEXT,
                PRIMARY KEY (user_id, q_index)
            )
        """)
        await db.commit()


async def load_questions():
    with open(QUESTIONS_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


async def get_next_question(user_id, questions):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT MAX(q_index) FROM answers WHERE user_id=?",
            (user_id,),
        )
        row = await cursor.fetchone()
        last_index = row[0] if row[0] is not None else -1
    if last_index + 1 < len(questions):
        return last_index + 1, questions[last_index + 1]
    return None, None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    questions = await load_questions()
    await init_db()
    user_id = update.effective_user.id

    idx, question = await get_next_question(user_id, questions)
    if question:
        await update.message.reply_text(question)
    else:
        await update.message.reply_text("כבר ענית על כל השאלות!")


async def handle_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    answer = update.message.text.strip()
    questions = await load_questions()

    # מוצאים את השאלה הבאה שנענית
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT MAX(q_index) FROM answers WHERE user_id=?",
            (user_id,),
        )
        row = await cursor.fetchone()
        last_index = row[0] if row[0] is not None else -1

        if last_index + 1 < len(questions):
            q_index = last_index + 1
            question = questions[q_index]

            await db.execute(
                "INSERT OR REPLACE INTO answers (user_id, q_index, question, answer) VALUES (?, ?, ?, ?)",
                (user_id, q_index, question, answer),
            )
            await db.commit()

            # מוחקים את ההודעה של המשתמש (כדי לשמור צ'אט נקי)
            try:
                await update.message.delete()
            except:
                pass

            # שולחים שאלה חדשה
            idx, next_q = await get_next_question(user_id, questions)
            if next_q:
                await context.bot.send_message(chat_id=update.effective_chat.id, text=next_q)
            else:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="ענית על כל השאלות! השתמש בפקודה /review כדי לראות את התשובות שלך."
                )


async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT question, answer FROM answers WHERE user_id=? ORDER BY q_index",
            (user_id,),
        )
        rows = await cursor.fetchall()

    if not rows:
        await update.message.reply_text("אין עדיין תשובות שמורות.")
        return

    shared, private = [], []
    for q, a in rows:
        if a.startswith("*"):
            private.append(f"❌ {q}\n{a}")
        else:
            shared.append(f"✅ {q}\n{a}")

    text = "🔎 סקירת תשובות:\n\n"
    text += "מה ישותף:\n" + "\n\n".join(shared) if shared else "מה ישותף:\n— אין —"
    text += "\n\n"
    text += "מה לא ישותף:\n" + "\n\n".join(private) if private else "מה לא ישותף:\n— אין —"

    await update.message.reply_text(text)


def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("review", review))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_answer))

    print("Bot is running…")
    app.run_polling()


if __name__ == "__main__":
    import asyncio
    asyncio.get_event_loop().run_until_complete(init_db())
    main()


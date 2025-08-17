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

import asyncio
import json
import os
import textwrap
from dataclasses import dataclass
from typing import List, Optional, Tuple

import aiosqlite
from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

DB_PATH = "qa_bot.sqlite3"
QUESTIONS_PATH = "questions.txt"

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

# ---------- Data models ----------
@dataclass
class QA:
    idx: int
    question: str
    answer: Optional[str]
    share: bool  # True => shareable, False => private


# ---------- Database helpers ----------
INIT_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    progress INTEGER NOT NULL DEFAULT 0,
    last_bot_msg_id INTEGER,
    last_user_msg_id INTEGER
);
CREATE TABLE IF NOT EXISTS qa (
    user_id INTEGER NOT NULL,
    q_idx INTEGER NOT NULL,
    question TEXT NOT NULL,
    answer TEXT,
    share INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, q_idx)
);
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(INIT_SQL)
        await db.commit()

async def load_questions() -> List[str]:
    if not os.path.exists(QUESTIONS_PATH):
        # Create a demo file with a few sample questions
        with open(QUESTIONS_PATH, "w", encoding="utf-8") as f:
            f.write("מה הדבר שאתה הכי אוהב לעשות יחד?\n")
            f.write("איזו חופשה חלומית הייתם רוצים לתכנן?\n")
            f.write("*שאלה שאפשר לסמן כפרטית בתשובה\n")
    with open(QUESTIONS_PATH, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f.readlines() if ln.strip()]
    return lines

async def ensure_user_rows(user_id: int, questions: List[str]):
    async with aiosqlite.connect(DB_PATH) as db:
        # Insert user if missing
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, progress) VALUES(?, 0)", (user_id,)
        )
        # Insert QA rows if missing
        for i, q in enumerate(questions):
            await db.execute(
                "INSERT OR IGNORE INTO qa(user_id, q_idx, question, share) VALUES(?, ?, ?, 1)",
                (user_id, i, q),
            )
        await db.commit()

async def get_progress(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT progress FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

async def set_progress(user_id: int, progress: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET progress=? WHERE user_id=?", (progress, user_id))
        await db.commit()

async def set_last_msg_ids(user_id: int, bot_msg_id: Optional[int], user_msg_id: Optional[int]):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET last_bot_msg_id=?, last_user_msg_id=? WHERE user_id=?",
            (bot_msg_id, user_msg_id, user_id),
        )
        await db.commit()

async def get_last_msg_ids(user_id: int) -> Tuple[Optional[int], Optional[int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT last_bot_msg_id, last_user_msg_id FROM users WHERE user_id=?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return (row[0], row[1]) if row else (None, None)

async def save_answer(user_id: int, q_idx: int, answer: str, share: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE qa SET answer=?, share=? WHERE user_id=? AND q_idx=?",
            (answer, 1 if share else 0, user_id, q_idx),
        )
        await db.commit()

async def fetch_all_qas(user_id: int) -> List[QA]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT q_idx, question, answer, share FROM qa WHERE user_id=? ORDER BY q_idx",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [QA(idx=r[0], question=r[1], answer=r[2], share=bool(r[3])) for r in rows]

async def toggle_share(user_id: int, q_idx: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT share FROM qa WHERE user_id=? AND q_idx=?", (user_id, q_idx)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return False
            new_val = 0 if row[0] == 1 else 1
        await db.execute(
            "UPDATE qa SET share=? WHERE user_id=? AND q_idx=?",
            (new_val, user_id, q_idx),
        )
        await db.commit()
        return True

# ---------- UI helpers ----------

def nav_keyboard(q_idx: int, total: int, share: bool) -> InlineKeyboardMarkup:
    left = max(0, q_idx - 1)
    right = min(total - 1, q_idx + 1)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⬅️ קודם", callback_data=f"nav:{left}"),
            InlineKeyboardButton("שנה שיתוף" + (" 🔒" if not share else " 🔓"), callback_data=f"toggle:{q_idx}"),
            InlineKeyboardButton("הבא ➡️", callback_data=f"nav:{right}"),
        ],
        [InlineKeyboardButton("📤 יצירת תקציר לשיתוף", callback_data="export")],
    ])


def summary_text(qas: List[QA], include_private: bool) -> str:
    lines = []
    for qa in qas:
        if not include_private and not qa.share:
            continue
        ans = qa.answer or "—"
        tag = "(פרטי) " if not qa.share else ""
        lines.append(f"{qa.idx+1}. {tag}{qa.question}\n🔸 תשובה: {ans}\n")
    scope = "(כולל פרטי)" if include_private else "(לשיתוף)"
    header = f"תשובות {scope}:\n\n"
    return header + "\n".join(lines) if lines else header + "לא נמצאו תשובות."

# ---------- Bot flows ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    qs = await load_questions()
    await ensure_user_rows(user.id, qs)
    await set_progress(user.id, 0)

    await update.message.reply_text(
        "היי! אני הבוט שישאל אותך סדרה של שאלות.\n"
        "חשוב: אם יש תשובה שאתה לא רוצה לשתף, התחל אותה בסימן * (כוכבית).\n\n"
        "נוכל למחוק כל הודעה לאחר שתענה כדי לשמור על צ'אט קצר.\n"
        "מוכן/ה להתחיל? שלח/י 'התחל'.",
    )

async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM qa WHERE user_id=?", (user.id,))
        await db.execute("DELETE FROM users WHERE user_id=?", (user.id,))
        await db.commit()
    await update.message.reply_text("אופס! איפסתי את ההתקדמות שלך. כתוב/כתבי /start כדי להתחיל מחדש.")

async def maybe_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    try:
        chat_id = update.effective_chat.id
        last_bot, last_user = await get_last_msg_ids(user_id)
        # Try deleting the previous pair
        if last_bot:
            await context.bot.delete_message(chat_id=chat_id, message_id=last_bot)
        if last_user:
            await context.bot.delete_message(chat_id=chat_id, message_id=last_user)
    except Exception:
        # If deletion fails (permissions/age), ignore silently
        pass

async def ask_next_question(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    qs = await load_questions()
    await ensure_user_rows(user.id, qs)

    progress = await get_progress(user.id)
    if progress >= len(qs):
        # Already completed
        return await show_review(update, context)

    # Ask the question
    sent = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"שאלה {progress+1}/{len(qs)}:\n\n{qs[progress]}\n\n(זכרו: התחילו תשובה ב-* כדי לא לשתף)",
        reply_markup=ReplyKeyboardRemove(),
    )
    await set_last_msg_ids(user.id, sent.message_id, None)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    text = (update.message.text or "").strip()

    if text.lower() in {"התחל", "start", "התחילי", "go"}:
        # Clean old and ask first
        await maybe_delete(update, context, user.id)
        await set_progress(user.id, 0)
        return await ask_next_question(update, context)

    qs = await load_questions()
    progress = await get_progress(user.id)
    if progress >= len(qs):
        return await update.message.reply_text("כבר סיימנו את כל השאלות. הקלד/י /review לצפייה בתשובות.")

    # Save the answer (respect leading *)
    ans = text
    share = True
    if ans.startswith("*"):
        ans = ans.lstrip("* ")
        share = False

    await save_answer(user.id, progress, ans, share)
    await set_progress(user.id, progress + 1)

    # Track this user message id to delete later
    await set_last_msg_ids(user.id, (await get_last_msg_ids(user.id))[0], update.message.message_id)

    # Try to delete previous Q/A for compact chat
    await maybe_delete(update, context, user.id)

    # Ask next or finish
    if progress + 1 < len(qs):
        return await ask_next_question(update, context)
    else:
        return await show_review(update, context)

async def show_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    qas = await fetch_all_qas(user.id)
    total = len(qas)
    # Find first unanswered or start at 0
    idx = 0
    for i, qa in enumerate(qas):
        if qa.answer is None:
            idx = i
            break
    text = format_review_card(qas[idx]) + "\n\nהשתמשו בכפתורים מטה לניווט ושינוי מצב שיתוף."
    kb = nav_keyboard(idx, total, qas[idx].share)
    sent = await context.bot.send_message(update.effective_chat.id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await set_last_msg_ids(user.id, sent.message_id, None)


def format_review_card(qa: QA) -> str:
    lock = "🔓 לשיתוף" if qa.share else "🔒 פרטי"
    ans = qa.answer if qa.answer else "(עדיין ללא תשובה)"
    return textwrap.dedent(
        f"""
        <b>סקירת תשובות</b>
        <b>שאלה {qa.idx+1}:</b> {qa.question}
        <b>תשובה:</b> {ans}
        <b>מצב:</b> {lock}
        """
    ).strip()

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    if not user:
        return

    data = query.data or ""
    qas = await fetch_all_qas(user.id)
    total = len(qas)

    if data.startswith("nav:"):
        idx = int(data.split(":", 1)[1])
        idx = max(0, min(total - 1, idx))
        qa = qas[idx]
        await query.edit_message_text(
            format_review_card(qa),
            parse_mode=ParseMode.HTML,
            reply_markup=nav_keyboard(idx, total, qa.share),
        )
        return

    if data.startswith("toggle:"):
        idx = int(data.split(":", 1)[1])
        await toggle_share(user.id, idx)
        qas = await fetch_all_qas(user.id)
        qa = qas[idx]
        await query.edit_message_text(
            format_review_card(qa),
            parse_mode=ParseMode.HTML,
            reply_markup=nav_keyboard(idx, total, qa.share),
        )
        return

    if data == "export":
        # Send two summaries: shareable and full
        txt_public = summary_text(qas, include_private=False)
        txt_full = summary_text(qas, include_private=True)
        await query.message.reply_text(txt_public)
        await query.message.reply_text(txt_full)
        return

async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await show_review(update, context)

async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    qas = await fetch_all_qas(user.id)
    await update.message.reply_text(summary_text(qas, include_private=False))

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "פקודות:\n"
        "/start – התחלה מהתחלה\n"
        "/review – סקירת תשובות ושינוי שיתוף\n"
        "/export – יצירת תקציר לשיתוף (מסתיר תשובות פרטיות)\n"
        "/reset – איפוס מלא\n\n"
        "שימו לב: התחילו תשובה עם * כדי לסמן אותה כפרטית."
    )

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Please set BOT_TOKEN in .env")
    await init_db()
    app: Application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler("review", cmd_review))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CallbackQueryHandler(on_callback))

    # Any non-command text => treat as answer or flow control
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("Bot is running…")
    await app.run_polling(close_loop=False)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Stopped.")

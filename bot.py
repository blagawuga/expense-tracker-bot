"""
HDFC Expense Tracker Telegram Bot
──────────────────────────────────
Parses forwarded HDFC Bank email alerts (UPI, Debit Card, Credit Card),
stores transactions in SQLite, and provides dashboarding commands.

Setup:
  1. Create a bot via @BotFather on Telegram → get your BOT_TOKEN
  2. Set up email forwarding (see README.md)
  3. pip install python-telegram-bot matplotlib pandas
  4. python bot.py
"""

import os
import sqlite3
import logging
from datetime import datetime, timedelta
from io import BytesIO
from functools import wraps

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import pandas as pd

from telegram import Update
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters
)

import reports
from db import DB_PATH, init_db, txn_fingerprint, fingerprint_exists, insert_transaction
from hdfc_parser import parse_hdfc_email
from reports import md

# ──────────────────────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────────────────────
BOT_TOKEN   = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
ALLOWED_UID = int(os.environ.get("CHAT_ID", "0"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# AUTH
# ──────────────────────────────────────────────────────────────

def restricted(func):
    @wraps(func)
    async def wrapper(update, context, *args, **kwargs):
        if update.effective_user.id != ALLOWED_UID:
            logger.warning(f"Blocked unauthorised user {update.effective_user.id}")
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


async def _send_long(update, text: str, parse_mode="Markdown", limit=4096):
    """Split text on newlines and send in ≤limit char chunks."""
    lines = text.split("\n")
    chunk = ""
    for line in lines:
        candidate = chunk + ("\n" if chunk else "") + line
        if len(candidate) > limit:
            await update.message.reply_text(chunk, parse_mode=parse_mode)
            chunk = line
        else:
            chunk = candidate
    if chunk:
        await update.message.reply_text(chunk, parse_mode=parse_mode)


# ──────────────────────────────────────────────────────────────
# CHART HELPERS
# ──────────────────────────────────────────────────────────────

CHART_COLORS = [
    "#6C5CE7", "#00B894", "#FD79A8", "#FDCB6E",
    "#0984E3", "#E17055", "#00CEC9", "#D63031",
    "#A29BFE", "#55EFC4", "#FAB1A0", "#74B9FF",
]

def _styled_fig(figsize=(8, 5)):
    fig, ax = plt.subplots(figsize=figsize, facecolor="#1a1a2e")
    ax.set_facecolor("#16213e")
    ax.tick_params(colors="#e0e0e0", labelsize=9)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#333")
    ax.spines["bottom"].set_color("#333")
    ax.xaxis.label.set_color("#e0e0e0")
    ax.yaxis.label.set_color("#e0e0e0")
    ax.title.set_color("#ffffff")
    return fig, ax

def _fig_to_bytes(fig) -> BytesIO:
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight",
                facecolor=fig.get_facecolor(), edgecolor="none")
    plt.close(fig)
    buf.seek(0)
    return buf


# ──────────────────────────────────────────────────────────────
# BOT HANDLERS
# ──────────────────────────────────────────────────────────────

@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💰 *HDFC Expense Tracker Bot*\n\n"
        "Forward your HDFC Bank email alerts here and I'll track everything!\n\n"
        "*Commands:*\n"
        "/summary — This month's overview\n"
        "/monthly — Month-by-month breakdown\n"
        "/category — Spending by category\n"
        "/daily — Daily spending chart (last 30 days)\n"
        "/recent — Last 10 transactions\n"
        "/search `keyword` — Search transactions\n"
        "/drilldown `category` — Pareto breakdown of a category\n"
        "/addrule `keyword` `Category` — Auto-categorize\n"
        "/export — Download CSV\n"
        "/help — Show this message",
        parse_mode="Markdown"
    )


@restricted
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


@restricted
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Parse forwarded HDFC email alerts."""
    text = update.message.text or ""
    if not text.strip():
        return

    result = parse_hdfc_email(text)
    if not result:
        await update.message.reply_text(
            "🤔 Couldn't parse that as an HDFC alert.\n"
            "Try forwarding the *full email text* from HDFC Bank.",
            parse_mode="Markdown"
        )
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    fingerprint = txn_fingerprint(text)
    if fingerprint_exists(c, fingerprint):
        conn.close()
        await update.message.reply_text(
            "⚠️ *Duplicate detected* — this transaction is already recorded.",
            parse_mode="Markdown"
        )
        return

    category = insert_transaction(c, update.effective_user.id, result, fingerprint)
    txn_id = c.lastrowid
    conn.commit()
    conn.close()

    emoji = {"UPI": "📱", "DEBIT": "💳", "CREDIT": "💳"}.get(result["txn_type"], "💸")
    card_info = f" (xx{result['card_last4']})" if result["card_last4"] else ""

    await update.message.reply_text(
        f"✅ *Transaction #{txn_id} recorded*\n\n"
        f"{emoji} *Type:* {result['txn_type']}{card_info}\n"
        f"💵 *Amount:* ₹{result['amount']:,.2f}\n"
        f"🏪 *Merchant:* {result['merchant'] or 'Unknown'}\n"
        f"🏷 *Category:* {category}\n"
        f"📅 *Date:* {result['txn_date']}",
        parse_mode="Markdown"
    )


@restricted
async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    parsed = reports.resolve_date_range(context.args, datetime.now())
    if parsed is None:
        await update.message.reply_text(
            "Usage: /summary [from] [to]\n"
            "  /summary                        — this month\n"
            "  /summary today\n"
            "  /summary yesterday\n"
            "  /summary week                   — last 7 days\n"
            "  /summary month\n"
            "  /summary year\n"
            "  /summary 2025-01-01             — from date to today\n"
            "  /summary 2025-01-01 2025-03-31  — custom range"
        )
        return
    date_from, date_to, label = parsed

    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT * FROM transactions WHERE user_id = ? AND txn_date >= ? AND txn_date <= ? ORDER BY amount DESC",
        conn, params=(user_id, date_from, date_to)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text(f"No transactions found for {label}.")
        return

    df = reports.fill_unknown(df)
    await _send_long(update, reports.overview_message(df, label))
    await _send_long(update, reports.top_transactions_message(df, label))
    for message in reports.mode_messages(df):
        await _send_long(update, message)


@restricted
async def cmd_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)
    now = datetime.now()
    month_start = now.strftime("%Y-%m-01")

    df = pd.read_sql_query(
        "SELECT category, SUM(amount) as total FROM transactions "
        "WHERE user_id = ? AND txn_date >= ? GROUP BY category ORDER BY total DESC",
        conn, params=(user_id, month_start)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text("No transactions this month.")
        return

    # Pie chart
    fig, ax = _styled_fig(figsize=(7, 7))
    colors = CHART_COLORS[:len(df)]
    _, _, autotexts = ax.pie(
        df["total"], labels=df["category"], autopct="%1.0f%%",
        colors=colors, textprops={"color": "#e0e0e0", "fontsize": 10},
        pctdistance=0.8, startangle=140
    )
    for t in autotexts:
        t.set_fontsize(9)
        t.set_color("#ffffff")
    ax.set_title(f"Spending by Category — {now.strftime('%B %Y')}", fontsize=14, pad=20)

    buf = _fig_to_bytes(fig)
    await update.message.reply_photo(photo=buf, caption="🏷 Category breakdown for this month")


@restricted
async def cmd_daily(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)
    cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")

    df = pd.read_sql_query(
        "SELECT txn_date, SUM(amount) as total FROM transactions "
        "WHERE user_id = ? AND txn_date >= ? GROUP BY txn_date ORDER BY txn_date",
        conn, params=(user_id, cutoff)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text("No transactions in the last 30 days.")
        return

    df["txn_date"] = pd.to_datetime(df["txn_date"])
    fig, ax = _styled_fig()
    ax.bar(df["txn_date"], df["total"], color="#6C5CE7", width=0.8, edgecolor="#1a1a2e")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(interval=1))
    plt.xticks(rotation=45)
    ax.set_ylabel("Amount (₹)")
    ax.set_title("Daily Spending — Last 30 Days", fontsize=13, pad=15)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"₹{x:,.0f}"))

    buf = _fig_to_bytes(fig)
    await update.message.reply_photo(photo=buf, caption="📅 Daily spending over the last 30 days")


@restricted
async def cmd_monthly(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)

    df = pd.read_sql_query(
        "SELECT substr(txn_date,1,7) as month, txn_type, SUM(amount) as total "
        "FROM transactions WHERE user_id = ? GROUP BY month, txn_type ORDER BY month",
        conn, params=(user_id,)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text("No transactions found.")
        return

    pivot = df.pivot_table(index="month", columns="txn_type", values="total", fill_value=0)
    fig, ax = _styled_fig()

    x = range(len(pivot))
    bottom = [0] * len(pivot)
    color_map = {"UPI": "#6C5CE7", "DEBIT": "#00B894", "CREDIT": "#FD79A8"}

    for col in pivot.columns:
        color = color_map.get(col, "#FDCB6E")
        ax.bar(x, pivot[col], bottom=bottom, label=col, color=color, edgecolor="#1a1a2e")
        bottom = [b + v for b, v in zip(bottom, pivot[col])]

    ax.set_xticks(x)
    ax.set_xticklabels(pivot.index, rotation=45)
    ax.set_ylabel("Amount (₹)")
    ax.set_title("Monthly Spending by Type", fontsize=13, pad=15)
    ax.legend(facecolor="#16213e", edgecolor="#333", labelcolor="#e0e0e0")
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"₹{x:,.0f}"))

    buf = _fig_to_bytes(fig)
    await update.message.reply_photo(photo=buf, caption="📊 Monthly spending breakdown")


@restricted
async def cmd_recent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, amount, txn_type, merchant, category, txn_date "
        "FROM transactions WHERE user_id = ? ORDER BY txn_date DESC, id DESC LIMIT 10",
        (user_id,)
    )
    rows = c.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("No transactions yet. Forward an HDFC email to start!")
        return

    lines = ["📋 *Last 10 Transactions*\n"]
    for r in rows:
        tid, amt, ttype, merchant, cat, tdate = r
        emoji = {"UPI": "📱", "DEBIT": "💳", "CREDIT": "💳"}.get(ttype, "💸")
        lines.append(f"{emoji} `#{tid}` ₹{amt:,.2f} — {md(merchant or 'Unknown')} [{md(cat)}] _{tdate}_")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@restricted
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /search `keyword`", parse_mode="Markdown")
        return

    keyword = " ".join(context.args)
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, amount, txn_type, merchant, category, txn_date "
        "FROM transactions WHERE user_id = ? AND (merchant LIKE ? OR category LIKE ?) "
        "ORDER BY txn_date DESC LIMIT 15",
        (user_id, f"%{keyword}%", f"%{keyword}%")
    )
    rows = c.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text(f"No transactions matching '{keyword}'.")
        return

    total = sum(r[1] for r in rows)
    lines = [f"🔍 *Search: '{md(keyword)}'* — {len(rows)} results, ₹{total:,.2f} total\n"]
    for r in rows:
        tid, amt, ttype, merchant, cat, tdate = r
        lines.append(f"  `#{tid}` ₹{amt:,.2f} — {md(merchant or 'Unknown')} [{md(cat)}] _{tdate}_")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@restricted
async def cmd_addrule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /addrule `keyword` `Category Name`\n"
            "Example: /addrule starbucks Food & Dining",
            parse_mode="Markdown"
        )
        return

    keyword = context.args[0]
    category = " ".join(context.args[1:])
    user_id = update.effective_user.id

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO category_rules (user_id, keyword, category) VALUES (?, ?, ?)",
        (user_id, keyword, category)
    )
    # Update existing uncategorized transactions
    c.execute(
        "UPDATE transactions SET category = ? WHERE user_id = ? AND category = 'Uncategorized' AND merchant LIKE ?",
        (category, user_id, f"%{keyword}%")
    )
    updated = c.rowcount
    conn.commit()
    conn.close()

    msg = f"✅ Rule added: *{keyword}* → *{category}*"
    if updated:
        msg += f"\n🔄 Updated {updated} existing transaction(s)."
    await update.message.reply_text(msg, parse_mode="Markdown")


@restricted
async def cmd_drilldown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /drilldown <category> [from] [to]

    Pareto breakdown of a category: which merchants are responsible
    for the bulk of spend, and every transaction within them.
    """
    user_id = update.effective_user.id

    if not context.args:
        await update.message.reply_text(
            "Usage: /drilldown <category> [from] [to]\n"
            "  /drilldown Uncategorized\n"
            "  /drilldown Uncategorized week\n"
            "  /drilldown Uncategorized month\n"
            "  /drilldown Uncategorized year\n"
            "  /drilldown Uncategorized 2025-01-01\n"
            "  /drilldown Uncategorized 2025-01-01 2025-03-31"
        )
        return

    category, date_args = reports.split_category_and_dates(context.args)
    if not category:
        await update.message.reply_text("Please specify a category name.")
        return

    parsed = reports.resolve_date_range(date_args, datetime.now())
    if parsed is None:
        await update.message.reply_text("Invalid date. Use: today, yesterday, week, month, year, or YYYY-MM-DD.")
        return
    date_from, date_to, label_date = parsed

    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT * FROM transactions "
        "WHERE user_id = ? AND txn_date >= ? AND txn_date <= ? AND txn_type = 'DEBIT' "
        "AND category LIKE ? "
        "ORDER BY amount DESC",
        conn, params=(user_id, date_from, date_to, category)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text(f"No debit transactions in '{category}' for {label_date}.")
        return

    df = reports.fill_unknown(df)
    await _send_long(update, reports.pareto_message(df, category, label_date))
    for message in reports.merchant_messages(df):
        await _send_long(update, message)


@restricted
async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT txn_date, amount, txn_type, merchant, category, card_last4, ref_no "
        "FROM transactions WHERE user_id = ? ORDER BY txn_date DESC",
        conn, params=(user_id,)
    )
    conn.close()

    if df.empty:
        await update.message.reply_text("No transactions to export.")
        return

    buf = BytesIO()
    df.to_csv(buf, index=False)
    buf.seek(0)
    buf.name = f"hdfc_expenses_{datetime.now().strftime('%Y%m%d')}.csv"

    await update.message.reply_document(document=buf, caption="📎 Your expense data as CSV")


# ──────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────

def main():
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("monthly", cmd_monthly))
    app.add_handler(CommandHandler("category", cmd_category))
    app.add_handler(CommandHandler("daily", cmd_daily))
    app.add_handler(CommandHandler("recent", cmd_recent))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("addrule", cmd_addrule))
    app.add_handler(CommandHandler("drilldown", cmd_drilldown))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot started! Listening for messages...")
    app.run_polling()


if __name__ == "__main__":
    main()

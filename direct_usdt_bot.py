import asyncio

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
#!/usr/bin/env python3
"""
direct_usdt_bot.py — Telegram Instant USDT Exchange Bot (BEP20 <-> INR).

Stack:
- python-telegram-bot 21.6 (async, polling)
- SQLite (sqlite3) for settings and orders
- aiohttp health-check server for 24/7 free hosting (Render / Koyeb + UptimeRobot)

Run:
    export BOT_TOKEN="123456:ABC..."        # required
    export ADMIN_IDS="6514661620,111222333"  # optional, comma-separated
    python direct_usdt_bot.py
"""

from __future__ import annotations

import html
import io
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import qrcode
from aiohttp import web
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Configuration (environment variables with fallback defaults)
# ---------------------------------------------------------------------------

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")


def _parse_admin_ids(raw: Optional[str]) -> set[int]:
    default = {6514661620}
    if not raw:
        return default
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids or default


ADMIN_IDS: set[int] = _parse_admin_ids(os.getenv("ADMIN_IDS"))
ADMIN_UPI_ID: str = os.getenv("ADMIN_UPI_ID", "prajwal106@fam")
ADMIN_UPI_NAME: str = os.getenv("ADMIN_UPI_NAME", "escrow")
ADMIN_USDT_BEP20: str = os.getenv(
    "ADMIN_USDT_BEP20", "0xc335e66980bb4c06e73e1c454d197eacfdcf3f98"
)  # BNB Smart Chain (BEP20)
DEFAULT_BUY_RATE: float = float(os.getenv("DEFAULT_BUY_RATE", "98.00"))
DEFAULT_SELL_RATE: float = float(os.getenv("DEFAULT_SELL_RATE", "102.00"))  # UPI / CDM / IMPS payouts
MIN_USDT: float = float(os.getenv("MIN_USDT", "1.0"))  # no upper limit
PORT: int = int(os.getenv("PORT", "10000"))
DB_PATH: str = os.getenv("DB_PATH", "direct_usdt.db")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("direct_usdt_bot")

# ---------------------------------------------------------------------------
# Constants: menu, states, validation patterns
# ---------------------------------------------------------------------------

BTN_BUY = "🟢 Buy USDT"
BTN_SELL = "🔴 Sell USDT"
BTN_RATES = "📈 Live Rates"
BTN_ORDERS = "📜 My Orders"
MENU_BUTTONS = (BTN_BUY, BTN_SELL, BTN_RATES, BTN_ORDERS)

MAIN_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton(BTN_BUY), KeyboardButton(BTN_SELL)],
        [KeyboardButton(BTN_RATES), KeyboardButton(BTN_ORDERS)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

(
    BUY_AMOUNT,
    BUY_WALLET,
    BUY_PROOF,
    SELL_AMOUNT,
    SELL_DEST,
    SELL_PROOF,
) = range(6)

BEP20_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
UTR_RE = re.compile(r"^\d{12}$")
UPI_ID_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z][a-zA-Z0-9.\-]{1,64}$")

STATUS_PENDING = "PENDING_ADMIN"
STATUS_COMPLETED = "COMPLETED"
STATUS_REJECTED = "REJECTED"

ORDER_BUY = "BUY"
ORDER_SELL = "SELL"

MENU_TEXT_FILTER = filters.Text(list(MENU_BUTTONS))
FREE_TEXT = filters.TEXT & ~filters.COMMAND & ~MENU_TEXT_FILTER

# ---------------------------------------------------------------------------
# Database layer
# ---------------------------------------------------------------------------


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)  # autocommit
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def init_db() -> None:
    with closing(_connect()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id         TEXT PRIMARY KEY,
                user_id          INTEGER,
                username         TEXT,
                order_type       TEXT,
                usdt_amount      REAL,
                rate             REAL,
                inr_amount       REAL,
                user_destination TEXT,
                tx_proof         TEXT,
                status           TEXT,
                created_at       TIMESTAMP
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
        defaults = {
            "buy_rate": f"{DEFAULT_BUY_RATE:.2f}",
            "sell_rate": f"{DEFAULT_SELL_RATE:.2f}",
            "upi_id": ADMIN_UPI_ID,
            "upi_name": ADMIN_UPI_NAME,
            "bep20_wallet": ADMIN_USDT_BEP20,
        }
        conn.executemany(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            list(defaults.items()),
        )
    logger.info("Database ready at %s", os.path.abspath(DB_PATH))


def get_setting(key: str, default: str = "") -> str:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_settings(values: dict[str, str]) -> None:
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def get_rates() -> tuple[float, float]:
    buy = float(get_setting("buy_rate", f"{DEFAULT_BUY_RATE}"))
    sell = float(get_setting("sell_rate", f"{DEFAULT_SELL_RATE}"))
    return buy, sell


def get_payment_details() -> tuple[str, str, str]:
    return (
        get_setting("upi_id", ADMIN_UPI_ID),
        get_setting("upi_name", ADMIN_UPI_NAME),
        get_setting("bep20_wallet", ADMIN_USDT_BEP20),
    )


def generate_order_id(order_type: str) -> str:
    prefix = "B" if order_type == ORDER_BUY else "S"
    stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
    return f"{prefix}{stamp}{secrets.token_hex(2).upper()}"


def create_order(
    *,
    user_id: int,
    username: str,
    order_type: str,
    usdt_amount: float,
    rate: float,
    inr_amount: float,
    user_destination: str,
    tx_proof: str,
) -> str:
    with closing(_connect()) as conn:
        for _ in range(5):
            order_id = generate_order_id(order_type)
            try:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, user_id, username, order_type, usdt_amount, rate,
                        inr_amount, user_destination, tx_proof, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        user_id,
                        username,
                        order_type,
                        usdt_amount,
                        rate,
                        inr_amount,
                        user_destination,
                        tx_proof,
                        STATUS_PENDING,
                        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
                return order_id
            except sqlite3.IntegrityError:
                continue
    raise RuntimeError("Could not generate a unique order id")


def get_order(order_id: str) -> Optional[sqlite3.Row]:
    with closing(_connect()) as conn:
        return conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()


def transition_order(order_id: str, new_status: str) -> bool:
    """Atomically move an order out of PENDING_ADMIN. Returns False if already processed."""
    with closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE orders SET status = ? WHERE order_id = ? AND status = ?",
            (new_status, order_id, STATUS_PENDING),
        )
        return cur.rowcount == 1


def get_user_orders(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    with closing(_connect()) as conn:
        return conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()


def get_pending_orders() -> list[sqlite3.Row]:
    with closing(_connect()) as conn:
        return conn.execute(
            "SELECT * FROM orders WHERE status = ? ORDER BY created_at ASC, rowid ASC",
            (STATUS_PENDING,),
        ).fetchall()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def fmt_usdt(value: float) -> str:
    text = f"{value:,.6f}".rstrip("0").rstrip(".")
    return text or "0"


def fmt_inr(value: float) -> str:
    return f"₹{value:,.2f}"


def parse_amount(text: str) -> Optional[float]:
    cleaned = text.strip().replace(",", "").replace(" ", "")
    if cleaned.lower().endswith("usdt"):
        cleaned = cleaned[:-4]
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return round(value, 6)


def display_name(update: Update) -> str:
    user = update.effective_user
    if user is None:
        return "unknown"
    if user.username:
        return f"@{user.username}"
    return user.full_name or str(user.id)


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ADMIN_IDS)


def build_upi_qr(upi_id: str, upi_name: str, inr_amount: float) -> io.BytesIO:
    uri = (
        f"upi://pay?pa={quote(upi_id, safe='@.-_')}"
        f"&pn={quote(upi_name)}"
        f"&am={inr_amount:.2f}"
        f"&cu=INR"
    )
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(uri)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    buffer.name = "upi_qr.png"
    return buffer


def admin_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve & Mark Sent", callback_data=f"ord_ok:{order_id}"),
                InlineKeyboardButton("❌ Reject Order", callback_data=f"ord_no:{order_id}"),
            ]
        ]
    )


def order_summary_html(order: sqlite3.Row) -> str:
    proof = order["tx_proof"] or "-"
    if proof.startswith("PHOTO:"):
        proof_text = "📷 Screenshot (attached)"
    else:
        proof_text = f"<code>{esc(proof)}</code>"
    if order["order_type"] == ORDER_BUY:
        header = "🟢 <b>BUY order</b> (user pays INR → receives USDT BEP20)"
        dest_label = "User BEP20 wallet"
        proof_label = "UPI UTR / Ref"
    else:
        header = "🔴 <b>SELL order</b> (user sends USDT BEP20 → receives INR)"
        dest_label = "User payout (UPI / Bank)"
        proof_label = "BEP20 TxID"
    return (
        f"{header}\n\n"
        f"🆔 Order: <code>{esc(order['order_id'])}</code>\n"
        f"👤 User: {esc(order['username'])} (<code>{order['user_id']}</code>)\n"
        f"💵 USDT: <b>{fmt_usdt(order['usdt_amount'])}</b>\n"
        f"📊 Rate: {fmt_inr(order['rate'])}\n"
        f"💰 INR: <b>{fmt_inr(order['inr_amount'])}</b>\n"
        f"🎯 {dest_label}: <code>{esc(order['user_destination'])}</code>\n"
        f"🧾 {proof_label}: {proof_text}\n"
        f"⏱ Created (UTC): {esc(order['created_at'])}\n"
        f"📌 Status: <b>{esc(order['status'])}</b>"
    )


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, order_id: str) -> None:
    order = get_order(order_id)
    if order is None:
        return
    text = "🚨 <b>New order awaiting approval</b>\n\n" + order_summary_html(order)
    proof = order["tx_proof"] or ""
    for admin_id in ADMIN_IDS:
        try:
            if proof.startswith("PHOTO:"):
                await context.bot.send_photo(
                    chat_id=admin_id,
                    photo=proof.split(":", 1)[1],
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=admin_keyboard(order_id),
                )
            else:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=admin_keyboard(order_id),
                )
        except TelegramError as exc:
            logger.warning("Could not alert admin %s about %s: %s", admin_id, order_id, exc)


def extract_proof(update: Update, pattern: re.Pattern[str]) -> Optional[str]:
    """Return 'TEXT:<value>' style proof string, or None if invalid."""
    message = update.effective_message
    if message is None:
        return None
    if message.photo:
        return f"PHOTO:{message.photo[-1].file_id}"
    if message.document and (message.document.mime_type or "").startswith("image/"):
        return f"PHOTO:{message.document.file_id}"
    if message.text:
        value = message.text.strip().replace(" ", "")
        if pattern.match(value):
            return value
    return None


# ---------------------------------------------------------------------------
# General handlers
# ---------------------------------------------------------------------------


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    user = update.effective_user
    name = esc(user.first_name if user else "there")
    buy, sell = get_rates()
    await update.effective_message.reply_text(
        f"👋 Welcome, <b>{name}</b>!\n\n"
        "⚡ <b>Instant USDT Exchange</b> — BEP20 (BNB Smart Chain) ⇄ INR\n\n"
        f"🟢 Buy rate: <b>{fmt_inr(buy)}</b> / USDT\n"
        f"🔴 Sell rate: <b>{fmt_inr(sell)}</b> / USDT\n"
        f"📉 Minimum order: <b>{fmt_usdt(MIN_USDT)} USDT</b> · no maximum\n\n"
        "Choose an option below. Send /cancel at any time to stop an order.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    return ConversationHandler.END


async def live_rates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    buy, sell = get_rates()
    await update.effective_message.reply_text(
        "📈 <b>Live Rates</b>\n\n"
        f"🟢 <b>Buy USDT:</b> {fmt_inr(buy)} per USDT\n"
        "     You pay INR via UPI → receive USDT (BEP20)\n\n"
        f"🔴 <b>Sell USDT:</b> {fmt_inr(sell)} per USDT\n"
        "     You send USDT (BEP20) → receive INR via UPI / CDM / IMPS\n\n"
        f"📉 Minimum: {fmt_usdt(MIN_USDT)} USDT · no maximum",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    return ConversationHandler.END


async def my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    orders = get_user_orders(update.effective_user.id)
    if not orders:
        await update.effective_message.reply_text(
            "📜 You have no orders yet. Tap 🟢 Buy USDT or 🔴 Sell USDT to start.",
            reply_markup=MAIN_MENU,
        )
        return ConversationHandler.END
    status_icon = {STATUS_PENDING: "⏳", STATUS_COMPLETED: "✅", STATUS_REJECTED: "❌"}
    lines = ["📜 <b>Your last orders</b>\n"]
    for o in orders:
        icon = status_icon.get(o["status"], "•")
        side = "🟢 BUY" if o["order_type"] == ORDER_BUY else "🔴 SELL"
        lines.append(
            f"{icon} <code>{esc(o['order_id'])}</code> · {side}\n"
            f"     {fmt_usdt(o['usdt_amount'])} USDT @ {fmt_inr(o['rate'])} = "
            f"<b>{fmt_inr(o['inr_amount'])}</b>\n"
            f"     {esc(o['status'])} · {esc(o['created_at'])} UTC"
        )
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU
    )
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "❎ Order cancelled. Nothing was submitted.", reply_markup=MAIN_MENU
    )
    return ConversationHandler.END


async def unknown_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Please choose an option from the menu below.", reply_markup=MAIN_MENU
    )


# ---------------------------------------------------------------------------
# Buy flow: user pays INR -> receives USDT BEP20
# ---------------------------------------------------------------------------


async def buy_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    buy_rate, _ = get_rates()
    context.user_data["rate"] = buy_rate
    await update.effective_message.reply_text(
        "🟢 <b>Buy USDT (BEP20)</b>\n\n"
        f"📊 Live Buy Rate: <b>{fmt_inr(buy_rate)}</b> per USDT\n"
        f"📉 Minimum: {fmt_usdt(MIN_USDT)} USDT · no maximum\n\n"
        "✍️ How many <b>USDT</b> do you want to buy? (e.g. <code>100</code>)\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    return BUY_AMOUNT


async def buy_amount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    amount = parse_amount(update.effective_message.text or "")
    if amount is None or amount < MIN_USDT:
        await update.effective_message.reply_text(
            f"⚠️ Please enter a valid number of at least {fmt_usdt(MIN_USDT)} USDT (e.g. 50 or 125.5)."
        )
        return BUY_AMOUNT
    rate = context.user_data.get("rate") or get_rates()[0]
    inr_amount = round(amount * rate, 2)
    context.user_data.update({"usdt_amount": amount, "rate": rate, "inr_amount": inr_amount})
    await update.effective_message.reply_text(
        f"💵 You buy: <b>{fmt_usdt(amount)} USDT</b>\n"
        f"📊 Rate: {fmt_inr(rate)}\n"
        f"💰 You pay: <b>{fmt_inr(inr_amount)}</b>\n\n"
        "📬 Now send your <b>USDT BEP20 wallet address</b> (BNB Smart Chain).\n"
        "It must start with <code>0x</code> followed by 40 hex characters.",
        parse_mode=ParseMode.HTML,
    )
    return BUY_WALLET


async def buy_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wallet = (update.effective_message.text or "").strip()
    if not BEP20_ADDRESS_RE.match(wallet):
        await update.effective_message.reply_text(
            "⚠️ That is not a valid BEP20 address. It must be 0x followed by 40 hex characters "
            "(42 characters in total). Please send it again."
        )
        return BUY_WALLET
    context.user_data["destination"] = wallet
    upi_id, upi_name, _ = get_payment_details()
    inr_amount: float = context.user_data["inr_amount"]
    qr_image = build_upi_qr(upi_id, upi_name, inr_amount)
    await update.effective_message.reply_photo(
        photo=qr_image,
        caption=(
            "📲 <b>Scan &amp; pay with any UPI app</b>\n\n"
            f"🏦 UPI ID: <code>{esc(upi_id)}</code>\n"
            f"👤 Payee name: <b>{esc(upi_name)}</b>\n"
            f"💰 Pay exactly: <b>{fmt_inr(inr_amount)}</b>\n\n"
            f"🎯 USDT will be sent to:\n<code>{esc(wallet)}</code>\n\n"
            "✅ After paying, reply with your <b>12-digit UPI UTR / Reference number</b> "
            "or send a <b>screenshot</b> of the payment."
        ),
        parse_mode=ParseMode.HTML,
    )
    return BUY_PROOF


async def buy_proof(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    proof = extract_proof(update, UTR_RE)
    if proof is None:
        await update.effective_message.reply_text(
            "⚠️ Please send the 12-digit UPI UTR / Reference number (digits only) "
            "or a screenshot of the payment."
        )
        return BUY_PROOF
    data = context.user_data
    try:
        order_id = create_order(
            user_id=update.effective_user.id,
            username=display_name(update),
            order_type=ORDER_BUY,
            usdt_amount=data["usdt_amount"],
            rate=data["rate"],
            inr_amount=data["inr_amount"],
            user_destination=data["destination"],
            tx_proof=proof,
        )
    except KeyError:
        data.clear()
        await update.effective_message.reply_text(
            "⚠️ Your session expired. Please start again.", reply_markup=MAIN_MENU
        )
        return ConversationHandler.END
    await update.effective_message.reply_text(
        "✅ <b>Order submitted!</b>\n\n"
        f"🆔 Order ID: <code>{esc(order_id)}</code>\n"
        f"💵 {fmt_usdt(data['usdt_amount'])} USDT for {fmt_inr(data['inr_amount'])}\n"
        "⏳ Status: awaiting admin verification.\n\n"
        "You will get a message here as soon as your USDT is sent.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    data.clear()
    await notify_admins(context, order_id)
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Sell flow: user sends USDT BEP20 -> receives INR via UPI / CDM / IMPS
# ---------------------------------------------------------------------------


async def sell_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    _, sell_rate = get_rates()
    context.user_data["rate"] = sell_rate
    await update.effective_message.reply_text(
        "🔴 <b>Sell USDT (BEP20)</b>\n\n"
        f"📊 Live Sell Rate: <b>{fmt_inr(sell_rate)}</b> per USDT\n"
        "🏦 Payout via UPI / CDM / IMPS\n"
        f"📉 Minimum: {fmt_usdt(MIN_USDT)} USDT · no maximum\n\n"
        "✍️ How many <b>USDT</b> do you want to sell? (e.g. <code>100</code>)\n\n"
        "Send /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    return SELL_AMOUNT


async def sell_amount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    amount = parse_amount(update.effective_message.text or "")
    if amount is None or amount < MIN_USDT:
        await update.effective_message.reply_text(
            f"⚠️ Please enter a valid number of at least {fmt_usdt(MIN_USDT)} USDT (e.g. 50 or 125.5)."
        )
        return SELL_AMOUNT
    rate = context.user_data.get("rate") or get_rates()[1]
    inr_amount = round(amount * rate, 2)
    context.user_data.update({"usdt_amount": amount, "rate": rate, "inr_amount": inr_amount})
    await update.effective_message.reply_text(
        f"💵 You sell: <b>{fmt_usdt(amount)} USDT</b>\n"
        f"📊 Rate: {fmt_inr(rate)}\n"
        f"💰 You receive: <b>{fmt_inr(inr_amount)}</b>\n\n"
        "🏦 Where should we send your INR? Send <b>one</b> of:\n"
        "• your <b>UPI ID</b> (e.g. <code>name@okaxis</code>), or\n"
        "• <b>bank details</b> for IMPS / CDM:\n"
        "<code>Account No: 123456789012\nIFSC: SBIN0001234\nName: Your Name</code>",
        parse_mode=ParseMode.HTML,
    )
    return SELL_DEST


async def sell_destination(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    dest = (update.effective_message.text or "").strip()
    compact = dest.replace(" ", "")
    looks_like_upi = bool(UPI_ID_RE.match(compact))
    has_ifsc = bool(re.search(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", dest.upper()))
    has_account = bool(re.search(r"\d{9,18}", dest))
    if not (looks_like_upi or (has_ifsc and has_account)) or len(dest) > 500:
        await update.effective_message.reply_text(
            "⚠️ Please send a valid UPI ID (e.g. name@okaxis) or full bank details "
            "including Account No., IFSC and account holder name."
        )
        return SELL_DEST
    context.user_data["destination"] = compact if looks_like_upi else dest
    _, _, wallet = get_payment_details()
    usdt_amount: float = context.user_data["usdt_amount"]
    await update.effective_message.reply_text(
        "📤 <b>Send USDT to our deposit address</b>\n\n"
        "🌐 Network: <b>BNB Smart Chain (BEP20) ONLY</b>\n"
        f"💵 Amount: <b>exactly {fmt_usdt(usdt_amount)} USDT</b>\n"
        f"📬 Address (tap to copy):\n<code>{esc(wallet)}</code>\n\n"
        "⚠️ Sending on any other network (TRC20, ERC20, etc.) will result in loss of funds.\n\n"
        "✅ After sending, paste the <b>BEP20 Transaction Hash (TxID)</b> "
        "(starts with 0x, 66 characters) or send a <b>screenshot</b> of the transfer.",
        parse_mode=ParseMode.HTML,
    )
    return SELL_PROOF


async def sell_proof(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    proof = extract_proof(update, TX_HASH_RE)
    if proof is None:
        await update.effective_message.reply_text(
            "⚠️ Please paste a valid BEP20 transaction hash (0x followed by 64 hex characters) "
            "or send a screenshot of the transfer."
        )
        return SELL_PROOF
    data = context.user_data
    try:
        order_id = create_order(
            user_id=update.effective_user.id,
            username=display_name(update),
            order_type=ORDER_SELL,
            usdt_amount=data["usdt_amount"],
            rate=data["rate"],
            inr_amount=data["inr_amount"],
            user_destination=data["destination"],
            tx_proof=proof,
        )
    except KeyError:
        data.clear()
        await update.effective_message.reply_text(
            "⚠️ Your session expired. Please start again.", reply_markup=MAIN_MENU
        )
        return ConversationHandler.END
    await update.effective_message.reply_text(
        "✅ <b>Order submitted!</b>\n\n"
        f"🆔 Order ID: <code>{esc(order_id)}</code>\n"
        f"💵 {fmt_usdt(data['usdt_amount'])} USDT → {fmt_inr(data['inr_amount'])}\n"
        "⏳ Status: awaiting admin verification of your deposit.\n\n"
        "You will get a message here as soon as your INR is sent.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_MENU,
    )
    data.clear()
    await notify_admins(context, order_id)
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Admin commands
# ---------------------------------------------------------------------------


async def setrates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ Admins only.")
        return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Usage: /setrates <buy_rate> <sell_rate>\nExample: /setrates 98 102")
        return
    buy = parse_amount(context.args[0])
    sell = parse_amount(context.args[1])
    if buy is None or sell is None or buy <= 0 or sell <= 0:
        await update.effective_message.reply_text("⚠️ Both rates must be positive numbers.")
        return
    set_settings({"buy_rate": f"{buy:.2f}", "sell_rate": f"{sell:.2f}"})
    logger.info("Admin %s set rates buy=%.2f sell=%.2f", update.effective_user.id, buy, sell)
    await update.effective_message.reply_text(
        f"✅ Rates updated.\n🟢 Buy: {fmt_inr(buy)}\n🔴 Sell: {fmt_inr(sell)}"
    )


async def setpayment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ Admins only.")
        return
    if len(context.args) != 2:
        await update.effective_message.reply_text(
            "Usage: /setpayment <upi_id> <bep20_wallet>\n"
            "Example: /setpayment name@okaxis 0xAbC...123"
        )
        return
    upi_id, wallet = context.args[0].strip(), context.args[1].strip()
    if not UPI_ID_RE.match(upi_id):
        await update.effective_message.reply_text("⚠️ Invalid UPI ID (expected something like name@bank).")
        return
    if not BEP20_ADDRESS_RE.match(wallet):
        await update.effective_message.reply_text("⚠️ Invalid BEP20 address (expected 0x + 40 hex characters).")
        return
    set_settings({"upi_id": upi_id, "bep20_wallet": wallet})
    logger.info("Admin %s updated payment details", update.effective_user.id)
    await update.effective_message.reply_text(
        f"✅ Payment details updated.\n🏦 UPI ID: {upi_id}\n📬 BEP20: {wallet}"
    )


async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ Admins only.")
        return
    orders = get_pending_orders()
    if not orders:
        await update.effective_message.reply_text("✅ No pending orders.")
        return
    chunks: list[str] = []
    current = f"⏳ <b>{len(orders)} pending order(s)</b>\n"
    for o in orders:
        side = "🟢 BUY" if o["order_type"] == ORDER_BUY else "🔴 SELL"
        proof = o["tx_proof"] or "-"
        proof_text = "📷 screenshot" if proof.startswith("PHOTO:") else esc(proof)
        entry = (
            f"\n<code>{esc(o['order_id'])}</code> · {side}\n"
            f"👤 {esc(o['username'])} (<code>{o['user_id']}</code>)\n"
            f"💵 {fmt_usdt(o['usdt_amount'])} USDT @ {fmt_inr(o['rate'])} = <b>{fmt_inr(o['inr_amount'])}</b>\n"
            f"🎯 <code>{esc(o['user_destination'])}</code>\n"
            f"🧾 {proof_text}\n"
            f"⏱ {esc(o['created_at'])} UTC\n"
        )
        if len(current) + len(entry) > 3800:
            chunks.append(current)
            current = ""
        current += entry
    chunks.append(current)
    for chunk in chunks:
        await update.effective_message.reply_text(chunk, parse_mode=ParseMode.HTML)
    # Re-send action buttons for each pending order so admins can act from here.
    for o in orders:
        await update.effective_message.reply_text(
            f"Action for <code>{esc(o['order_id'])}</code> ({fmt_inr(o['inr_amount'])}):",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_keyboard(o["order_id"]),
        )


async def order_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update):
        await query.answer("⛔ Admins only.", show_alert=True)
        return
    try:
        action, order_id = (query.data or "").split(":", 1)
    except ValueError:
        await query.answer("Invalid action.", show_alert=True)
        return
    new_status = STATUS_COMPLETED if action == "ord_ok" else STATUS_REJECTED

    if not transition_order(order_id, new_status):
        order = get_order(order_id)
        status = order["status"] if order else "NOT FOUND"
        await query.answer(f"Already processed: {status}", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    order = get_order(order_id)
    admin_name = display_name(update)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    verdict = "✅ <b>APPROVED &amp; SENT</b>" if new_status == STATUS_COMPLETED else "❌ <b>REJECTED</b>"
    new_text = f"{order_summary_html(order)}\n\n{verdict} by {esc(admin_name)} at {stamp} UTC"
    try:
        if query.message and (query.message.photo or query.message.document):
            await query.edit_message_caption(caption=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
        else:
            await query.edit_message_text(text=new_text, parse_mode=ParseMode.HTML, reply_markup=None)
    except TelegramError as exc:
        logger.warning("Could not edit admin message for %s: %s", order_id, exc)
    await query.answer("Order approved." if new_status == STATUS_COMPLETED else "Order rejected.")
    logger.info("Order %s -> %s by %s", order_id, new_status, update.effective_user.id)

    if new_status == STATUS_COMPLETED:
        if order["order_type"] == ORDER_BUY:
            user_text = (
                "🎉 <b>Your Buy order is complete!</b>\n\n"
                f"🆔 Order: <code>{esc(order_id)}</code>\n"
                f"💵 <b>{fmt_usdt(order['usdt_amount'])} USDT</b> (BEP20) has been sent to:\n"
                f"<code>{esc(order['user_destination'])}</code>\n\n"
                "Thank you for trading with us!"
            )
        else:
            user_text = (
                "🎉 <b>Your Sell order is complete!</b>\n\n"
                f"🆔 Order: <code>{esc(order_id)}</code>\n"
                f"💰 <b>{fmt_inr(order['inr_amount'])}</b> has been sent to:\n"
                f"<code>{esc(order['user_destination'])}</code>\n\n"
                "Thank you for trading with us!"
            )
    else:
        user_text = (
            "❌ <b>Your order was rejected.</b>\n\n"
            f"🆔 Order: <code>{esc(order_id)}</code>\n"
            f"💵 {fmt_usdt(order['usdt_amount'])} USDT · {fmt_inr(order['inr_amount'])}\n\n"
            "The payment or transaction could not be verified. "
            "If you believe this is a mistake, please contact support with your Order ID."
        )
    try:
        await context.bot.send_message(
            chat_id=order["user_id"],
            text=user_text,
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_MENU,
        )
    except TelegramError as exc:
        logger.warning("Could not notify user %s for %s: %s", order["user_id"], order_id, exc)


# ---------------------------------------------------------------------------
# Error handler
# ---------------------------------------------------------------------------


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled error while processing update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Something went wrong. Please try again.", reply_markup=MAIN_MENU
            )
        except TelegramError:
            pass


# ---------------------------------------------------------------------------
# aiohttp keep-alive server
# ---------------------------------------------------------------------------


async def health(_: web.Request) -> web.Response:
    return web.Response(text="Bot is running", status=200)


async def start_web_server(application: Application) -> None:
    web_app = web.Application()
    web_app.router.add_get("/", health)       # GET + HEAD (UptimeRobot)
    web_app.router.add_get("/health", health)
    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    application.bot_data["web_runner"] = runner
    logger.info("Health-check server listening on 0.0.0.0:%s", PORT)


async def post_init(application: Application) -> None:
    await start_web_server(application)
    me = await application.bot.get_me()
    logger.info("Bot @%s started. Admins: %s", me.username, sorted(ADMIN_IDS))


async def post_shutdown(application: Application) -> None:
    runner: Optional[web.AppRunner] = application.bot_data.get("web_runner")
    if runner is not None:
        await runner.cleanup()
        logger.info("Health-check server stopped")


# ---------------------------------------------------------------------------
# Application wiring
# ---------------------------------------------------------------------------


def build_application() -> Application:
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    proof_filter = (filters.TEXT & ~filters.COMMAND & ~MENU_TEXT_FILTER) | filters.PHOTO | filters.Document.IMAGE

    exchange_conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Text([BTN_BUY]), buy_start),
            MessageHandler(filters.Text([BTN_SELL]), sell_start),
            CommandHandler("buy", buy_start),
            CommandHandler("sell", sell_start),
        ],
        states={
            BUY_AMOUNT: [MessageHandler(FREE_TEXT, buy_amount)],
            BUY_WALLET: [MessageHandler(FREE_TEXT, buy_wallet)],
            BUY_PROOF: [MessageHandler(proof_filter, buy_proof)],
            SELL_AMOUNT: [MessageHandler(FREE_TEXT, sell_amount)],
            SELL_DEST: [MessageHandler(FREE_TEXT, sell_destination)],
            SELL_PROOF: [MessageHandler(proof_filter, sell_proof)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            MessageHandler(filters.Text([BTN_RATES]), live_rates),
            MessageHandler(filters.Text([BTN_ORDERS]), my_orders),
        ],
        allow_reentry=True,
        name="exchange_conversation",
        persistent=False,
    )

    application.add_handler(exchange_conv)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("rates", live_rates))
    application.add_handler(CommandHandler("orders", my_orders))
    application.add_handler(MessageHandler(filters.Text([BTN_RATES]), live_rates))
    application.add_handler(MessageHandler(filters.Text([BTN_ORDERS]), my_orders))
    application.add_handler(CommandHandler("setrates", setrates))
    application.add_handler(CommandHandler("setpayment", setpayment))
    application.add_handler(CommandHandler("pending", pending))
    application.add_handler(CallbackQueryHandler(order_decision, pattern=r"^ord_(ok|no):"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_text))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    if not BOT_TOKEN:
        logger.critical("BOT_TOKEN is not set. Export it as an environment variable and restart.")
        sys.exit(1)
    init_db()
    application = build_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()

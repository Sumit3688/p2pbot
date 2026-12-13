import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime
from aiohttp import web
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "6514661620"))
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "direct_usdt.db")

# --- CUSTOMIZATION & RATES CONFIG ---
BOT_TITLE = "PW P2P BOT"
SUPPORT_HANDLE = os.getenv("SUPPORT_HANDLE", "@YourSupportUsername")

# Repo root mein upload ki gayi images ke exact names
WELCOME_PHOTO = os.getenv("WELCOME_PHOTO", "6138610995002281197.jpg").strip()
SAFE_SELL_PHOTO = os.getenv("SAFE_SELL_PHOTO", "6138610995002281198.jpg").strip()

# Tera USDT deposit address (1-click copy via <code>)
USDT_DEPOSIT_ADDRESS = os.getenv(
    "USDT_DEPOSIT_ADDRESS",
    "0xc335e66980bb4c06e73e1c454d197eacfdcf3f98",
).strip()

# Tiered rates: (min_usd, max_usd_or_None, rate_inr) -> 99, 100, 103, 104
RATE_TIERS = [
    (10.0, 600.0, 99.0),
    (601.0, 2000.0, 100.0),
    (2001.0, 5000.0, 103.0),
    (5001.0, None, 104.0),
]

TOKENS = [
    ("BTC", "BTC Temporarily Disabled", False),
    ("ETH", "ETH", True),
    ("USDT", "USDT", True),
]

NETWORKS = ["BEP20", "ERC20", "MATIC", "TRC20"]


def get_rate_for_amount(amount_usd: float) -> float:
    for low, high, rate in RATE_TIERS:
        if high is None:
            if amount_usd >= low:
                return rate
        else:
            if low <= amount_usd <= high:
                return rate
    return RATE_TIERS[0][2]


def format_rate_tiers_text() -> str:
    lines = []
    for low, high, rate in RATE_TIERS:
        if high is None:
            lines.append(f"▪ ${int(low)}+ : {rate:.1f}₹")
        else:
            lines.append(f"▪ ${int(low)}-${int(high)} : {rate:.1f}₹")
    return "\n".join(lines)


def resolve_photo_input(photo_source: str):
    if not photo_source:
        return None
    if photo_source.startswith(("http://", "https://")):
        return photo_source
    if os.path.isfile(photo_source):
        return open(photo_source, "rb")
    logger.warning("Photo file not found: %s", photo_source)
    return None


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            balance_usd REAL DEFAULT 0.0,
            saved_payment TEXT DEFAULT '',
            completed_orders INTEGER DEFAULT 0,
            total_volume_usd REAL DEFAULT 0.0,
            created_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            mode TEXT,
            amount_usd REAL,
            rate_inr REAL,
            payout_inr REAL,
            token TEXT,
            network TEXT,
            address TEXT,
            status TEXT DEFAULT 'AWAITING_PROOF',
            proof_text TEXT DEFAULT '',
            created_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def ensure_user(user):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user.id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            """
            INSERT INTO users (user_id, username, first_name, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                user.id,
                user.username or "",
                user.first_name or "",
                datetime.utcnow().isoformat(),
            ),
        )
        conn.commit()
    conn.close()


def get_user_data(user_id: int):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT balance_usd, saved_payment, completed_orders, total_volume_usd
        FROM users WHERE user_id = ?
        """,
        (user_id,),
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return (0.0, "", 0, 0.0)
    return row


def get_global_stats():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total_users = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount_usd), 0) FROM orders WHERE status = 'APPROVED'"
    )
    approved_count, approved_vol = cur.fetchone()
    conn.close()
    return total_users, approved_count, float(approved_vol or 0.0)


def create_order(
    user_id: int, mode: str, amount_usd: float, rate_inr: float, payout_inr: float
) -> int:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO orders (user_id, mode, amount_usd, rate_inr, payout_inr, address, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            mode,
            amount_usd,
            rate_inr,
            payout_inr,
            USDT_DEPOSIT_ADDRESS,
            datetime.utcnow().isoformat(),
        ),
    )
    order_id = cur.lastrowid
    conn.commit()
    conn.close()
    return order_id


def update_order_selection(
    order_id: int, token: str | None = None, network: str | None = None
):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if token is not None:
        cur.execute("UPDATE orders SET token = ? WHERE id = ?", (token, order_id))
    if network is not None:
        cur.execute(
            "UPDATE orders SET network = ?, address = ? WHERE id = ?",
            (network, USDT_DEPOSIT_ADDRESS, order_id),
        )
    conn.commit()
    conn.close()


def get_order(order_id: int):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, user_id, mode, amount_usd, rate_inr, payout_inr, token, network, address, status, proof_text
        FROM orders WHERE id = ?
        """,
        (order_id,),
    )
    row = cur.fetchone()
    conn.close()
    return row


def set_order_status(order_id: int, status: str, proof_text: str | None = None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if proof_text is not None:
        cur.execute(
            "UPDATE orders SET status = ?, proof_text = ? WHERE id = ?",
            (status, proof_text, order_id),
        )
    else:
        cur.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
    conn.commit()
    conn.close()
    if status == "APPROVED":
        order = get_order(order_id)
        if order:
            _, uid, _, amt_usd, _, _, _, _, _, _, _ = order
            conn2 = sqlite3.connect(DB_PATH)
            cur2 = conn2.cursor()
            cur2.execute(
                """
                UPDATE users
                SET completed_orders = completed_orders + 1,
                    total_volume_usd = total_volume_usd + ?
                WHERE user_id = ?
                """,
                (amt_usd, uid),
            )
            conn2.commit()
            conn2.close()


# --- KEYBOARDS ---
def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("SAFE SELL [EXPRESS]", callback_data="safe_sell")],
            [
                InlineKeyboardButton("POST AD", callback_data="post_ad"),
                InlineKeyboardButton("WALLET 💰", callback_data="wallet"),
            ],
            [
                InlineKeyboardButton("📊 My Stats", callback_data="my_stats"),
                InlineKeyboardButton("📈 Global Stats", callback_data="global_stats"),
            ],
        ]
    )


def safe_sell_keyboard(balance_usd: float) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("SELL CRYPTO ⚡", callback_data="sell_crypto")],
            [InlineKeyboardButton("Saved Payment Methods", callback_data="saved_payment")],
            [InlineKeyboardButton(f"💰 Balance: ${balance_usd:.2f}", callback_data="wallet")],
            [InlineKeyboardButton("Support", callback_data="support")],
            [InlineKeyboardButton("⬅️ BACK", callback_data="home")],
        ]
    )


def payment_modes_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("UPI 🏦 ( Available)", callback_data="mode_UPI")],
            [InlineKeyboardButton("IMPS 🏛️ ( Available)", callback_data="mode_IMPS")],
            [InlineKeyboardButton("CDM 🏧 ( Available)", callback_data="mode_CDM")],
            [InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")],
        ]
    )


def back_to_modes_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ BACK", callback_data="sell_crypto")]]
    )


def tokens_keyboard(order_id: int) -> InlineKeyboardMarkup:
    rows = []
    top_row = []
    for code, label, enabled in TOKENS:
        if code in ("BTC", "ETH"):
            cb = f"tok_{code}_{order_id}" if enabled else "noop_disabled"
            top_row.append(InlineKeyboardButton(label, callback_data=cb))
    if top_row:
        rows.append(top_row)
    rows.append([InlineKeyboardButton("USDT", callback_data=f"tok_USDT_{order_id}")])
    rows.append([InlineKeyboardButton("⬅️ BACK", callback_data="sell_crypto")])
    return InlineKeyboardMarkup(rows)


def networks_keyboard(order_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(net, callback_data=f"net_{net}_{order_id}")]
        for net in NETWORKS
    ]
    rows.append([InlineKeyboardButton("⬅️ BACK", callback_data=f"back_tok_{order_id}")])
    return InlineKeyboardMarkup(rows)


def payment_check_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "CHECK PAYMENT ✅", callback_data=f"check_pay_{order_id}"
                )
            ],
            [InlineKeyboardButton("⬅️ BACK", callback_data=f"back_net_{order_id}")],
        ]
    )


def admin_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve Order", callback_data=f"adm_ok_{order_id}"),
                InlineKeyboardButton("❌ Reject Order", callback_data=f"adm_no_{order_id}"),
            ]
        ]
    )


def welcome_caption() -> str:
    return (
        f"★ Welcome To {html.escape(BOT_TITLE)}, where you can Sell & Buy Crypto Easily 💧\n\n"
        f"What is your objective?"
    )


def safe_sell_caption() -> str:
    return (
        f"Welcome to {html.escape(BOT_TITLE)} 👋\n\n"
        f"⚡ SAFE SELL — A trusted platform to Sell Crypto Instantly and "
        f"receive SAFE & GUARANTEED INR ₹ directly.\n\n"
        f"Choose an option below to get started 👇"
    )


async def send_or_edit_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    photo_source: str = "",
):
    query = update.callback_query
    photo_obj = resolve_photo_input(photo_source)
    try:
        if query:
            await query.answer()
            if photo_obj is not None:
                try:
                    await query.message.delete()
                except Exception:
                    pass
                await context.bot.send_photo(
                    chat_id=query.message.chat_id,
                    photo=photo_obj,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
                return
            try:
                if query.message.photo:
                    await query.edit_message_caption(
                        caption=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                    )
                else:
                    await query.edit_message_text(
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                    )
            except Exception:
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
        else:
            chat_id = update.effective_chat.id
            if photo_obj is not None:
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_obj,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
            else:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
    finally:
        if hasattr(photo_obj, "close"):
            photo_obj.close()


# --- COMMANDS ---
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    context.user_data.clear()

    quick_bar = ReplyKeyboardMarkup(
        [["/start"]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )
    if update.message:
        await update.message.reply_text("Loading menu...", reply_markup=quick_bar)

    await send_or_edit_screen(
        update,
        context,
        text=welcome_caption(),
        reply_markup=main_menu_keyboard(),
        photo_source=WELCOME_PHOTO,
    )


# --- CALLBACKS ---
async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    ensure_user(user)
    data = query.data or ""

    if data == "noop_disabled":
        await query.answer("This token is temporarily disabled.", show_alert=True)
        return

    if data == "home":
        context.user_data.pop("awaiting_amount_mode", None)
        context.user_data.pop("awaiting_proof_order_id", None)
        context.user_data.pop("awaiting_saved_payment", None)
        await send_or_edit_screen(
            update,
            context,
            text=welcome_caption(),
            reply_markup=main_menu_keyboard(),
            photo_source=WELCOME_PHOTO,
        )
        return

    if data == "safe_sell":
        context.user_data.pop("awaiting_amount_mode", None)
        balance_usd, _, _, _ = get_user_data(user.id)
        await send_or_edit_screen(
            update,
            context,
            text=safe_sell_caption(),
            reply_markup=safe_sell_keyboard(balance_usd),
            photo_source=SAFE_SELL_PHOTO,
        )
        return

    if data == "sell_crypto":
        context.user_data.pop("awaiting_amount_mode", None)
        await send_or_edit_screen(
            update,
            context,
            text="Sell your crypto in multiple methods 👇",
            reply_markup=payment_modes_keyboard(),
        )
        return

    if data.startswith("mode_"):
        mode = data.split("_", 1)[1]
        context.user_data["awaiting_amount_mode"] = mode
        tiers_str = format_rate_tiers_text()
        msg = (
            "Important - You may get funds in multiple shots, if the order is "
            "bigger than 25K₹ ⚡ (100% Safe)\n\n"
            f"EXCHANGE RATES FOR {html.escape(mode)} 👇\n\n"
            f"{html.escape(tiers_str)}\n\n"
            "Enter Amount in $ you want to sell : 🪙"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=back_to_modes_keyboard(),
        )
        return

    if data.startswith("tok_"):
        _, token, order_id_str = data.split("_", 2)
        order_id = int(order_id_str)
        order = get_order(order_id)
        if not order:
            await query.answer("Order not found.", show_alert=True)
            return
        _, _, _, _, _, payout_inr, _, _, _, _, _ = order
        update_order_selection(order_id, token=token)
        msg = (
            f"You will receive approx: ₹{payout_inr:.2f}🪙\n\n"
            f"Select Network Chain for {html.escape(token)} 👇"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=networks_keyboard(order_id),
        )
        return

    if data.startswith("back_tok_"):
        order_id = int(data.split("_")[2])
        order = get_order(order_id)
        payout_inr = order[5] if order else 0.0
        msg = (
            f"You will receive approx: ₹{payout_inr:.2f}🪙\n\n"
            f"Select Your Crypto Token 👇"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=tokens_keyboard(order_id),
        )
        return

    if data.startswith("net_"):
        _, network, order_id_str = data.split("_", 2)
        order_id = int(order_id_str)
        order = get_order(order_id)
        if not order:
            await query.answer("Order not found.", show_alert=True)
            return
        _, _, _, _, _, _, token, _, addr, _, _ = order
        token = token or "USDT"
        safe_addr = html.escape(addr or USDT_DEPOSIT_ADDRESS)
        update_order_selection(order_id, network=network)
        msg = (
            f"💎 Token: {html.escape(token)}\n"
            f"🔗 Network: {html.escape(network)}\n\n"
            f"Pay on the address below 👇 (tap to copy):\n"
            f"<code>{safe_addr}</code>\n\n"
            f"⚠️ Note: Send exact amount or more. Any extra will be added "
            f"to your wallet balance.\n\n"
            f"After payment, click 'CHECK PAYMENT' below to send proof."
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=payment_check_keyboard(order_id),
        )
        return

    if data.startswith("back_net_"):
        order_id = int(data.split("_")[2])
        order = get_order(order_id)
        token = order[6] if order and order[6] else "USDT"
        payout_inr = order[5] if order else 0.0
        msg = (
            f"You will receive approx: ₹{payout_inr:.2f}🪙\n\n"
            f"Select Network Chain for {html.escape(token)} 👇"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=networks_keyboard(order_id),
        )
        return

    if data.startswith("check_pay_"):
        order_id = int(data.split("_")[2])
        order = get_order(order_id)
        if not order:
            await query.answer("Order not found.", show_alert=True)
            return
        context.user_data["awaiting_proof_order_id"] = order_id
        msg = (
            f"Order #{order_id}\n\n"
            f"Please send your payment proof (TxID / Hash / Screenshot) now. "
            f"Our team will verify and process your INR payout."
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")]]
            ),
        )
        return

    if data == "saved_payment":
        _, saved_pay, _, _ = get_user_data(user.id)
        context.user_data["awaiting_saved_payment"] = True
        curr = saved_pay if saved_pay else "Not set yet"
        msg = (
            f"Saved Payment Method:\n{html.escape(curr)}\n\n"
            f"Send your UPI ID or Bank/CDM details in a message to update it."
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")]]
            ),
        )
        return

    if data == "wallet":
        balance_usd, saved_pay, _, _ = get_user_data(user.id)
        msg = (
            f"💰 Wallet Balance: ${balance_usd:.2f}\n"
            f"🏦 Saved Payment: {html.escape(saved_pay or 'Not set')}"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")]]
            ),
        )
        return

    if data == "my_stats":
        balance_usd, _, completed_orders, total_vol = get_user_data(user.id)
        msg = (
            f"📊 My Stats\n\n"
            f"• Completed Orders: {completed_orders}\n"
            f"• Total Volume: ${total_vol:.2f}\n"
            f"• Wallet Balance: ${balance_usd:.2f}"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="home")]]
            ),
        )
        return

    if data == "global_stats":
        total_users, approved_count, approved_vol = get_global_stats()
        msg = (
            f"📈 Global Stats\n\n"
            f"• Total Users: {total_users}\n"
            f"• Completed Sell Orders: {approved_count}\n"
            f"• Total Volume: ${approved_vol:.2f}"
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="home")]]
            ),
        )
        return

    if data == "post_ad":
        msg = (
            "📢 POST AD\n\n"
            "Custom P2P ads & bulk deals are handled directly via support. "
            "Tap Support below to connect."
        )
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("Support", callback_data="support")],
                    [InlineKeyboardButton("⬅️ BACK", callback_data="home")],
                ]
            ),
        )
        return

    if data == "support":
        msg = f"Need help with an order or payment?\nContact: {html.escape(SUPPORT_HANDLE)}"
        await send_or_edit_screen(
            update,
            context,
            text=msg,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")]]
            ),
        )
        return

    if data.startswith("adm_ok_") or data.startswith("adm_no_"):
        if user.id != ADMIN_ID:
            await query.answer("Admin only.", show_alert=True)
            return
        parts = data.split("_")
        action = parts[1]
        order_id = int(parts[2])
        order = get_order(order_id)
        if not order:
            await query.answer("Order not found.", show_alert=True)
            return
        _, uid, mode, amt_usd, rate_inr, payout_inr, token, network, _, _, _ = order
        if action == "ok":
            set_order_status(order_id, "APPROVED")
            await query.edit_message_text(
                f"{query.message.text}\n\n✅ APPROVED by Admin."
            )
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=(
                        f"✅ Order #{order_id} Approved!\n"
                        f"Amount: ${amt_usd:.2f} ({token or 'USDT'} / {network or 'BEP20'})\n"
                        f"Payout ({mode}): ₹{payout_inr:.2f}"
                    ),
                )
            except Exception:
                pass
        else:
            set_order_status(order_id, "REJECTED")
            await query.edit_message_text(
                f"{query.message.text}\n\n❌ REJECTED by Admin."
            )
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"❌ Order #{order_id} was rejected. Please contact {SUPPORT_HANDLE} with your proof.",
                )
            except Exception:
                pass
        return


# --- TEXT / PHOTO MESSAGES ---
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    user = update.effective_user
    ensure_user(user)
    raw_text = (update.message.text or "").strip()

    if context.user_data.get("awaiting_saved_payment"):
        if not raw_text:
            await update.message.reply_text("Please send text payment details.")
            return
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET saved_payment = ? WHERE user_id = ?", (raw_text, user.id)
        )
        conn.commit()
        conn.close()
        context.user_data.pop("awaiting_saved_payment", None)
        await update.message.reply_text(
            f"✅ Saved payment method updated:\n{html.escape(raw_text)}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK", callback_data="safe_sell")]]
            ),
        )
        return

    proof_order_id = context.user_data.get("awaiting_proof_order_id")
    if proof_order_id:
        proof_desc = raw_text
        if update.message.photo:
            file_id = update.message.photo[-1].file_id
            proof_desc = f"[Photo: {file_id}] {update.message.caption or ''}".strip()
        if not proof_desc:
            await update.message.reply_text("Please send TxID/Hash or a screenshot.")
            return

        set_order_status(proof_order_id, "PROOF_SUBMITTED", proof_text=proof_desc)
        context.user_data.pop("awaiting_proof_order_id", None)

        order = get_order(proof_order_id)
        _, saved_pay, _, _ = get_user_data(user.id)
        if order and ADMIN_ID:
            _, uid, mode, amt_usd, rate_inr, payout_inr, token, network, addr, _, ptext = order
            admin_msg = (
                f"🔔 New Sell Order Proof — Order #{proof_order_id}\n"
                f"User: @{user.username or 'N/A'} (ID: {uid})\n"
                f"Mode: {mode} | Rate: ₹{rate_inr:.1f}\n"
                f"Amount: ${amt_usd:.2f} -> Payout: ₹{payout_inr:.2f}\n"
                f"Token/Net: {token or 'USDT'} / {network or 'BEP20'}\n"
                f"Address: {addr}\n"
                f"Saved Payment: {saved_pay or 'Not set'}\n"
                f"Proof: {ptext}"
            )
            try:
                if update.message.photo:
                    await context.bot.send_photo(
                        chat_id=ADMIN_ID,
                        photo=update.message.photo[-1].file_id,
                        caption=admin_msg,
                        reply_markup=admin_order_keyboard(proof_order_id),
                    )
                else:
                    await context.bot.send_message(
                        chat_id=ADMIN_ID,
                        text=admin_msg,
                        reply_markup=admin_order_keyboard(proof_order_id),
                    )
            except Exception as e:
                logger.error("Failed to notify admin: %s", e)

        await update.message.reply_text(
            f"✅ Proof submitted for Order #{proof_order_id}!\n"
            f"We will verify and process your payout shortly.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ BACK TO MENU", callback_data="home")]]
            ),
        )
        return

    mode = context.user_data.get("awaiting_amount_mode")
    if mode:
        cleaned = raw_text.replace("$", "").replace(",", "").strip()
        try:
            amount_usd = float(cleaned)
        except ValueError:
            await update.message.reply_text(
                "Please enter a valid number in $ (for example: 100 or 250)."
            )
            return

        if amount_usd < 10:
            await update.message.reply_text(
                "Minimum sell amount is $10. Please enter amount >= 10:"
            )
            return

        rate_inr = get_rate_for_amount(amount_usd)
        payout_inr = amount_usd * rate_inr
        order_id = create_order(user.id, mode, amount_usd, rate_inr, payout_inr)
        context.user_data.pop("awaiting_amount_mode", None)

        msg = (
            f"You will receive approx: ₹{payout_inr:.2f}🪙\n\n"
            f"Select Your Crypto Token 👇"
        )
        await update.message.reply_text(
            text=msg,
            reply_markup=tokens_keyboard(order_id),
        )
        return

    await update.message.reply_text(
        "Tap /start to open the menu.",
        reply_markup=main_menu_keyboard(),
    )


# --- HEALTH SERVER FOR RENDER + UPTIMEROBOT ---
async def health_handler(request):
    return web.Response(text="OK", status=200)


async def run_web_and_bot():
    init_db()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, text_handler))

    web_app = web.Application()
    web_app.router.add_get("/health", health_handler)
    web_app.router.add_get("/", health_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on 0.0.0.0:%s", PORT)

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("Bot polling started.")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run_web_and_bot())

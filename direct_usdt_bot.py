import asyncio
import json
import os
from pathlib import Path
from aiohttp import web
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ["BOT_TOKEN"]
PORT = int(os.environ.get("PORT", 10000))
WALLET_BEP20 = os.environ.get("WALLET_BEP20", "0xYOUR_BEP20_ADDRESS")
ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

STATS_FILE = Path("stats.json")

# --- YAHAN GLOBAL STATS CHANGE KARO ---
DEFAULT_STATS = {
    "total_safe_sold_usd": 120000.00,
    "today_safe_sold_usd": 450.00,
    "deals_completed": 850,
}

# --- YAHAN RATES CHANGE KARO ---
RATES = {
    "UPI": [
        (10, 600, 99.0),
        (601, 2000, 100.0),
        (2001, 5000, 101.0),
        (5001, 10**9, 103.0),
    ],
    "IMPS": [
        (10, 600, 99.5),
        (601, 2000, 100.5),
        (2001, 5000, 101.5),
        (5001, 10**9, 104.0),
    ],
    "CDM": [
        (250, 600, 100.0),
        (601, 2500, 101.0),
        (2501, 5000, 102.0),
        (5001, 10**9, 104.0),
    ],
}

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["SAFE SELL [EXPRESS]"],
        ["POST AD", "WALLET 💰"],
        ["My Stats", "Global Stats"],
    ],
    resize_keyboard=True,
)


def load_stats() -> dict:
    if not STATS_FILE.exists():
        STATS_FILE.write_text(json.dumps(DEFAULT_STATS, indent=2))
        return DEFAULT_STATS.copy()
    try:
        data = json.loads(STATS_FILE.read_text())
        return {**DEFAULT_STATS, **data}
    except Exception:
        return DEFAULT_STATS.copy()


def save_stats(data: dict) -> None:
    STATS_FILE.write_text(json.dumps(data, indent=2))


def format_rates(rail: str) -> str:
    lines = [f"⚡ EXCHANGE RATES FOR {rail} 👇\n"]
    for low, high, rate in RATES[rail]:
        upper = "+" if high >= 10**8 else f"-${high}"
        lines.append(f"▪️ ${low}{upper} : {rate:.1f}₹")
    if rail == "CDM":
        lines.append("\nBANKS ACCEPTED - HDFC, AXIS, SBI, KOTAK")
    lines.append("\nEnter Amount in $ you want to sell : 🌕")
    return "\n".join(lines)


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    await update.message.reply_text(
        "★ Welcome to P2P Bot, where you can Sell & Buy Crypto Easily\n\nWhat is your objective?",
        reply_markup=MAIN_MENU,
    )


async def setstats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if ADMIN_IDS and user_id not in ADMIN_IDS:
        return
    # Usage: /setstats <total_usd> <today_usd> <deals>
    if len(context.args) != 3:
        await update.message.reply_text("Usage: /setstats 150000 500 900")
        return
    try:
        stats = {
            "total_safe_sold_usd": float(context.args[0]),
            "today_safe_sold_usd": float(context.args[1]),
            "deals_completed": int(context.args[2]),
        }
        save_stats(stats)
        await update.message.reply_text("Global stats updated.")
    except ValueError:
        await update.message.reply_text("Invalid numbers.")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()

    if text == "Global Stats":
        s = load_stats()
        msg = (
            "📊 Global Stats\n\n"
            f"💲 Total SAFE-SOLD Amount: ${s['total_safe_sold_usd']:,.2f}\n"
            f"🗓 Today's SAFE-SOLD Amount: ${s['today_safe_sold_usd']:,.2f}\n"
            f"🔥 Total SAFE-SOLD Deals Completed: {s['deals_completed']}"
        )
        await update.message.reply_text(msg, reply_markup=MAIN_MENU)
        return

    if text == "SAFE SELL [EXPRESS]":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("UPI", callback_data="rail:UPI"),
                    InlineKeyboardButton("IMPS", callback_data="rail:IMPS"),
                ],
                [
                    InlineKeyboardButton("CDM", callback_data="rail:CDM"),
                ],
            ]
        )
        await update.message.reply_text("Select payment method:", reply_markup=kb)
        return

    if text == "WALLET 💰":
        await update.message.reply_text(
            f"💎 Token: USDT\n🔗 Network: BEP20\n\nAddress:\n`{WALLET_BEP20}`",
            parse_mode="Markdown",
            reply_markup=MAIN_MENU,
        )
        return

    if text == "My Stats":
        await update.message.reply_text("Your completed deals: 0", reply_markup=MAIN_MENU)
        return

    if text == "POST AD":
        await update.message.reply_text("Ad posting is currently paused.", reply_markup=MAIN_MENU)
        return

    # Agar user ne sell amount type kiya hai
    if context.user_data.get("awaiting_amount"):
        rail = context.user_data.get("rail", "UPI")
        try:
            amt = float(text.replace("$", "").strip())
        except ValueError:
            await update.message.reply_text("Valid USD amount daalo (e.g. 500).")
            return

        rate = next((r for lo, hi, r in RATES[rail] if lo <= amt <= hi), None)
        if rate is None:
            await update.message.reply_text(f"{rail} ke slab mein amount fit nahi ho raha.")
            return

        inr = amt * rate
        context.user_data["awaiting_amount"] = False
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("CHECK PAYMENT ✅", callback_data="check_pay")],
                [InlineKeyboardButton("⬅ BACK", callback_data="back:menu")],
            ]
        )
        msg = (
            f"💎 Token: USDT\n🔗 Network: BEP20\n\n"
            f"Pay on address below 👇:\n`{WALLET_BEP20}`\n\n"
            f"Amount: ${amt:,.2f} | Rate: ₹{rate:.1f} | Total: ₹{inr:,.2f}\n"
            f"Payment ke baad CHECK PAYMENT ✅ dabao."
        )
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
        return

    await update.message.reply_text("Menu se option choose karo.", reply_markup=MAIN_MENU)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return

    # 1) Sabse pehle answer — yahi loading spinner turant hatata hai
    try:
        await query.answer()
    except Exception:
        pass

    data = query.data or ""

    if data.startswith("rail:"):
        rail = data.split(":", 1)[1]
        if rail in RATES:
            context.user_data["rail"] = rail
            context.user_data["awaiting_amount"] = True
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅ BACK", callback_data="back:menu")]]
            )
            await query.edit_message_text(format_rates(rail), reply_markup=kb)

    elif data == "check_pay":
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅ BACK", callback_data="back:menu")]]
        )
        await query.edit_message_text(
            "Payment proof / TXID yahan bhejo ya admin confirmation ka wait karo.",
            reply_markup=kb,
        )

    elif data == "back:menu":
        context.user_data["awaiting_amount"] = False
        await query.edit_message_text("Main menu open hai. Niche buttons use karo.")


async def main() -> None:
    app_web = web.Application()
    app_web.router.add_get("/health", health)
    runner = web.AppRunner(app_web)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    bot_app = ApplicationBuilder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(CommandHandler("setstats", setstats_cmd))
    bot_app.add_handler(CallbackQueryHandler(on_callback))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    await bot_app.initialize()
    await bot_app.start()
    await bot_app.updater.start_polling(drop_pending_updates=True)

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await bot_app.updater.stop()
        await bot_app.stop()
        await bot_app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

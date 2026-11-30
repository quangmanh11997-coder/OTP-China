import httpx
import cairosvg
from io import BytesIO
from urllib.parse import quote
import os
import hmac
import hashlib
import time
import re
import psycopg

from threading import Thread
from flask import Flask, request
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from telegram import ReplyKeyboardMarkup
from psycopg.types.json import Jsonb
from telegram.ext import CallbackQueryHandler
app = Flask(__name__)


def get_db():
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=10
    )


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGINT PRIMARY KEY,
                amount BIGINT NOT NULL,
                content TEXT,
                payload JSONB,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance BIGINT NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
    


@app.get("/")
def home():
    return {
        "name": "OTP China",
        "status": "online"
    }


@app.get("/health")
def health():
    try:
        with get_db() as conn:
            conn.execute("SELECT 1")

        return {
            "status": "online",
            "database": "connected"
        }

    except Exception:
        return {
            "database": "disconnected"
        }, 503


async def start(update, context):
    user_id = update.effective_user.id

    with get_db() as conn:
        conn.execute("""
            INSERT INTO users (user_id)
            VALUES (%s)
            ON CONFLICT (user_id) DO NOTHING
        """, (user_id,))

    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    keyboard = [
        [
            InlineKeyboardButton("💳 Nạp tiền", callback_data="💳 Nạp tiền"),
            InlineKeyboardButton("💰 Số dư", callback_data="💰 Số dư")
        ],
        [
            InlineKeyboardButton("📜 Lịch sử", callback_data="📜 Lịch sử"),
            InlineKeyboardButton("👤 Tài khoản", callback_data="👤 Tài khoản")
        ],
        [
            InlineKeyboardButton("☎️ Hỗ trợ", callback_data="☎️ Hỗ trợ")
        ]
    ]

    await update.effective_message.reply_text(
        "🇨🇳 OTP CHINA SYSTEM\n\n"
        "👋 Chào mừng bạn đến với hệ thống!\n"
        f"👤 ID: {user_id}\n\n"
        "Vui lòng chọn chức năng bên dưới.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    
async def menu(update, context):
    if update.callback_query:
        text = update.callback_query.data
    else:
        text = update.message.text

    if text == "💳 Nạp tiền":
        user_id = update.effective_user.id
        bank = os.getenv("BANK_CODE")
        account = os.getenv("BANK_ACCOUNT")
        owner = os.getenv("BANK_NAME")
        content = f"NAP{user_id}"

        qr_url = (
            f"https://img.vietqr.io/image/MB-{account}-compact2.png"
            f"?addInfo={quote(content)}"
            f"&accountName={quote(owner or '')}"
        )

        caption = (
            "💳 NẠP TIỀN TỰ ĐỘNG\n\n"
            f"🏦 Ngân hàng: {bank}\n"
            f"💳 STK: {account}\n"
            f"👤 Chủ TK: {owner}\n"
            f"📝 Nội dung: {content}\n\n"
            "⚡ Hệ thống tự động cộng số dư."
                           
        )

        try:
            async with httpx.AsyncClient(
                timeout=15,
                follow_redirects=True
            ) as client:
                response = await client.get(qr_url)
                response.raise_for_status()

            if "svg" in response.headers.get("content-type", "").lower():
                png_data = cairosvg.svg2png(
                    bytestring=response.content
                )
                image = BytesIO(png_data)
            else:
                image = BytesIO(response.content)

            image.name = "vietqr.png"

            await update.effective_message.reply_photo(
                photo=image,
                caption=caption
            )

        except Exception as e:
            print("[QR] Error:", str(e), flush=True)
            await update.effective_message.reply_text(
                caption + "\n\n⚠️ Không tải được ảnh QR."
            )


    elif text == "💰 Số dư":
        user_id = update.effective_user.id

        with get_db() as conn:
            row = conn.execute(
                "SELECT balance FROM users WHERE user_id = %s",
                (user_id,)
            ).fetchone()

        if row is None:
            await update.effective_message.reply_text(
                "Vui lòng gửi /start để tạo tài khoản."
            )
            return

        balance = row[0]

        await update.effective_message.reply_text(
            f"💰 SỐ DƯ TÀI KHOẢN\n\n"
            f"👤 ID: {user_id}\n"
            f"💵 Số dư: {balance:,} VNĐ"
        )

    elif text == "📜 Lịch sử":
        user_id = update.effective_user.id

        with get_db() as conn:
            rows = conn.execute("""
                SELECT id, amount,
                       created_at AT TIME ZONE 'Asia/Ho_Chi_Minh'
                FROM transactions
                WHERE UPPER(TRIM(content)) = %s
                AND amount > 0
                AND payload->>'transferType' = 'in'
                ORDER BY created_at DESC
                LIMIT 5
            """, (f"NAP{user_id}",)).fetchall()

        if not rows:
            await update.effective_message.reply_text(
                "📜 Bạn chưa có giao dịch nào."
            )
            return

        msg = "📜 LỊCH SỬ NẠP TIỀN\n\n"

        for tid, amount, date in rows:
            msg += (
                "━━━━━━━━━━━━━━━━━━\n"
                f"🔖 Mã GD: {tid}\n"
                f"💵 Số tiền: +{amount:,} VNĐ\n"
                f"🕒 {date:%d/%m/%Y - %H:%M:%S}\n"
            )

        msg += "━━━━━━━━━━━━━━━━━━"

        await update.effective_message.reply_text(msg)

    elif text == "👤 Tài khoản":
        user = update.effective_user
        user_id = user.id

        with get_db() as conn:
            row = conn.execute("""
                SELECT balance,
                    created_at AT TIME ZONE 'Asia/Ho_Chi_Minh'
                FROM users
                WHERE user_id = %s
            """, (user_id,)).fetchone()

            total = conn.execute("""
                SELECT COALESCE(SUM(amount), 0)
                FROM transactions
                WHERE UPPER(TRIM(content)) = %s
                AND amount > 0
                AND payload->>'transferType' = 'in'
            """, (f"NAP{user_id}",)).fetchone()[0]

        if row is None:
            await update.effective_message.reply_text(
                "Vui lòng gửi /start để tạo tài khoản."
            )
            return

        balance, created = row
        username = f"@{user.username}" if user.username else "Chưa đặt"

        await update.effective_message.reply_text(
            f"👤 THÔNG TIN TÀI KHOẢN\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 ID: {user_id}\n"
            f"👤 Tên: {user.full_name}\n"
            f"🔗 Username: {username}\n"
            f"💰 Số dư: {balance:,} VNĐ\n"
            f"💵 Tổng nạp: {total:,} VNĐ\n"
            f"📅 Đăng ký: {created:%d/%m/%Y}\n"
            f"━━━━━━━━━━━━━━━━━━"
        )

    elif text == "☎️ Hỗ trợ":
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "💬 Liên hệ Admin",
                url="https://t.me/namluas"
            )]
        ])

        await update.effective_message.reply_text(
            "☎️ HỖ TRỢ KHÁCH HÀNG\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "👨‍💻 Admin: @namluas\n"
            "💳 Hỗ trợ nạp tiền\n"
            "⚠️ Xử lý lỗi giao dịch\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "❤️ Cảm ơn bạn đã sử dụng dịch vụ!",
            reply_markup=keyboard
        )
async def button_callback(update, context):
    query = update.callback_query
    await query.answer()
    await menu(update, context)
@app.post("/sepay")
def sepay_webhook():
    secret = os.getenv("SEPAY_SECRET")

    if not secret:
        return {"success": False}, 503

    timestamp = request.headers.get(
        "X-SePay-Timestamp", ""
    ) 

    signature = request.headers.get(
        "X-SePay-Signature", ""
    )

    print("[SEPAY] Webhook received", flush=True)
    print("[SEPAY] Timestamp present:", bool(timestamp), flush=True)
    print("[SEPAY] Signature present:", bool(signature), flush=True)

    try:
        age = abs(time.time() - int(timestamp))

        if age > 300:
            print("[SEPAY] Timestamp expired", flush=True)
            return {"success": False}, 401

    except ValueError:
        print("[SEPAY] Invalid timestamp", flush=True)
        return {"success": False}, 401

    body = request.get_data()

    expected = "sha256=" + hmac.new(
        secret.encode(),
        timestamp.encode() + b"." + body,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        print("[SEPAY] Signature mismatch", flush=True)
        return {"success": False}, 401

    print("[SEPAY] Authentication OK", flush=True)
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        print("[SEPAY] Invalid JSON", flush=True)
        return {"success": False}, 400

    print("[SEPAY] Fields:", list(data.keys()), flush=True)

    if data.get("transferType") != "in":
        return {"success": True}, 200
        
    try:
        transaction_id = int(data["id"])
        amount = int(data["transferAmount"])
        content = str(data.get("content", ""))

        if transaction_id <= 0 or amount <= 0:
            print(f"[SEPAY] Invalid ID={transaction_id}, amount={amount}", flush=True)
            return {"success": False}, 400

    except (KeyError, ValueError, TypeError) as e:
        print("[SEPAY] Invalid transaction:", type(e).__name__, flush=True)
        return {"success": False}, 400

    bank_account = os.getenv("BANK_ACCOUNT", "").strip()
    if not bank_account:
        return {"success": False}, 503

    if str(data.get("accountNumber", "")).strip() != bank_account:
        return {"success": False}, 400

    matches = re.findall(
        r"\bNAP([0-9]{1,19})\b",
        content.upper()
    )

    notification = None
    try:
        with get_db() as conn:
            inserted = conn.execute("""
                INSERT INTO transactions
                    (id, amount, content, payload)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO NOTHING
                RETURNING id
            """, (
                transaction_id,
                amount,
                content,
                Jsonb(data)
            )).fetchone()

            if inserted and len(matches) == 1:
                user_id = int(matches[0])

                if 0 < user_id <= 9223372036854775807:
                    result = conn.execute("""
                        UPDATE users
                        SET balance = balance + %s
                        WHERE user_id = %s
                        RETURNING balance
                    """, (amount, user_id)).fetchone()

                    if result is not None:
                        notification = (user_id, amount, result[0])
                        print("[SEPAY] Balance updated", flush=True)
                    else:
                        print("[SEPAY] User not found", flush=True)

    except Exception:
        app.logger.exception("Database write failed")
        return {"success": False}, 503
    if notification is not None:
        uid, paid, balance = notification

        try:
            token = os.getenv("BOT_TOKEN")

            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": uid,
                    "text": (
                        "✅ NẠP TIỀN THÀNH CÔNG\n\n"
                        "━━━━━━━━━━━━━━━\n"
                        f"👤 ID: {uid}\n"
                        f"💵 Số tiền nạp: +{paid:,} VNĐ\n"
                        f"💰 Số dư: {balance:,} VNĐ\n"
                        "━━━━━━━━━━━━━━━\n\n"
                        "❤️ Cảm ơn bạn đã sử dụng dịch vụ!"
                    )
                },
                timeout=10
            )
            response.raise_for_status()

        except Exception:
            print("[SEPAY] Notification failed", flush=True)
    return {"success": True}, 200


def run_web():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080"))
    )


if __name__ == "__main__":
    init_db()

    token = os.environ["BOT_TOKEN"]

    bot = Application.builder().token(token).build()

    bot.add_handler(
        CommandHandler("start", start)
    )
    bot.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            menu
        )
       )
    bot.add_handler(CallbackQueryHandler(button_callback))
    Thread(target=run_web, daemon=True).start()

    bot.run_polling()

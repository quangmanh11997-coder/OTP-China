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
import logging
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

        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_queue (
                id BIGSERIAL PRIMARY KEY,
                transaction_id BIGINT NOT NULL UNIQUE,
                user_id BIGINT NOT NULL,
                amount BIGINT NOT NULL,
                balance_after BIGINT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INT NOT NULL DEFAULT 0,
                next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                sent_at TIMESTAMPTZ
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS notification_queue_due_idx
            ON notification_queue (next_attempt_at)
            WHERE status = 'pending'
        """)

        # Ghi nhận bền vững: giao dịch nào đã thực sự được cộng cho user nào.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transaction_credits (
                transaction_id BIGINT PRIMARY KEY
                    REFERENCES transactions(id),
                user_id BIGINT NOT NULL,
                amount BIGINT NOT NULL,
                credited_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS transaction_credits_user_idx
            ON transaction_credits (user_id)
        """)
        # Backfill: mọi dòng notification_queue chỉ tồn tại khi đã cộng tiền.
        # Chỉ thêm dòng, không sửa/xoá dữ liệu cũ; chạy lại an toàn.
        conn.execute("""
            INSERT INTO transaction_credits
                (transaction_id, user_id, amount, credited_at)
            SELECT q.transaction_id, q.user_id, q.amount, q.created_at
            FROM notification_queue q
            JOIN transactions t ON t.id = q.transaction_id
            ON CONFLICT (transaction_id) DO NOTHING
        """)


# Chỉ tính giao dịch ĐÃ XÁC NHẬN được cộng tiền cho user (có dòng
# transaction_credits: webhook mới hoặc backfill từ notification_queue).
# Giao dịch cũ không có bằng chứng cộng tiền KHÔNG được tính và KHÔNG bị xoá;
# xem README.md mục "Đối soát" để đối chiếu thủ công.
CREDITED_FOR_USER_SQL = """
    FROM transactions t
    JOIN transaction_credits c ON c.transaction_id = t.id
    WHERE c.user_id = %(uid)s
    AND t.amount > 0
    AND t.payload->>'transferType' = 'in'
"""


def deposit_history(conn, user_id, limit=5):
    return conn.execute("""
        SELECT t.id, t.amount,
               t.created_at AT TIME ZONE 'Asia/Ho_Chi_Minh'
    """ + CREDITED_FOR_USER_SQL + """
        ORDER BY t.created_at DESC
        LIMIT %(limit)s
    """, {"uid": user_id, "limit": limit}).fetchall()


def deposit_total(conn, user_id):
    return conn.execute("""
        SELECT COALESCE(SUM(t.amount), 0)
    """ + CREDITED_FOR_USER_SQL, {"uid": user_id}).fetchone()[0]


# ---- Hàng đợi thông báo Telegram (tách khỏi việc cộng số dư) ----
MAX_ATTEMPTS = 40
BACKOFF_BASE = 15       # giây
BACKOFF_CAP = 3600      # tối đa 1 giờ giữa 2 lần thử
LEASE_SECONDS = 120


def backoff_delay(attempts):
    """Thời gian chờ tăng dần: 15s, 30s, 60s, ... tối đa 1 giờ."""
    return min(BACKOFF_BASE * (2 ** max(attempts - 1, 0)), BACKOFF_CAP)


def build_notification_text(uid, paid, balance):
    return (
        "✅ NẠP TIỀN THÀNH CÔNG\n\n"
        "━━━━━━━━━━━━━━━\n"
        f"👤 ID: {uid}\n"
        f"💵 Số tiền nạp: +{paid:,} VNĐ\n"
        f"💰 Số dư: {balance:,} VNĐ\n"
        "━━━━━━━━━━━━━━━\n\n"
        "❤️ Cảm ơn bạn đã sử dụng dịch vụ!"
    )


def send_telegram(uid, text):
    """Trả về (ok, permanent_failure, retry_after, error)."""
    token = os.getenv("BOT_TOKEN")
    try:
        r = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": uid, "text": text},
            timeout=10
        )
    except httpx.HTTPError as e:
        return False, False, None, type(e).__name__
    if r.status_code == 200:
        return True, False, None, None
    retry_after = None
    if r.status_code == 429:
        try:
            retry_after = int(r.json()["parameters"]["retry_after"])
        except Exception:
            retry_after = 30
    # 400/403/404: lỗi vĩnh viễn (user chặn bot, chat không tồn tại...)
    permanent = r.status_code in (400, 403, 404)
    return False, permanent, retry_after, f"HTTP {r.status_code}"


def process_notification_queue_once(sender=send_telegram):
    """Xử lý tối đa một thông báo đến hạn. Trả về True nếu có việc."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT id, user_id, amount, balance_after, attempts
            FROM notification_queue
            WHERE status = 'pending' AND next_attempt_at <= NOW()
            ORDER BY next_attempt_at
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        qid, uid, amount, balance, attempts = row
        # lease: tránh worker khác lấy trùng trong lúc đang gửi
        conn.execute("""
            UPDATE notification_queue
            SET next_attempt_at = NOW() + make_interval(secs => %s)
            WHERE id = %s
        """, (LEASE_SECONDS, qid))

    ok, permanent, retry_after, error = sender(
        uid, build_notification_text(uid, amount, balance)
    )
    attempts += 1

    with get_db() as conn:
        if ok:
            conn.execute("""
                UPDATE notification_queue
                SET status = 'sent', attempts = %s, sent_at = NOW(),
                    last_error = NULL
                WHERE id = %s
            """, (attempts, qid))
            print(f"[QUEUE] Sent #{qid}", flush=True)
        elif permanent or attempts >= MAX_ATTEMPTS:
            conn.execute("""
                UPDATE notification_queue
                SET status = 'failed', attempts = %s, last_error = %s
                WHERE id = %s
            """, (attempts, error, qid))
            print(f"[QUEUE] Gave up #{qid}: {error}", flush=True)
        else:
            delay = max(backoff_delay(attempts), retry_after or 0)
            conn.execute("""
                UPDATE notification_queue
                SET attempts = %s, last_error = %s,
                    next_attempt_at = NOW() + make_interval(secs => %s)
                WHERE id = %s
            """, (attempts, error, delay, qid))
            print(f"[QUEUE] Retry #{qid} in {delay}s: {error}", flush=True)
    return True


def notification_worker():
    while True:
        try:
            busy = process_notification_queue_once()
        except Exception:
            logging.getLogger(__name__).exception("Queue worker error")
            busy = False
        if not busy:
            time.sleep(5)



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
            rows = deposit_history(conn, user_id)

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

            total = deposit_total(conn, user_id)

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
                        conn.execute("""
                            INSERT INTO transaction_credits
                                (transaction_id, user_id, amount)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (transaction_id) DO NOTHING
                        """, (transaction_id, user_id, amount))
                        conn.execute("""
                            INSERT INTO notification_queue
                                (transaction_id, user_id, amount, balance_after)
                            VALUES (%s, %s, %s, %s)
                            ON CONFLICT (transaction_id) DO NOTHING
                        """, (transaction_id, user_id, amount, result[0]))
                        print("[SEPAY] Balance updated", flush=True)
                    else:
                        print("[SEPAY] User not found", flush=True)

    except Exception:
        app.logger.exception("Database write failed")
        return {"success": False}, 503
    return {"success": True}, 200


async def luban_status(update, context):
    await luban_balance(update, context, status_only=True)


async def luban_balance(update, context, status_only=False):
    user = update.effective_user
    chat = update.effective_chat
    message = update.effective_message
    admin = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
    if not user or not chat or not message or chat.type != "private":
        return
    if not admin or str(user.id) != admin:
        await message.reply_text("Bạn không có quyền sử dụng lệnh này.")
        return
    key = os.getenv("LUBAN_API_KEY", "").strip()
    if not key:
        await message.reply_text("Chưa cấu hình Luban.")
        return
    try:
        # Use a dedicated logger filter to avoid logging query credentials.
        # urllib runs in a worker thread and does not use httpx request logging.
        import asyncio
        import json
        import urllib.request
        import urllib.parse
        from decimal import Decimal

        def fetch():
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None
            url = "https://lubansms.com/v2/api/getBalance?" + urllib.parse.urlencode({"apikey": key})
            with urllib.request.build_opener(NoRedirect()).open(url, timeout=15) as response:
                return json.loads(response.read(65536), parse_float=Decimal)

        import time
        started = time.monotonic()
        data = await asyncio.wait_for(asyncio.to_thread(fetch), timeout=20)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        if not isinstance(data, dict) or str(data.get("code")) != "0":
            await message.reply_text("Luban từ chối yêu cầu kiểm tra số dư.")
            return
        balance = Decimal(str(data["balance"]))
        if not balance.is_finite():
            raise ValueError("Invalid balance")
        if status_only:
            from datetime import datetime, timezone
            checked = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            await message.reply_text(f"Luban: Kết nối thành công\\nXác thực: OK\\nPhản hồi: {elapsed_ms} ms\\nKiểm tra: {checked}")
        else:
            await message.reply_text(f"Số dư Luban: {balance} (đơn vị theo nhà cung cấp)")
    except Exception:
        await message.reply_text("Không thể kiểm tra số dư Luban lúc này.")


async def log_bot_error(update, context):
    # NetworkError / TimedOut / BadGateway: polling tự thử lại, chỉ ghi log
    print("[BOT] Error:", type(context.error).__name__, context.error, flush=True)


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
    bot.add_handler(CommandHandler("luban_balance", luban_balance))
    bot.add_handler(CommandHandler("luban_status", luban_status))
    bot.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            menu
        )
       )
    bot.add_handler(CallbackQueryHandler(button_callback))
    bot.add_error_handler(log_bot_error)
    Thread(target=run_web, daemon=True).start()
    Thread(target=notification_worker, daemon=True).start()

    # bootstrap_retries=-1: thử lại vô hạn khi mạng Telegram lỗi lúc khởi động
    bot.run_polling(bootstrap_retries=-1)

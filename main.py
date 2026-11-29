import os
from threading import Thread
from flask import Flask
from telegram import Update
from telegram.ext import Application, CommandHandler

app = Flask(__name__)

@app.get("/")
def home():
    return {"name": "OTP China", "status": "online"}

async def start(update, context):
    await update.message.reply_text(
        "Chào mừng bạn đến với OTP China!"
    )

import hmac
import hashlib
import time
from flask import request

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

    try:
        if abs(time.time() - int(timestamp)) > 300:
            return {"success": False}, 401
    except ValueError:
        return {"success": False}, 401

    body = request.get_data()
    expected = "sha256=" + hmac.new(
        secret.encode(),
        timestamp.encode() + b"." + body,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        return {"success": False}, 401

    return {"success": True}, 200


def run_web():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080"))
    )

if __name__ == "__main__":
    token = os.environ["BOT_TOKEN"]
    bot = Application.builder().token(token).build()
    bot.add_handler(CommandHandler("start", start))
    Thread(target=run_web, daemon=True).start()
    bot.run_polling()

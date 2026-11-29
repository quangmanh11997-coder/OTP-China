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

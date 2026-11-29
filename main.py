import os
from flask import Flask

app = Flask(__name__)

@app.get("/")
def home():
    return {
        "name": "OTP China",
        "status": "online"
    }

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080"))
    )

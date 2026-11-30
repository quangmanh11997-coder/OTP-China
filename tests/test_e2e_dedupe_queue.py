import os, sys, json, time, hmac, hashlib, subprocess, httpx
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from urllib.parse import urlparse

# --- Chốt an toàn: bài test này TRUNCATE các bảng, chỉ chạy trên DB thử nghiệm riêng ---
REAL_URL = os.environ.get("DATABASE_URL", "")
URL = os.environ.get("TEST_DATABASE_URL", "")


def _ident(u):
    p = urlparse(u)
    return (p.hostname, p.port or 5432, p.path.lstrip("/"))


if not URL:
    raise RuntimeError("TEST_DATABASE_URL is required (a dedicated throwaway database). Refusing to run.")
if REAL_URL and _ident(REAL_URL) == _ident(URL):
    raise RuntimeError("TEST_DATABASE_URL points at the same database as DATABASE_URL. Refusing to run.")
if _ident(URL)[0] not in ("localhost", "127.0.0.1", "::1"):
    raise RuntimeError("TEST_DATABASE_URL must be a local database. Refusing to run.")
if "test" not in _ident(URL)[2].lower():
    raise RuntimeError("TEST_DATABASE_URL database name must contain 'test'. Refusing to run.")

os.environ.update(DATABASE_URL=URL, SEPAY_SECRET="s", BANK_ACCOUNT="123", BOT_TOKEN="x")
import main

UID, TID, AMT = 7001, 55830, 2000

def setup_module(_):
    main.init_db()
    with main.get_db() as c:
        c.execute("TRUNCATE transactions, users, notification_queue")
        c.execute("INSERT INTO users (user_id) VALUES (%s)", (UID,))

def post():
    body = json.dumps({"id": TID, "transferType": "in", "transferAmount": AMT,
        "content": f"NAP{UID}", "accountNumber": "123"}).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(b"s", ts.encode()+b"."+body, hashlib.sha256).hexdigest()
    return main.app.test_client().post("/sepay", data=body, headers={
        "X-SePay-Timestamp": ts, "X-SePay-Signature": sig, "Content-Type": "application/json"})

def one(sql):
    with main.get_db() as c: return c.execute(sql).fetchone()
def due():
    with main.get_db() as c: c.execute("UPDATE notification_queue SET next_attempt_at=NOW() WHERE status='pending'")
def row(): return one("SELECT status, attempts, last_error FROM notification_queue")

class R:
    def __init__(s, code): s.status_code = code
    def json(s): return {}

def fake(result):
    def f(*a, **k):
        if isinstance(result, Exception): raise result
        return R(result)
    main.httpx.post = f

def test_1_triple_webhook_single_credit():
    main.httpx.post = lambda *a, **k: (_ for _ in ()).throw(AssertionError("telegram called in webhook"))
    assert [post().status_code for _ in range(3)] == [200, 200, 200]
    assert one("SELECT balance FROM users")[0] == 2000
    assert one("SELECT count(*) FROM transactions WHERE id=55830")[0] == 1
    assert one("SELECT count(*) FROM notification_queue")[0] == 1

def test_2_502_retry():
    fake(502); assert main.process_notification_queue_once()
    s, a, e = row(); assert (s, a, e) == ("pending", 1, "HTTP 502")
    assert not main.process_notification_queue_once()  # backoff chưa hết

def test_3_networkerror_retry():
    due(); fake(httpx.ConnectError("down")); assert main.process_notification_queue_once()
    s, a, e = row(); assert (s, a, e) == ("pending", 2, "ConnectError")
    delay = one("SELECT extract(epoch from next_attempt_at-NOW()) FROM notification_queue")[0]
    assert 20 < delay <= 30   # tăng từ 15s lên 30s

def test_4_timedout_retry():
    due(); fake(httpx.ReadTimeout("t")); assert main.process_notification_queue_once()
    s, a, e = row(); assert (s, a, e) == ("pending", 3, "ReadTimeout")
    delay = one("SELECT extract(epoch from next_attempt_at-NOW()) FROM notification_queue")[0]
    assert 50 < delay <= 60   # 60s

def test_5_restart_recovers_and_sends():
    # tiến trình mới (mô phỏng khởi động lại) đọc hàng đợi từ DB và gửi thành công
    due()
    code = (f"import os,sys;sys.path.insert(0,{ROOT!r});import main;"
            "main.httpx.post=lambda *a,**k: type('R',(),{'status_code':200})();"
            "print('PROCESSED',main.process_notification_queue_once())")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ}).stdout
    assert "PROCESSED True" in out, out
    s, a, e = row(); assert (s, a, e) == ("sent", 4, None)

def test_6_restart_mid_send_lease():
    # worker chết sau khi lease: dòng vẫn pending và được gửi lại sau LEASE
    with main.get_db() as c:
        c.execute("INSERT INTO notification_queue (transaction_id,user_id,amount,balance_after) VALUES (99,%s,2000,4000)", (UID,))
    def crash(*a, **k): raise KeyboardInterrupt
    try: main.process_notification_queue_once(lambda u, t: crash())
    except KeyboardInterrupt: pass
    assert one("SELECT status FROM notification_queue WHERE transaction_id=99")[0] == "pending"
    assert not main.process_notification_queue_once()   # đang lease
    with main.get_db() as c: c.execute("UPDATE notification_queue SET next_attempt_at=NOW() WHERE transaction_id=99")
    assert main.process_notification_queue_once(lambda u, t: (True, False, None, None))
    assert one("SELECT status FROM notification_queue WHERE transaction_id=99")[0] == "sent"

def test_7_balance_unchanged_by_retries():
    assert one("SELECT balance FROM users")[0] == 2000

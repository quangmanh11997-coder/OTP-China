import os, sys, json, time, hmac, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATABASE_URL", "postgresql://postgres:pw@localhost:55432/postgres")
os.environ.update(SEPAY_SECRET="s", BANK_ACCOUNT="123", BOT_TOKEN="x")
import main

def setup_module(_):
    main.init_db()
    with main.get_db() as c:
        c.execute("TRUNCATE transaction_credits, transactions, users, notification_queue")
        c.execute("INSERT INTO users (user_id) VALUES (42)")

def post(tid, amount=50000):
    body = json.dumps({"id": tid, "transferType": "in", "transferAmount": amount,
                       "content": "NAP42", "accountNumber": "123"}).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(b"s", ts.encode()+b"."+body, hashlib.sha256).hexdigest()
    return main.app.test_client().post("/sepay", data=body, headers={
        "X-SePay-Timestamp": ts, "X-SePay-Signature": sig, "Content-Type": "application/json"})

def q():
    with main.get_db() as c:
        return c.execute("SELECT status, attempts FROM notification_queue ORDER BY id").fetchall()

def test_backoff_growth():
    d = [main.backoff_delay(i) for i in range(1, 12)]
    assert d == sorted(d) and d[0] == 15 and d[1] == 30 and d[-1] == 3600

def test_dedupe_and_decoupled():
    # Telegram không được gọi trong webhook
    main.httpx.post = lambda *a, **k: (_ for _ in ()).throw(AssertionError("called"))
    assert post(1001).status_code == 200
    assert post(1001).status_code == 200  # SePay gửi lại
    with main.get_db() as c:
        assert c.execute("SELECT balance FROM users WHERE user_id=42").fetchone()[0] == 50000
    assert q() == [("pending", 0)]

def test_retry_then_success():
    calls = []
    def fail(uid, text): calls.append(1); return False, False, None, "ConnectError"
    assert main.process_notification_queue_once(fail)
    assert q() == [("pending", 1)]
    assert not main.process_notification_queue_once(fail)  # chưa đến hạn
    with main.get_db() as c:
        c.execute("UPDATE notification_queue SET next_attempt_at = NOW()")
    ok = lambda uid, text: (True, False, None, None)
    assert main.process_notification_queue_once(ok)
    assert q() == [("sent", 2)]
    with main.get_db() as c:
        assert c.execute("SELECT balance FROM users WHERE user_id=42").fetchone()[0] == 50000

def test_permanent_failure():
    post(1002)
    assert main.process_notification_queue_once(lambda u, t: (False, True, None, "HTTP 403"))
    assert q()[-1][0] == "failed"

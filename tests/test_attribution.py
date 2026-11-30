import os, sys, json, time, hmac, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main

def post(tid, content, amount=1000, ttype="in", account="123"):
    body = json.dumps({"id": tid, "transferType": ttype, "transferAmount": amount,
                       "content": content, "accountNumber": account}).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(b"s", ts.encode()+b"."+body, hashlib.sha256).hexdigest()
    return main.app.test_client().post("/sepay", data=body, headers={
        "X-SePay-Timestamp": ts, "X-SePay-Signature": sig, "Content-Type": "application/json"})

def view(uid):
    with main.get_db() as c:
        return ([r[0] for r in main.deposit_history(c, uid, 50)], main.deposit_total(c, uid))

def scalar(sql, *p):
    with main.get_db() as c:
        return c.execute(sql, p).fetchone()[0]

def reset():
    main.init_db()
    with main.get_db() as c:
        c.execute("TRUNCATE transaction_credits, notification_queue, transactions, users")

def test_backfill_and_legacy_not_counted():
    reset()
    P = json.dumps({"transferType": "in"})
    with main.get_db() as c:
        c.execute("INSERT INTO users (user_id, balance) VALUES (7, 200)")
        for i, content in [(1, "NAP7"), (3, "MBVCB.123 NAP7 chuyen tien"), (4, "NAP7 abc"), (5, "NAP999")]:
            c.execute("INSERT INTO transactions (id, amount, content, payload) VALUES (%s,100,%s,%s::jsonb)", (i, content, P))
        # only tx 3 has queue evidence of a credit
        c.execute("INSERT INTO notification_queue (transaction_id,user_id,amount,balance_after) VALUES (3,7,100,200)")
    main.init_db(); main.init_db()                       # idempotent backfill
    assert scalar("SELECT count(*) FROM transaction_credits") == 1
    # tx 1 (exact NAP7, inferred only) and tx 4 are NOT counted; tx 3 (confirmed) is
    assert view(7) == ([3], 100)
    # records preserved
    assert scalar("SELECT count(*) FROM transactions") == 4
    assert scalar("SELECT balance FROM users WHERE user_id=7") == 200

def test_webhook_attribution():
    reset()
    with main.get_db() as c:
        c.execute("INSERT INTO users (user_id) VALUES (7), (8)")
    ok = lambda r: r.status_code == 200
    assert ok(post(101, "MBVCB.9 NAP7 ck"))              # prefixed -> credited
    assert ok(post(102, "nap7 FT123456"))                # suffixed, lowercase -> credited
    assert ok(post(102, "nap7 FT123456"))                # duplicate delivery -> once
    assert ok(post(103, "NAP12345"))                     # unknown user -> stored, not credited
    assert ok(post(104, "NAP7 NAP8"))                    # two different ids -> ambiguous, no credit
    assert ok(post(109, "NAP7 NAP7"))                    # same id twice: findall gives 2 -> no credit
    assert ok(post(110, "ABCNAP7"))                      # no word boundary -> no credit
    assert ok(post(111, "NAP7FT99"))                     # digits run into letters -> no credit
    assert ok(post(105, "hello"))                        # no match
    assert ok(post(106, "NAP8 x", ttype="out"))          # outgoing ignored (not stored)
    assert ok(post(107, "NAP8"))
    ids7, total7 = view(7)
    assert sorted(ids7) == [101, 102] and total7 == 2000
    assert view(8) == ([107], 1000)
    assert scalar("SELECT balance FROM users WHERE user_id=7") == 2000
    assert scalar("SELECT balance FROM users WHERE user_id=8") == 1000
    # stored: 101,102,103,104,109,110,111,105,107 ; credited: 101,102,107
    assert scalar("SELECT count(*) FROM transactions") == 9
    assert scalar("SELECT count(*) FROM transaction_credits") == 3
    assert scalar("SELECT count(*) FROM notification_queue") == 3
    # history/total agree with what the webhook credited
    assert scalar("SELECT COALESCE(SUM(amount),0) FROM transaction_credits") == 3000
    # user registering after an unknown-user deposit does not claim it
    assert ok(post(108, "NAP50"))
    with main.get_db() as c:
        c.execute("INSERT INTO users (user_id) VALUES (50)")
    assert view(50) == ([], 0)
    main.init_db()                                       # re-init keeps everything
    assert view(7)[1] == 2000

def test_refuses_non_disposable_db():
    import pytest, conftest
    os.environ["DATABASE_URL"], saved = "postgresql://u:p@db.example.com:5432/x", os.environ["DATABASE_URL"]
    try:
        with pytest.raises(AssertionError):
            conftest.fail_closed.__wrapped__(saved).__next__()
    finally:
        os.environ["DATABASE_URL"] = saved

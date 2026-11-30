import os, sys, json, time, hmac, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
# Requires a DISPOSABLE database; this test drops/truncates tables.
assert os.environ.get("DISPOSABLE_DATABASE_URL"), "set DISPOSABLE_DATABASE_URL"
os.environ["DATABASE_URL"] = os.environ["DISPOSABLE_DATABASE_URL"]
os.environ.update(SEPAY_SECRET="s", BANK_ACCOUNT="123", BOT_TOKEN="x")
import main

def post(tid, content, amount=1000, ttype="in"):
    body = json.dumps({"id": tid, "transferType": ttype, "transferAmount": amount,
                       "content": content, "accountNumber": "123"}).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(b"s", ts.encode()+b"."+body, hashlib.sha256).hexdigest()
    return main.app.test_client().post("/sepay", data=body, headers={
        "X-SePay-Timestamp": ts, "X-SePay-Signature": sig, "Content-Type": "application/json"})

def view(uid):
    with main.get_db() as c:
        return ([r[0] for r in main.deposit_history(c, uid, 50)], main.deposit_total(c, uid))

def bal(uid):
    with main.get_db() as c:
        return c.execute("SELECT balance FROM users WHERE user_id=%s", (uid,)).fetchone()[0]

def test_all():
    main.init_db()
    with main.get_db() as c:
        c.execute("TRUNCATE transaction_credits, notification_queue, transactions, users")
        c.execute("DELETE FROM credit_attribution_meta")
        # --- legacy data, written as the old code would have (before cutoff) ---
        c.execute("INSERT INTO users (user_id, created_at) VALUES (7, NOW() - interval '10 days')")
        c.execute("INSERT INTO users (user_id, created_at) VALUES (8, NOW() - interval '10 days')")
        P = json.dumps({"transferType": "in"})
        def tx(i, content, ago, amt=100):
            c.execute("INSERT INTO transactions (id, amount, content, payload, created_at) "
                      "VALUES (%s,%s,%s,%s::jsonb, NOW() - make_interval(days => %s))", (i, amt, content, P, ago))
        tx(1, "NAP7", 5)                 # legacy exact, user existed -> counted
        tx(2, "NAP7", 20)                # legacy exact but before user existed -> uncredited, not counted
        tx(3, "MBVCB.123 NAP7 chuyen tien", 4)   # legacy prefixed, credited via queue
        tx(4, "NAP7 abc", 4)             # legacy suffixed, NOT credited (no queue) -> excluded
        tx(5, "NAP999", 4)               # unknown user
        c.execute("INSERT INTO notification_queue (transaction_id,user_id,amount,balance_after) VALUES (3,7,100,200)")
        c.execute("UPDATE users SET balance=200 WHERE user_id=7")
        c.execute("DELETE FROM transaction_credits")
        c.execute("DELETE FROM credit_attribution_meta")
    main.init_db(); main.init_db()       # backfill twice: idempotent
    with main.get_db() as c:
        assert c.execute("SELECT count(*) FROM transaction_credits").fetchone()[0] == 1
    ids, total = view(7)
    assert sorted(ids) == [1, 3] and total == 200
    assert view(8) == ([], 0)
    assert bal(7) == 200
    # --- new webhooks ---
    assert post(101, "MBVCB.9 NAP7 ck").status_code == 200       # prefixed
    assert post(102, "nap7 FT123456").status_code == 200         # suffixed, lowercase
    assert post(102, "nap7 FT123456").status_code == 200         # duplicate
    assert post(103, "NAP12345").status_code == 200              # unknown user
    assert post(104, "NAP7 NAP8").status_code == 200             # ambiguous -> no credit
    assert post(105, "hello").status_code == 200                 # no match
    assert post(106, "NAP8 x", ttype="out").status_code == 200   # outgoing ignored
    assert post(107, "NAP8").status_code == 200
    ids, total = view(7)
    assert sorted(ids) == [1, 3, 101, 102] and total == 200 + 2000
    assert view(8) == ([107], 1000)
    assert bal(7) == 2200 and bal(8) == 1000
    with main.get_db() as c:
        assert c.execute("SELECT count(*) FROM transactions").fetchone()[0] == 5 + 6
        assert c.execute("SELECT count(*) FROM transaction_credits").fetchone()[0] == 4
    # user registering later must not claim an earlier uncredited exact-content row
    assert post(108, "NAP50").status_code == 200
    with main.get_db() as c:
        c.execute("INSERT INTO users (user_id) VALUES (50)")
    assert view(50) == ([], 0)
    # re-init keeps everything
    main.init_db()
    assert view(7)[1] == 2200 and bal(7) == 2200

# OTP-China
OTP China Telegram Bot

## Tests

`pytest` creates its own throwaway Postgres container (needs Docker), bound to
127.0.0.1 on a random port, and removes it afterwards. `DATABASE_URL` from the
environment is ignored; tests abort if the URL is not the container they made.
Never point tests at a live database (they TRUNCATE tables).

## Lịch sử / Tổng nạp và đối soát (reconciliation)

"Lịch sử" and "Tổng nạp" count only **confirmed credits**: rows in
`transaction_credits`, written in the same DB transaction as the balance
update by the webhook, and backfilled once at startup from
`notification_queue` (rows exist only when a credit happened).

Older incoming transactions with no queue row have **no proof** of being
credited (the webhook matched `NAP<id>` anywhere in content; the old bot only
displayed exact matches). They are not counted and not attributed, and
nothing is deleted or modified. Balances are unchanged. They may therefore
be missing from a user's history/total until reconciled by an admin.

Read-only query to list candidates (review manually against bank statement
and balances before acting):

```sql
SELECT t.id, t.amount, t.content, t.created_at
FROM transactions t
WHERE t.payload->>'transferType' = 'in' AND t.amount > 0
  AND NOT EXISTS (SELECT 1 FROM transaction_credits c WHERE c.transaction_id = t.id)
ORDER BY t.created_at;
```

Only after confirming a row was credited, add it explicitly (this changes
display only, never balances):
`INSERT INTO transaction_credits (transaction_id, user_id, amount) VALUES (<id>, <user>, <amount>);`
Rows for unknown users or content that was never credited must stay out.

# Mock payment demo

This demo shows one payment submitted in the browser, a provider timeout, and a successful retry.

## 1. Start the stack in timeout mode

Open Docker Desktop. From the ArenaHub folder in PowerShell, run:

```powershell
$env:MOCK_PAYMENT_MODE = 'slow-once'
$env:MOCK_PAYMENT_DELAY_SECONDS = '3'
$env:PAYMENT_TIMEOUT_SECONDS = '2'
docker compose up --build -d --wait
```

## 2. Pay for a hold

1. Open [ArenaHub](http://localhost:8000) and sign in as `player1@arenahub.test` with `SEED_PLAYER_PASSWORD` from `.env`.
2. Choose an available future slot, click **Place hold**, and copy its **ID** from the booking row.
3. Click **Pay (mock)** once. The page's **Request log** shows the payment POST returning `202`. The row changes from **Processing…** to **Paid**, and the booking becomes **CONFIRMED**.

## 3. Show the worker retry

```powershell
docker compose logs --tail 20 payment-worker
```

Look for two lines with the booking ID you copied. Attempt 1 returns `no usable response` and attempt 2 returns `APPROVED`. The provider saves the charge, then waits 3 seconds before responding. The worker times out after 2 seconds, waits 1 second, and retries with the same charge key. The provider returns the saved approval.

## 4. Show the payment outbox in pgAdmin 4

Connect to PostgreSQL at `127.0.0.1:5433` with database and username `arenahub` and `POSTGRES_PASSWORD` from `.env`. The table to show is **Schemas → public → Tables → payment_outbox**. Open **Query Tool** on the `arenahub` database and replace `PASTE-BOOKING-ID` below with your booking ID:

```sql
SELECT r.id AS booking_id,
       r.status AS booking_status,
       p.status AS payment_status,
       p.charge_key,
       j.operation,
       j.attempts,
       j.completed_at
FROM public.payment_outbox AS j
JOIN public.payments AS p ON p.booking_id = j.booking_id
JOIN public.reservations AS r ON r.id = j.booking_id
WHERE r.id = 'PASTE-BOOKING-ID';
```

Show the single row with **CONFIRMED**, **PAID**, **CHARGE**, **2 attempts**, and a completion time. It shows that the worker completed the same charge job on its second attempt.

## 5. Restore normal approval

```powershell
$env:MOCK_PAYMENT_MODE = 'approve'
docker compose up -d mock-payment-provider
```

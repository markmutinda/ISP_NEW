# Runbook: tenants with more than one billing period

**Why:** before commit `6b97a4d`, three actions kept the tenant's old billing day:
- a late renewal
- a trial conversion
- a super admin reactivation

So one payment could buy up to about 57 days. The code is fixed. This runbook cleans up the periods created before the fix.

## The three groups

| Group | What it is | What to do |
|---|---|---|
| `inflated` | A period longer than one month, with the bug's exact fingerprint. The end is one calendar month after the start, at the same time of day, on the old billing day. | Trim it |
| `unverified` | A period longer than one month **without** the fingerprint. Usually a super admin set the expiry or extended the days, or someone gave a goodwill extension. | Check with whoever granted it. Never trimmed automatically. |
| `paid_ahead` | A normal-length period that starts in the future: the tenant renewed early. | Keep it. They paid for it. |

## Steps

**1. Back up the database.** Take a snapshot of the public schema first.

**2. Audit.** This step is read-only:
```bash
python manage.py audit_subscription_periods --csv periods_$(date +%F).csv
```
Read the evidence column: it shows the M-Pesa receipt or trial conversion that started each period.

**3. Decide.** Agree on the list with finance or support. Look harder at any `inflated` tenant whose evidence says "no payment at period start".

**4. Preview the trim:**
```bash
python manage.py trim_subscription_excess
```

**5. Pilot on one tenant**, then check it in the super admin and on the tenant's billing page:
```bash
python manage.py trim_subscription_excess --apply --tenant <schema> --notify
```

**6. Trim the rest:**
```bash
python manage.py trim_subscription_excess --apply --all-inflated --notify
```

**7. Keep the backup.** Each run writes `subscription_trim_backups/trim_<timestamp>.json`. Copy it off the server, because it holds billing data and is gitignored.

**8. Watch for a week.** Look at support tickets and Retention Studio churn for the trimmed tenants.

## Built-in safety

| Safeguard | Detail |
|---|---|
| Preview by default | Nothing changes without `--apply`. |
| No mass run by accident | Applying to everyone needs `--all-inflated`, and you have to type `TRIM` to confirm. |
| At least 7 days' notice | No renewal date is moved closer than `--min-notice-days` (default 7). Nobody is locked out without warning. When the correct end has already passed, the billing day becomes the notice date, so the next month is still a full month. |
| Tiny differences skipped | A gap of under `--min-excess-days` (default 2) is left alone. |
| Safe if a tenant pays mid-run | Each row is locked and re-checked. A tenant who paid in the meantime is skipped. |
| Related records stay consistent | The open billing cycle, `Tenant.subscription_expiry` and the payment's recorded `period_end` move with the trim. The payment change matters: without it, `repair_completed_subscription_payments` would extend the tenant again. Issued invoices are not changed. |
| Audit trail | Every trim and rollback is written to `AuditLog` and to the JSON backup. The backup is saved after each tenant. |
| `--notify` | Sends an SMS from the platform's own SMS account (not the tenant's gateway). It goes to the tenant owner and any notification contacts who opted in to billing messages, and explains the corrected date. |

## Undo

Preview first, then add `--apply`:
```bash
python manage.py trim_subscription_excess --rollback subscription_trim_backups/trim_<ts>.json
python manage.py trim_subscription_excess --rollback subscription_trim_backups/trim_<ts>.json --apply
```
To undo for one tenant only, add `--tenant <schema>`. The rollback skips any tenant who has renewed or been edited since the trim.

## Alternative: let them keep the days

Letting affected tenants keep the extra days is also a fair choice: they paid in good faith, and their next renewal returns to normal by itself. A middle path is to trim only the large outliers:
```bash
--min-excess-days 14
```

## Incident record (December 2026)

| | |
|---|---|
| Cause | When a tenant paid after their period had lapsed, the new period started that day but kept the old billing day. One payment could buy up to about 57 days. |
| Code fix | Commit `6b97a4d` (pushed 2 Dec 2026). |
| Found | 3 Dec 2026, by the read-only audit: 5 tenants inflated, 2 paid ahead and kept as they were. |
| Cleaned up | 3 Dec 2026, with a one-off script that previewed first, then applied with a JSON backup. Four tenants were trimmed to one month and sent an SMS. One tenant was trimmed without an SMS, by decision. One tenant's paid month had already ended, so it was given 7 days' notice instead. |

## How we stop it happening again

There are three layers, so a future change can't quietly reintroduce the bug.

1. **Prevent.** Every payment path goes through `CompanySubscription.next_period_end()`, which caps one period at 31 days (366 for yearly).
   - A late payment starts a fresh month from the payment day: `begin_new_period()`.
   - An early payment extends from the current end date.
2. **Test.** `apps/subscriptions/test_period_invariants.py` checks about 35,000 combinations of payment day, billing day and how late or early the payment was. Every late payment must buy 28–31 days from the payment day, and every early payment must add one month. Any change to the period maths that breaks this fails the tests.
3. **Detect, two ways:**
   - **When the subscription is saved:** `CompanySubscription.save()` logs an `ERROR` with a stack trace if any code writes a paid period longer than one period.
     - It never blocks the save, because a payment callback must not fail after the money has arrived.
     - A super admin deliberately setting an expiry date sets `_manual_period_override = True` and is not flagged.
   - **Daily:** the Celery beat job `audit-subscription-periods-daily` runs at 06:30 and runs the same audit.
     - It logs an `ERROR` and emails `ADMINS` if any tenant is `inflated`.
     - It never changes data.

**Rules for anyone changing billing code**
- Never set `current_period_end` directly in a payment path. Use `extend_subscription()`, `convert_from_trial()` or `begin_new_period()`.
- Manual date changes belong in the super admin flow, with `_manual_period_override = True`.
- Fixing data in production follows this runbook: audit, then preview, then apply with a backup. Never edit rows by hand in a shell.

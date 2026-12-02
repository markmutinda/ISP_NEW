# AI Assistant: Usage Limits and Paid Credits

**Status:** proposal, nothing built yet
**Goal:** make the AI Assistant a paid add-on that earns more than it costs, without blocking tenants from trying it.

---

## 1. Where we are today

- **Who can use it:** any tenant with the assistant switched on, at no charge.
- **Roles:** admin, staff, accountant, support and technician. Customers can't use it.
- **Model:** Gemini (`gemini-3-flash-preview` by default). We pay Google per token.
- **Limits that exist today.** All of these are abuse guards. None of them charge anything.

  | Limit | Default | Setting |
  |---|---|---|
  | Per user | 20 messages a minute | `AI_USER_RATE_PER_MINUTE` |
  | Per workspace | 120 messages an hour | `AI_TENANT_RATE_PER_HOUR` |
  | Per workspace | 400,000 tokens a day | `AI_TENANT_DAILY_TOKEN_BUDGET` |

- **Usage data already exists.** Every answer stores `input_tokens` and `output_tokens` on `AIMessage`. So we can work out the real cost per answer before we set prices.
- **Dashboard insights don't use Gemini.** They are worked out by our own code, cost us nothing to run, and should stay free.

**The problem:** every question a tenant asks costs us money, and nothing comes back.

---

## 2. The model: AI credits

Tenants don't understand tokens, so we sell **credits**.

| Rule | Detail |
|---|---|
| **1 credit = 1 answered question** | This covers almost every question. |
| **Heavy answers cost more** | Add 1 credit for each 10,000 tokens beyond the first 10,000. This catches long reports and many lookups in one answer. It is rare, and we show it before charging. |
| **Failed answers are free** | Errors, timeouts and "I can't access that" answers are refunded automatically. |
| **Insights stay free** | They cost us nothing, and they are what makes tenants want to ask follow-up questions. |
| **Viewing history is free** | So is deleting conversations. |

**Why credits rather than a flat monthly fee:**
- They tie what we earn to what it costs us.
- Tenants can predict their spend.
- If Google changes its prices, or we change models, we adjust how many tokens a credit covers. The prices tenants see don't have to move.

---

## 3. Our cost per answer (estimate first, then measure)

> ⚠️ The Gemini prices below are **assumptions** for planning. Check the current prices on Google's AI pricing page before launch. The model is still a preview and its price may change.

A typical answer:

| Part | Tokens |
|---|---|
| System prompt and tool definitions | ~3–5k |
| Results of the tools it ran | ~2–6k |
| The written answer | ~0.5k |
| **Total** | **~10k** |

| Item | Assumption | Cost per answer |
|---|---|---|
| Input, ~9.5k tokens | $0.50 per million | $0.0048 |
| Output, ~0.5k tokens | $3.00 per million | $0.0015 |
| **Total** | at KES 130 to the dollar | **≈ KES 0.8** |
| **Planning figure** | allowing for exchange rate, retries and the free allowance | **KES 1.00 per credit** |

**Before setting final prices**, run the assistant for 2 weeks with metering on but no charging. Then measure the real average from data we already have:

```python
from django.db.models import Avg, Sum, Count
AIMessage.objects.filter(role="assistant", created_at__gte=start).aggregate(
    answers=Count("id"), avg_in=Avg("input_tokens"), avg_out=Avg("output_tokens"),
    total_in=Sum("input_tokens"), total_out=Sum("output_tokens"))
```

Run this in each tenant schema, and keep the results on the super admin AI page (section 7).

---

## 4. Pricing (proposal)

**Target:** at least 60% gross margin on every paid credit.

### Free allowance (keeps adoption up)

| Who | What they get |
|---|---|
| Every paying tenant | **30 credits a month**, enough to see the value, not enough to run the business on |
| Trial tenants | **30 credits in total** for the whole trial |
| Existing tenants at launch | A one-off **100 bonus credits**, as goodwill for "it used to be free" |

### Monthly bundles

Bundles are charged on the normal Netily subscription invoice.

| Bundle | Price per month | Credits per month | Price per credit | Margin at KES 1 cost |
|---|---|---|---|---|
| **AI Lite** | KES 500 | 150 | 3.33 | 70% |
| **AI Pro** ⭐ | KES 1,500 | 600 | 2.50 | 60% |
| **AI Business** | KES 4,000 | 2,000 | 2.00 | 50% (volume tier) |

- Bundle credits **reset each billing cycle**.
- Up to 50% of the bundle carries over to the next month, and only for one month. This avoids "use it or lose it" anger without building up a liability.
- The Enterprise plan includes **AI Pro** at no extra charge. This makes upgrading from Starter more attractive.

### Top-ups (pay as you go, by M-Pesa STK)

| Pack | Price | Credits | Price per credit |
|---|---|---|---|
| Small | KES 250 | 60 | 4.17 |
| Medium | KES 1,000 | 300 | 3.33 |

- Top-up credits **last 12 months**.
- Top-ups are deliberately dearer per credit than bundles, so heavy users move onto a bundle.

**Order credits are used in:** free allowance first, then bundle (carried-over credits before this month's), then top-ups, oldest first.

**What we might earn**, assuming 300 tenants:

| Uptake | Monthly revenue | Gross profit |
|---|---|---|
| 15% on AI Pro, plus some top-ups | ≈ KES 70k+ | ≈ KES 45k |

---

## 5. What tenants see

1. **Credit meter** in the assistant panel header, for example "142 of 600 credits · resets 12 Jan".
   - It turns amber at 80% used and red at 95%.
2. **Usage warnings** at 80% and 100%:
   - An in-app toast.
   - An SMS or email to the tenant's **notification contacts** with billing reminders switched on. That system is already built, so we reuse it.
3. **When credits run out:**
   - Show a friendly card in the chat, never an error, for example: "You've used this month's AI credits. Top up KES 250 for 60 more, or upgrade to AI Pro."
   - It has an inline M-Pesa STK button, so the tenant never has to leave the chat.
   - A question already being answered is never cut off part-way.
4. **Who can buy:**
   - Only the `admin` role can buy or change a bundle.
   - Other staff see "Ask your admin to top up".
   - Admins also get a one-tap "Notify admin" button.
5. **Settings → AI usage page:**
   - Credits used by day and by staff member.
   - The current bundle.
   - Top-up history and receipts.
   - Optional **limits per staff member**, for example "Technicians: 50 a month each".
6. **Honest pricing:** a heavy answer shows "This answer used 2 credits" under it.

---

## 6. How enforcement works

Credit checks go into the existing gateway chain after the rate-limit checks. The existing abuse guards stay in place on top of the credits.

```
role check → kill switch / tenant flag → API key set → rate limits → reserve 1 credit → Gemini → settle (charge the actual amount, or refund on error)
```

- **Reserve, then settle:**
  - Before calling Gemini, lock the wallet row and reserve 1 credit, so two parallel requests can't overspend.
  - Afterwards, charge the actual credits used (extra credits for heavy answers), or release the reservation if the answer failed.
- **Ledger:** every change is a row in the ledger:
  - `grant` (free allowance or bonus), `bundle`, `topup`, `debit`, `refund`, `adjustment`, `expiry`.
  - The balance always equals the sum of the ledger. This is the same pattern as the SMS wallet (`TenantSMSWallet` and `SMSCreditLedger`), so the team already knows it.
- **The daily token budget stays** as a safety ceiling against runaway loops. It is not used for billing.
- **Where things live:**
  - The wallet and ledger live in the **public schema**, keyed by tenant. Billing and super admin reporting then need no queries across schemas.
  - Messages stay in the tenant schema.

### New backend pieces

| Piece | Purpose |
|---|---|
| `AICreditWallet` | One per tenant: balances by bucket and the bundle reset date |
| `AICreditLedger` | Every credit movement, with a reference and the message ID |
| `AIBundle` | Bundles the super admin can edit: name, price, credits, carry-over % |
| `AICreditTopup` | M-Pesa STK top-ups (mirrors `SMSUnitTopup`) |
| `gateway.reserve_credit()` / `settle_credit()` | Enforcement |
| Celery: `grant_monthly_ai_allowance` and `expire_ai_credits` | Run daily; each is safe to run twice |
| Renewal hook | Adds the bundle line to the NET-BILL invoice, and grants bundle credits when that invoice is paid |

### Frontend pieces

| Piece | Where |
|---|---|
| Credit meter and the out-of-credits card | The assistant panel |
| AI usage page | Settings → AI |
| Bundle picker | Subscription page, next to the plan |
| Super admin AI revenue page | Super admin, see section 7 |

---

## 7. Super admin controls

- **AI revenue dashboard:**
  - Monthly bundle revenue and top-up revenue.
  - Gemini cost, worked out as tokens × the price set in settings.
  - **Gross margin**, with an alert if it falls below 50%.
- **Usage by tenant:** credits used, cost per answer, and heavy users. Heavy users are the best people to pitch a bundle to.
- **Settings without a deploy:**
  - Credit prices, bundles, the free allowance, carry-over, and Gemini price per million tokens (input and output).
- **Grant credits** to any tenant as a goodwill or retention gesture, with a reason recorded in the ledger.
  - This also plugs straight into **Retention Studio → Gift**, as a new gift type: "AI credits".

---

## 8. Rollout

| Phase | When | What |
|---|---|---|
| **0. Measure** | 2 weeks | The meter is visible and says "Free during launch". Credits are counted but nothing is blocked. Collect the real cost per answer. |
| **1. Credits on** | After phase 0 | Free allowance, top-ups, the out-of-credits card, and 100 bonus credits for existing tenants. Announced **30 days ahead** through the changelog, which reaches notification contacts. |
| **2. Bundles** | +1 month | Bundles on the subscription invoice, and AI Pro included in Enterprise. |
| **3. Premium features** | Later | Features priced at more credits: scheduled AI reports by SMS or email, bulk drafting of messages for Retention Studio campaigns, and WhatsApp answers. |

---

## 9. Risks and how we handle them

| Risk | Mitigation |
|---|---|
| Gemini price changes, or the preview model is retired | Credits hide the change; review the margin monthly; the model list already falls back to other models |
| Exchange-rate swings | The planning cost includes headroom; the margin alert fires below 50% |
| Tenants angry that it is no longer free | 30 days' notice, 100 bonus credits, a free monthly allowance, and insights stay free |
| Abuse or scripted use | The existing rate limits and daily token ceiling stay on |
| Disputes over charges | Every debit links to the message; failed answers refund automatically |
| Tax | Kenya charges 16% VAT on digital services; bundle and top-up lines must follow the same VAT treatment as other NET-BILL lines. **Confirm with the accountant.** |

---

## 10. Measures of success

- **Paid uptake:** the share of active tenants on a bundle or buying top-ups. Target: 15% by the end of month 3.
- **Gross margin per credit:** at least 60%.
- **Free-to-paid conversion:** tenants who use up the free allowance and then buy.
- **Retention:** no rise in tenant churn after launch. Watch for this in Retention Studio.
- **Revenue per account:** the increase in average revenue per tenant.

---

## 11. Decisions needed from you

1. **Prices:** confirm bundle prices and credit amounts.
2. **Free allowance:** 30 a month, or a different number?
3. **Carry-over:** allow it at 50%, or no carry-over?
4. **Enterprise:** include AI Pro in it, or charge separately?
5. **Limits per staff member:** on by default, or opt-in?
6. **Launch date:** this sets when the 30-day notice goes out.

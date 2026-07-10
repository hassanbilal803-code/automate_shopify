# Ad Account Suspension Contingency Runbook

Day 21 `[HIGH]`. Written now, before any Meta/TikTok ad account exists
(#11 in `STATUS.md`'s BLOCKED-ON-HUMAN table) — unlike `RUNBOOK.md`'s
infra disaster-recovery drills, **this one has not been rehearsed
against a real suspension**, because there is no real ad account to
suspend yet. What's below is grounded in what this codebase actually
has built and tested (`app/services/guardrails.py`, the Operational
Rules in `CLAUDE.md`) plus general, widely-known ad-platform practice —
clearly marked apart from each other below. Treat the general-practice
sections as a first draft to re-verify against Meta Business Manager /
TikTok Business Center's actual current policies the moment #11
unblocks, not as confirmed platform policy — ad network suspension/appeal
processes change over time and vary by account history, so this
document itself needs a real rehearsal (and likely edits) once a real
account exists, the same way `RUNBOOK.md` records its own drill dates.

## Why this app is already built to make suspension a contained event, not a crisis

Three things in this codebase exist specifically to reduce single-point-
of-failure risk from one ad account going down — all pure logic, all
unit-tested today even though nothing calls them yet (Day 19's real ad
integration is what will call them):

- **Ad Account Diversification `[HIGH]`** (Operational Rules): never run
  more than ~40% of daily spend through a single ad account —
  `find_overconcentrated_ad_accounts()` in `app/services/guardrails.py`.
  If followed, no single suspension should ever remove more than ~40%
  of active spend capacity on a platform.
- **Chargeback Ratio Ceiling `[CRITICAL]`** (Operational Rules): 0.75% =
  amber alert, 1% = hard stop on new international ad spend —
  `evaluate_chargeback_ratio()`. Both payment processors *and* ad
  platforms' own account-health systems tend to act around a ~1%
  dispute rate, so staying under this ceiling is suspension-prevention
  for the ad account too, not only a Stripe/PayPal concern.
- **≥2 Business Manager/ad account structures per platform from day
  one `[CRITICAL]`** (Day 19's own requirement, not yet built). This
  runbook assumes that requirement was actually followed — if it
  wasn't, the "shift budget to the other account" step below has
  nothing to shift to, and that itself is the root-cause finding to
  report, not a gap this runbook can route around.

## Detection

Once Day 19-21 exist for real, a suspension should surface as one of:

- Meta/TikTok's API returning an auth/permission error scoped to *one*
  specific ad account id — distinguishable from a general API outage
  (which affects every account, not just one) by checking whether the
  other configured account on the same platform still responds normally.
- A sudden, complete drop in spend/impressions for one account's
  campaigns while sibling accounts keep running.
- Direct notification via the Meta Business Manager / TikTok Business
  Center UI (email + in-product banner) — this is the fastest and most
  authoritative signal available; treat API-side symptoms as a
  secondary confirmation, not the primary source of truth, since a
  malformed request or an expired token can look similar to a
  suspension in raw API error codes.

The moment Day 19-21 exist, wire detection through the same choke point
every other guardrail breach already uses:
`app.services.alerting.record_guardrail_alert(name="ad_account_suspended", severity=AlertSeverity.CRITICAL, ...)`
— see `app/services/alerting.py` and `RUNBOOK.md`'s Day 26 section for
why this is a one-line integration, not new plumbing.

## Immediate response

1. **Confirm it's actually a suspension**, not a wider platform outage
   or an expired/revoked API token on our side — check the Business
   Manager/Business Center UI directly rather than trusting an API
   error code alone.
2. **Check the last known spend split** against the 40% diversification
   rule (`find_overconcentrated_ad_accounts`). If the suspended account
   was already near or over that share, the remaining account(s) were
   designed to absorb a shift without a scramble — confirm that's still
   true given current campaign budgets, don't just assume it.
3. **Pause, don't delete**, every campaign/ad set attached to the
   suspended account. If it's reinstated after appeal, campaigns should
   be resumable, not need rebuilding from scratch.
4. **Shift active budget to the remaining compliant account(s)** on
   that platform, keeping each recipient account under the 40% share
   rule rather than concentrating everything freed up into just one —
   re-triggering the same concentration risk on a different account
   defeats the point.
5. **Start the platform's appeal process immediately** through the
   official Business Manager/Business Center flow. (General practice,
   not verified against current policy: appeals typically ask for
   business verification documents and a written explanation of the
   flagged activity — have the store's business registration and a
   plain-language summary of what the ad account was actually running
   ready before starting the appeal, rather than during it.)
6. **Do not spin up a brand-new ad account on the same Business Manager
   while the original is still under review.** (General practice, not
   verified against current policy: many platforms treat this as ban
   evasion and can escalate to suspending the entire Business Manager,
   not just the one account — verify current Meta/TikTok policy on this
   specifically before ever doing it, given how costly getting it wrong
   would be.)

## Follow-up (once the immediate response is done)

- Log the incident: which account, when detected, suspected cause,
  which campaigns were paused/redirected, and the appeal reference
  number. `guardrail_alerts` (Day 26) is the natural home for the
  detection event; the narrative incident record itself can live
  wherever this business already tracks operational incidents, whether
  that's this repo or an external tool (see `.claude`-style memory/notes
  or a Linear/Notion doc — this app doesn't currently have an internal
  incident-tracking model, and the `guardrail_alerts` table isn't a
  substitute for one — it's a detection log, not an incident narrative).
- Re-run `evaluate_chargeback_ratio` and review recent ad creative
  (Day 18's compliance filter output) for anything that might have
  triggered a policy flag, even if the account's own notice didn't cite
  a clear reason.
- Once reinstated (or once budget has fully shifted and the account is
  written off), update this runbook itself with what actually happened
  and what, if anything, was wrong or missing above — the same
  "rehearsed, not just written" principle `RUNBOOK.md` follows for
  infra incidents applies here once there's a real incident to learn from.

## What this runbook cannot do yet

It cannot be rehearsed — there is no real ad account to suspend for a
drill. It cannot cite exact current Meta/TikTok appeal-process steps
with confidence — those pages change and this document was written
without access to a real Business Manager. Both are explicitly why this
is filed as `[HIGH]`, not `[CRITICAL]`-and-blocking: it's real,
actionable preparation grounded in guardrail logic that already exists
and is tested, not a substitute for reading the actual platform
documentation when #11 unblocks.

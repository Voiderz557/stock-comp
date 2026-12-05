# Advisory holding alerts — free setup

Status: source implemented and tested locally; NOT deployed or activated. No real
Resend email or unattended production check has been verified. Existing account
holdings, trades and saved plans are unchanged.

## Behavior

- Weekday scheduled job at 22:17 UTC: 18:17 Halifax standard time, 19:17 daylight
  time. GitHub may delay jobs; this is not an intraday or emergency alert system.
- Reuses the live strategy registry and existing holding-review consensus. At
  least two AVOID signals prompt REVIEW SELL, with individual strategy reasons.
- Only completed daily closes are used. Missing/stale prices, insufficient
  history and unsupported short positions are explicitly unavailable.
- The job does not execute trades or rebuild/save a trading plan. Holdings and
  account version are rechecked when saving a review and claiming an email.
- Opt-in is required. Recipient is the currently verified sign-in email, never
  a free-form address. Emails omit balances and share quantities.
- Each portfolio has its own monitoring consent, email consent, class mutes,
  checks and alert history. In Settings → Holding alerts, clear an event
  class and save to mute future notifications. Existing history remains readable.
- The classes are sell review, change between HOLD and REVIEW SELL, a daily
  close move of at least 5% in either direction, five-session average volume
  at least twice the 20-session average, unavailable data or signals, a stale
  saved plan, and exhausted cash or gross exposure capacity. Prices must match
  the benchmark session. Where evidence is missing, the check records the gap.
- Price, volume and sell events are limited to one per ticker, class and session
  per portfolio, including across portfolio version changes. Data gaps and
  exhausted cash can remind once per check day. Stale plans use the plan ID.
  A second check of the same evidence preserves the first alert timestamp.
  History shows the source time when available, the observation time and the
  recording time. A daily bar timestamp identifies its session.
- Email remains separately opt-in and limited to sell reviews. Muting sell
  reviews also cancels pending emails. Provider acceptance means queued,
  not confirmed inbox delivery. A claimed send is never retried automatically
  after failure, interruption or uncertain network response.
- In-app polling retrieves stored results only; the GitHub job performs reviews
  even when the website is closed. Disable preferences in Settings to opt out.
- Both web clients check the public `GET /v1/config` capability
  `holding_watch_available`. Sites checks the signed-in user and ownership of
  the selected portfolio before forwarding to `/v1/holding-watch/scoped`.
  Python verifies the same scope. Opening Settings reads status. Only Save
  changes consent. A missing capability, old route, mismatched portfolio or
  unavailable service leaves the controls unavailable.
- For a current, unmuted stock alert with dated votes, eligible users can click
  **Explain with AI**. This asks the existing authorized qualitative-research
  service to compare the ticker's vote counts with current cited evidence.
  It sends only the ticker and dated counts. The service checks authorization,
  budgets and deduplication again. Scheduled checks, polling, opening Settings
  and changing preferences make zero AI requests.

## Free Resend setup

1. Create/sign in at https://resend.com/signup. Keep the Free plan. Do not add a
   payment method, enable transactional overages, or upgrade GitHub/Render.
2. Verify a sending domain you control in Resend Domains. If using bizwax.org,
   add exactly the DNS verification records Resend supplies; preserve existing
   mail records. Do not assume ownership/verification just because a name is
   entered. Use a sender on the verified domain, e.g. alerts@bizwax.org.
3. Create a sending-only API key restricted to that domain if available. Enter
   it directly into the repository's GitHub Actions secret below. Never paste
   keys in chat, source files, logs, website frontend configuration or screenshots.
4. Disable open/click tracking for this sender; the application does not need it.

Reference: https://resend.com/pricing. Free quota limits can change; exceeding a
limit should fail visibly, not trigger an upgrade. A verified sending domain is
needed for normal delivery to app users; a provider test sender is not a general
production sender.

## Deployment order (important)

1. Apply the database migrations in order, including
   `20261030160000_holding_watch.sql`, the multi-portfolio migration and
   `20261204183000_advisory_watch_events.sql`, followed by
   `20261204193000_scoped_holding_watch.sql`, before updating the API and worker.
   Pause the legacy worker before upgrading. The scoped migration checks for
   pending email under a table lock and rolls back if it finds any. Review the
   queue before retrying. Legacy preferences remain exportable, and each
   portfolio requires fresh opt-in.
2. The rollout flag `STOCK_COMP_HOLDING_WATCH_UI_ENABLED` defaults off.
   To expose the controls after rollout approval, the Python API and the Sites
   gateway must each receive the literal value `true`. A direct Python web
   client uses the Python flag. Keep
   `STOCK_COMP_HOLDING_WATCH_SCHEDULED` unset/false initially. The website must
   accurately display that scheduler setup is incomplete. Closing the UI gate
   blocks preference access. To pause the scheduler itself, turn off the
   separate Actions gate below.
3. Add private GitHub Actions secrets:
   - `STOCK_COMP_SUPABASE_URL`
   - `STOCK_COMP_SUPABASE_SECRET_KEY` (trusted server secret; never publish)
   For optional mail delivery only, configure `STOCK_COMP_RESEND_API_KEY` and
   the repository variable `STOCK_COMP_ALERT_FROM` with the verified sender.
   In-app checks only need the storage configuration.
4. Review repository Actions usage/budget before enabling. The workflow is
   `.github/workflows/holding-watch.yml`, with contents-read permission, sequential
   concurrency, a 15-minute ceiling and no paid services configured. It is gated
   by repository variable `HOLDING_WATCH_ENABLED=true`. A manual **check-setup**
   dispatch can run with the gate off. It checks storage reads and reports the
   size of the eligible batch and whether a sender is configured. It records no
   review and sends no mail. Manual **review** and scheduled runs require the gate.
   Scheduled workflows need to exist on the default
   branch. Check GitHub's inactivity and scheduling limitations.
5. On a disposable verified account, enable holding reviews in Settings. Enable
   email only for the address whose owner agreed to the test. Run the workflow
   manually using **review**. Verify a saved review and an actual received email if a sell-review
   condition exists. Do not manufacture trades or bearish holdings on the user's
   real account just to trigger mail. An empty account can verify the check path
   but cannot prove email delivery.
6. Only after verification, set backend
   `STOCK_COMP_HOLDING_WATCH_SCHEDULED=true` and redeploy. Verify the website shows
   the last check accurately. A manual review verifies the processing path.
   Activation also requires a successful schedule-triggered observation for
   this portfolio since its most recent opt-in. The API allows two hours of
   scheduling delay and carries Friday's check through the weekend. Settings
   distinguishes unconfirmed setup, awaiting a check, overdue, failed, partial
   evidence and a current check. A newer manual run cannot conceal a missed
   schedule. Sender configuration reflects the most recent worker observation.

The job processes at most 20 accounts and 50 pending emails per invocation; this
initial version is for a small deployment, not an unlimited-user service.
Missing provider configuration leaves email pending, not delivered. A timed-out
job may leave an attempted email with unknown outcome. Alert history exposes
that status instead of claiming success. Check Actions failures and last-check
age; this version does not provide an external scheduler outage notification.

## Local verification

Use only disposable databases and mocked email transport:

```powershell
.venv/Scripts/python.exe -m pytest tests/test_advisory_watch_workflow.py tests/test_holding_watch.py tests/test_account_export.py tests/test_account_deletion.py -q
cd web
node --test tests/web-facing-audit.test.mjs tests/portfolio-scope.test.mjs tests/hosted-daily-workflow.test.mjs
node node_modules/typescript/bin/tsc --noEmit --incremental false
```

The Python workflow simulation uses Node and the installed web test dependencies
to run a disposable in-memory PGlite database. It exercises authenticated
preference reads and writes, the scheduler, price changes, outages, two
portfolios and the SQL migration. It compares the paper ledger before and
after. The UI test verifies a deliberate research click, double-click suppression
and zero provider calls on render. The existing PGlite integration test
verifies deduplication, service-only writes, tenant isolation, version checks,
single email claims, opt-out, deletion cascade and unchanged portfolio/trades.
Mock provider acceptance does not establish real delivery.

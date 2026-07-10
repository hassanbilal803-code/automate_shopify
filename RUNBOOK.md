# Disaster Recovery Runbook

Day 28 [HARDENING]. This is not a speculative document — every procedure
below was rehearsed against the real app (real `docker compose stop`,
real `kill -9` on a live Celery worker process, real signed HTTP
requests) during the Day 25 failover drill. Three real bugs were found
and fixed as a direct result (see "What we found the hard way" in each
section). Re-run the drill commands at the bottom whenever this app's
infrastructure or dependency versions change materially — a runbook that
hasn't been re-rehearsed since the last major change is a document, not
a runbook.

**Scope**: this covers the three failure modes actually rehearsed —
Postgres unreachable, Redis unreachable, a Celery worker dying mid-task.
It does not cover a Shopify/Meta/Anthropic outage (those are outbound
dependencies with their own client-side retry/backoff — see
`app/core/retry.py` — a different failure shape from "our own infra died").

## How to tell something is wrong

`GET /health` is the single source of truth for infra state:

```json
{"status": "ok" | "degraded", "database": "ok" | "unreachable", "redis": "ok" | "unreachable", "environment": "..."}
```

`status: degraded` with an HTTP 503 means at least one of Postgres/Redis
failed its live check (`app/main.py`). Page/alert on this in Day 26's
observability stack once it exists; today, check it manually or via
uptime monitoring pointed at this endpoint.

---

## Postgres unreachable

### What happens automatically

- `/health` reports `"database": "unreachable"`, `"status": "degraded"`, HTTP 503.
- Both `/webhook/product-created` and `/webhook/order-created` return a
  clean `503 {"detail": "temporarily unavailable"}` for any request that
  fails after the Redis idempotency claim but before the Postgres write
  commits — **not** a raw 500 traceback.
- Shopify's own retry behavior (it retries a webhook delivery on any
  non-2xx response) means the request comes back later, and — because of
  the fix below — is processed for real at that point, not silently dropped.
- Already-running Celery tasks that need Postgres (enrichment, ad copy,
  inventory sync) fail their DB step, get caught by their own
  `_Transient*Error` handling, and retry via Celery's own backoff
  (see `app/tasks/*.py`). A sustained outage eventually exhausts a task's
  retry budget (e.g. `enrichment_max_attempts`) and the affected row is
  marked into a terminal failed state — visible via `enrichment_error` /
  equivalent columns — rather than retrying forever.

### What we found the hard way

Both webhook routes claimed the Redis idempotency key *before* writing
to Postgres, but never released it on failure. A Postgres outage between
the claim and the commit left the key poisoned for its full 24h TTL even
though nothing was processed — Shopify's retry of that exact delivery
was silently dropped as a duplicate, permanently losing the
product/order. The order-created route had a second copy of the same bug
via its fraud dedup window, which records a candidate unconditionally
before persistence — a retry would match against its own never-persisted
attempt and get incorrectly flagged as a duplicate order.

**Fixed** in `app/webhooks/shopify.py`: both routes now wrap all
post-claim processing in a try/except that calls
`release_webhook_delivery` (`app/core/idempotency.py`) and, for orders,
`remove_recorded_order` (`app/services/fraud_window.py`) before
returning the 503. Regression tests: `tests/test_webhooks_shopify.py`
(`test_product_created_db_failure_releases_idempotency_claim`,
`test_product_created_retry_after_outage_is_processed_not_dropped`,
`test_order_created_db_failure_releases_idempotency_and_fraud_window`).

### Recovery steps

1. Bring Postgres back (`docker compose start postgres` locally; in
   prod, whatever your managed-Postgres failover/restart procedure is).
2. Watch `/health` return to `"database": "ok"`.
3. Nothing else to do manually — Shopify's webhook retries and Celery's
   task retries pick back up on their own. Spot-check a few recently
   affected `products`/`orders` rows if the outage was long, but no
   backfill script exists or is needed: every write path here is either
   idempotent (`ON CONFLICT`) or was never durably committed in the
   first place.

### Residual risk

If Postgres stays down longer than Shopify's own webhook retry window
(check Shopify's current documented retry policy — it is not unlimited),
a delivery Shopify gives up on before Postgres recovers is genuinely
lost at the webhook layer with no compensating mechanism on our side.
There is no reconciliation job today that diffs Shopify's order list
against our `orders` table to catch this — a real gap, worth a Day 26/30
follow-up if outage durations become a concern.

---

## Redis unreachable

### What happens automatically

- `/health` reports `"redis": "unreachable"`, `"status": "degraded"`, HTTP 503.
- Both webhook routes return a clean `503 {"detail": "temporarily unavailable"}`
  the moment they try to claim idempotency (the very first thing either
  route does after HMAC verification) — before touching Postgres at all.
- No idempotency claim ever gets set, so there is nothing to leak or
  release — a retry once Redis is back behaves exactly like a first
  attempt.
- Claude spend-cap checks (`app/ai/spend_tracker.py`), the fraud dedup
  window, and the Day 11 inventory-sync token bucket all depend on Redis
  too — any in-flight Celery task touching these will fail the same way
  and go through its own task-level retry/backoff.

### What we found the hard way

Before the fix, a Redis outage at the idempotency-claim step raised a
bare `redis.exceptions.ConnectionError` straight through FastAPI's
default handler as an unstyled `Internal Server Error` 500 — not
incorrect exactly (Shopify still retries on any non-2xx), but
inconsistent with every other known-unavailable-dependency path in this
app, and it leaked an unstructured error body instead of the usual
`{"detail": "..."}` shape.

**Fixed** in `app/webhooks/shopify.py`: added `_claim_or_503`, which
wraps the initial `claim_webhook_delivery` call and converts any
`redis.exceptions.RedisError` into the same clean 503 used everywhere
else. Regression test:
`test_product_created_redis_unreachable_at_claim_returns_clean_503`.

### Recovery steps

1. Bring Redis back (`docker compose start redis` locally).
2. Watch `/health` return to `"redis": "ok"`.
3. Nothing else to do manually — same reasoning as the Postgres case.

### Residual risk

Same Shopify-retry-window caveat as the Postgres section above. Also:
a long Redis outage means the fraud dedup rolling window and the
inventory-sync token bucket both reset to empty once Redis comes back
(their state lived only in Redis) — this is intentional (fail open on
dedup rather than fail closed and block all orders) but means a
duplicate-order check has a blind spot for the outage window itself.

---

## Celery worker dies mid-task

### What happens automatically

- `task_acks_late=True` + `worker_prefetch_multiplier=1`
  (`app/core/celery_app.py`) mean a task is only considered "done" after
  it finishes — a worker that dies mid-task (crash, OOM-kill, `kill -9`,
  a bad deploy) never acked the message, so it's still sitting
  unconsumed on the Redis broker.
- `broker_transport_options={"visibility_timeout": ...}`
  (`CELERY_VISIBILITY_TIMEOUT_SECONDS`, default 600s) controls how long
  the broker waits before redelivering that unacked message to another
  worker. Once a fresh worker is up, the orphaned task is redelivered
  and re-executed from scratch.
- Every task's DB work happens inside one session with one commit point
  — if the worker died before that commit, nothing was persisted, so
  redelivery-from-scratch is always safe on the Postgres side. Where a
  Celery task also has to write to Redis outside that transaction (e.g.
  incrementing a failure counter), that counter uses an atomic SQL
  `UPDATE` (see below), not a read-then-write, so overlapping executions
  can't lose an update.

### What we found the hard way

Three things, discovered in this order during the drill:

1. **Un-configured visibility_timeout.** kombu's Redis transport
   defaults to 3600s (1 hour) — four times longer than this app's own
   `task_time_limit` (300s). A worker crashing mid-task would leave that
   task un-retried for up to an hour. **Fixed**: explicit
   `CELERY_VISIBILITY_TIMEOUT_SECONDS` (default 600s) — comfortably
   above `task_time_limit` so a still-legitimately-running task is never
   prematurely redelivered, but a genuinely orphaned one doesn't sit for
   an hour either.
2. **Unhandled retry-exhaustion exception.** `retry_with_backoff`
   (`app/core/retry.py`) re-raises the last `RetryableError` once it
   exhausts all attempts. Neither `ShopifyPublisher._post_graphql`
   (pre-existing Day 10 code) nor the new `HttpSupplierClient.fetch_snapshot`
   converted that into their own domain error
   (`ShopifyAdminError` / `SupplierClientError`) before letting it
   propagate — so a *sustained* outage (not a transient blip that
   recovers within the retry budget) crashed the Celery task outright
   instead of being caught by the caller's `except ShopifyAdminError` /
   `except SupplierClientError` and handled gracefully. Caught live: the
   drill's deliberately-unreachable test host surfaced the exact
   unhandled `RetryableError` traceback in the Celery worker log.
   **Fixed**: both clients now catch `RetryableError` at the
   `retry_with_backoff` call site and re-raise their own domain error.
   Regression tests: `test_persistent_5xx_exhausts_retries_and_raises_supplier_client_error`,
   `test_persistent_5xx_exhausts_retries_and_raises_shopify_admin_error`.
3. **Lost-update race on a failure counter.** With #2 fixed, a
   redelivered task racing its own still-running original invocation
   (an artifact of testing with a deliberately short visibility_timeout)
   exposed that `product_repo.record_inventory_sync_failure` did a
   read-then-write on the ORM attribute — two concurrent executions both
   read the same starting count and each wrote back count+1, silently
   losing one increment. **Fixed**: an atomic SQL
   `UPDATE ... SET x = x + 1 RETURNING x` instead. Regression test:
   `tests/test_inventory_sync_concurrency.py` fires 10 genuinely
   concurrent increments against a real row and asserts the final count
   is exactly 10.

### Recovery steps

1. Confirm the worker process is actually dead (`ps aux | grep celery`)
   and restart it (`celery -A app.core.celery_app worker --loglevel=info`).
2. Nothing else to do manually for tasks still within the
   `visibility_timeout` window — they redeliver and complete on their
   own once a worker is running again.
3. If the worker was down *longer* than `visibility_timeout`, Celery's
   own broker-side redelivery already fired once that elapsed (even
   before you noticed) — check the new worker's logs for tasks it picked
   up "cold" (a `received` log line with no corresponding recent
   `enqueue` from your own action) to confirm this happened rather than
   assuming it did.

### Residual risk

At-least-once semantics mean a task that got *partially* through its
work before being killed (e.g. it committed a Postgres write and then
died before the `.delay()` call that chains the next task) can result in
a redelivered execution doing that already-committed work again. Every
write path in this app is either idempotent (`ON CONFLICT`) or an
overwrite-in-place (safe to redo), *except* `ad_copy_repo.create_ad_copy`,
which is a plain `INSERT` — a redelivery after the row was already
committed creates a second historical row for that product. This is
accepted as benign: `ad_copy_repo.get_by_product_id` always reads the
most recent row by `id DESC`, so a stray duplicate never gets used, only
leaves a slightly noisier history. Not fixed, because doing so would
require a distributed per-delivery idempotency key on top of Celery's
own task ID — real engineering effort for a cosmetic issue, not
currently worth it.

---

## Backup & Restore

Day 6 `[CRITICAL]`: automated nightly Postgres backups with a **tested**
restore procedure -- not just a script that's never actually been run
end-to-end. This was rehearsed for real against the live local dev
database, not just written.

### What exists

- `scripts/backup_database.sh` -- runs `pg_dump` (custom format, `-Fc`)
  inside the live `postgres` docker-compose service (its image ships
  the matching client tools; this dev machine's host does not have
  `pg_dump` installed directly -- confirmed while building this).
  Writes a timestamped dump to `BACKUP_DIR` (default `./backups`,
  gitignored) and prunes dumps older than `BACKUP_RETENTION_DAYS`
  (default 14).
- `scripts/restore_database.sh <dump_file> <target_db_name>` -- restores
  a dump into an **explicitly named target database**, never the live
  primary by default. There is no "just restore over prod" shortcut on
  purpose; a restore drill and a genuine disaster recovery both want a
  deliberately-chosen target, not an implicit one a forgotten flag could
  turn into a destructive default.
- `.github/workflows/nightly-backup.yml` -- the scheduling half (daily
  cron). Currently a documented no-op: it needs a `PRODUCTION_DATABASE_URL`
  repo secret that doesn't exist yet, because there is no production
  Postgres instance yet (this app only runs against local docker-compose
  Postgres today). Every scheduled run logs exactly why it skipped
  rather than silently doing nothing or failing opaquely.

### What was actually rehearsed

1. Ran `scripts/backup_database.sh` against the real live dev database
   (64 products, several other tables) -- produced a real 32K custom-format
   dump in seconds.
2. Ran `scripts/restore_database.sh` with that dump into a fresh scratch
   database (`shopify_automation_restore_drill`), created automatically
   by the script.
3. Compared row counts (`products`, `orders`, `guardrail_alerts`) between
   the original and restored databases -- exact match.
4. Compared actual row *content* (not just counts) for a sample of
   `products` rows, plus the `alembic_version` table -- exact match,
   confirming custom Postgres enum types and the migration state both
   survived the round trip, not just plain scalar columns.
5. Dropped the scratch database, deleted the drill's dump file.

### Residual risk / follow-up

- **Storage**: the GitHub Actions workflow currently uploads to a GH
  Actions artifact, which expires and isn't meant as durable backup
  storage -- swap for S3/GCS/a dedicated backup service once real
  production infrastructure exists.
- **Scheduling location**: backups currently run via `docker compose exec`,
  which assumes this exact local-dev topology. Against a real managed
  Postgres instance (RDS, Cloud SQL, etc.), either point `pg_dump`
  directly at that instance's connection string, or use the managed
  provider's own native automated-backup feature -- either way, the
  restore half here still serves as the actual tested-restore
  verification, regardless of which mechanism produced the dump.
- **Point-in-time recovery** was not rehearsed (only a full logical
  dump/restore) -- a managed provider's native continuous backup/PITR
  feature is the more typical real-world answer for that once one exists.

## Known limits not yet rehearsed

- **Sustained Shopify/Meta/Anthropic outages** — different failure
  class (an *outbound* dependency, not our own infra); each client
  already has its own retry/backoff (`app/core/retry.py`,
  `anthropic` SDK's built-in retries) but a multi-hour sustained outage
  of any of these hasn't been drilled the way Postgres/Redis/Celery were.
- **Postgres/Redis outage during an active database migration**
  (`alembic upgrade`) — not tested; a migration failing partway through
  is its own class of incident distinct from a runtime outage.
- **The fraud dedup rolling window's unbounded size within its 10-minute
  time window** — found during the Day 25 launch-volume stress test
  (not this drill), documented in `STATUS.md`. Not a correctness bug,
  but a real latency characteristic under sustained high order volume,
  flagged as a Day 26 [HARDENING] watch item.

## Re-running this drill

```bash
# 1. Postgres outage
docker compose stop postgres
curl -s http://127.0.0.1:8000/health   # expect degraded/503
# ... send a signed webhook request, expect a clean 503 ...
docker compose start postgres
# ... resend the identical delivery, expect it to process for real ...

# 2. Redis outage
docker compose stop redis
curl -s http://127.0.0.1:8000/health   # expect degraded/503
# ... send a signed webhook request, expect a clean 503 (not a raw 500) ...
docker compose start redis

# 3. Celery worker killed mid-task
# Point AUTODS_API_BASE_URL at an unreachable host (e.g. 10.255.255.1),
# enqueue app.tasks.inventory_sync_tasks.sync_single_product_inventory
# for a real product, `kill -9` the worker process while it's retrying,
# restart the worker, confirm the task redelivers and completes cleanly.

# 4. Backup & restore
./scripts/backup_database.sh
./scripts/restore_database.sh ./backups/<the dump file above> shopify_automation_restore_drill
# ... compare row counts and sample row content between the original and
# restored databases, then clean up: ...
docker compose exec -T postgres psql -U postgres -d postgres -c "DROP DATABASE shopify_automation_restore_drill;"
```

Full pytest coverage of every fix above lives in
`tests/test_webhooks_shopify.py`, `tests/test_supplier_client.py`,
`tests/test_shopify_admin.py`, and
`tests/test_inventory_sync_concurrency.py` — `pytest -v` is the fast,
non-destructive way to confirm none of this has regressed; the manual
steps above are for confirming the *live* behavior, which mocked tests
structurally cannot.

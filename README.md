# Shopify Dual-Market Automation

Production-grade Pakistan-domestic + international Shopify automation.
See `CLAUDE.md` for the full roadmap and operating rules, `STATUS.md` for
current build status and what's blocked on human action, and
`RUNBOOK.md` for what to do when Postgres, Redis, or a Celery worker dies.

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # fill in what you have; leave the rest blank

docker compose up -d   # postgres + redis
alembic upgrade head   # create/update the schema

pytest -v
uvicorn app.main:app --reload

# In a separate terminal, to actually process enqueued products (Day 8-10)
# and WhatsApp sends (Day 13/14):
celery -A app.core.celery_app worker --loglevel=info

# In a separate terminal, to run the scheduled WhatsApp transcript
# retention purge (Day 14 [HIGH] / P0.4) -- otherwise it's defined but never fires:
celery -A app.core.celery_app beat --loglevel=info
```

`GET /health` checks live Postgres and Redis connectivity. Without the
Celery worker running, `/webhook/product-created` still accepts and persists
products, but they stay `pending_enrichment` forever — nothing dequeues them.
Same for `/webhook/order-created` with `whatsapp_opt_in` — the order still
gets created and fraud-checked, but the Confirm/Cancel template never sends.

## Layout

```
app/
  core/          config, secrets loading, security (HMAC), redis/db clients, celery app, retry helper
  models/        SQLAlchemy models (products, orders, RTO blacklist)
  schemas/       Pydantic contracts (e.g. AI enrichment output)
  services/      pure business logic — pricing, fraud/dedup, guardrails, quality filters
  repositories/  DB access for the pipeline (product/order/blacklist), the only layer that touches SQLAlchemy sessions
  ai/            business-logic AI features (enrichment, ad copy, conversation replies) + spend-cap tracking
  integrations/  outbound third-party API clients (Shopify Admin GraphQL); integrations/ai/ holds the
                 provider-agnostic AI abstraction (currently Google Gemini; see app/integrations/ai/base.py)
  tasks/         Celery task orchestration (webhook -> enrich -> price -> publish)
  webhooks/      inbound HTTP routes (Shopify, WhatsApp) + payload-mapping helpers
tests/           mirrors app/, one test module per source module
```

`services/`, `schemas/`, and `webhooks/*_mapping.py` are deliberately free
of I/O — they're pure functions/models so the financial, fraud, and
payload-parsing logic is unit-testable without mocking Postgres, Redis, or
any external API. `repositories/` is the only layer that runs real SQL, and
`tests/test_repositories.py` runs against a real Postgres (self-skips
without one; CI always has one).

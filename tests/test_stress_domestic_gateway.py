"""
Day 16: Sandboxed Domestic Gateway Stress Testing.

Unlike the rest of the suite (which fakes Redis/DB at the boundary so the
HMAC/routing/payload-parsing logic can be tested without live infra),
these tests fire real *concurrent* requests at the actual FastAPI app
object via `httpx.ASGITransport` -- no real HTTP socket, but the full
ASGI stack, real Postgres, and real Redis. The point is to catch races
that only show up under genuine concurrency (e.g. two near-simultaneous
duplicate checkouts), which sequential TestClient calls structurally
cannot reveal.

Self-skips without a live Postgres/Redis, same as tests/test_repositories.py.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import random
import uuid
from collections import Counter

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

SHOPIFY_SECRET = "stress-test-shopify-secret"
DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/shopify_automation"

# These tests commit real rows to a real Postgres/Redis (that's the point --
# see the module docstring) rather than rolling back like
# tests/test_repositories.py, so every identifier is namespaced per run to
# stay safe to re-run without colliding with a previous run's leftover data.
_RUN_SUFFIX = random.randint(10_000, 99_999)
# A short numeric suffix on an otherwise-fixed address string isn't enough
# to drop Levenshtein similarity below the fraud engine's 0.85 threshold
# against a leftover row from a previous run within the same 10-minute
# window (measured: ~0.85, right on the boundary) -- a high-entropy random
# token dominating the string is what actually guarantees low similarity.
_RUN_TOKEN = uuid.uuid4().hex[:12]


def _stress_address(label: str) -> str:
    return f"{_RUN_TOKEN} {label}"


def _stress_phone(scenario_offset: int, i: int) -> str:
    """An 11-digit `03...` Pakistani-format number, unique per (scenario, run, i)."""
    return f"03{_RUN_SUFFIX:05d}{scenario_offset}{i:02d}"[:11]


def _stress_order_id(scenario_offset: int, i: int) -> int:
    return 8_000_000_000 + _RUN_SUFFIX * 1_000 + scenario_offset * 100 + i


def _stress_webhook_id(name: str, i: int) -> str:
    return f"stress-{name}-{_RUN_SUFFIX}-{i}-{uuid.uuid4().hex[:6]}"


pytestmark = pytest.mark.asyncio


def _sign(body: bytes, secret: str = SHOPIFY_SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


async def _insert_blacklist_entry(phone: str) -> None:
    engine = create_async_engine(DATABASE_URL)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO rto_blacklist_entries (normalized_phone, reason, rto_count) "
                    "VALUES (:phone, 'stress test', 1) ON CONFLICT (normalized_phone) DO NOTHING"
                ),
                {"phone": phone},
            )
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def app_client(monkeypatch):
    """
    Sets real env vars, verifies live Postgres/Redis are reachable (else
    skips), clears every `lru_cache`'d singleton the app depends on so
    they're rebuilt against *this* test's event loop (pytest-asyncio gives
    each test function a fresh loop; asyncpg/redis.asyncio connections
    are bound to the loop that created them -- reusing one from a
    different test's loop raises confusing "attached to a different
    loop" errors, not a clean failure), and returns an httpx.AsyncClient
    wired directly to the FastAPI app via ASGI transport.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/shopify_automation")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("SHOPIFY_WEBHOOK_SECRET", SHOPIFY_SECRET)

    from app.core.config import get_settings
    from app.core.db import get_engine, get_sessionmaker
    from app.core.redis_client import get_redis

    get_settings.cache_clear()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    get_redis.cache_clear()

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        pytest.skip(f"no live Postgres reachable at {settings.database_url}: {exc}")
    await engine.dispose()

    import app.tasks.product_pipeline as pipeline_module
    import app.tasks.whatsapp_tasks as whatsapp_tasks_module

    monkeypatch.setattr(pipeline_module.process_product_created, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(whatsapp_tasks_module.send_order_confirmation_template, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(whatsapp_tasks_module.send_order_state_ack, "delay", lambda *a, **kw: None)

    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://stress-test") as client:
        yield client

    get_settings.cache_clear()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    get_redis.cache_clear()


def _order_body(order_id: int, *, phone: str, address1: str, city: str = "Lahore", currency: str = "PKR") -> bytes:
    return json.dumps(
        {
            "id": order_id,
            "currency": currency,
            "total_price": "1500",
            "customer": {"phone": phone},
            "shipping_address": {"address1": address1, "city": city, "phone": phone},
        }
    ).encode()


class TestConcurrentDuplicateWebhookDelivery:
    async def test_only_one_of_n_concurrent_identical_deliveries_is_processed(self, app_client):
        """
        Simulates Shopify retrying the same webhook delivery multiple
        times in quick succession (its documented behavior on anything
        short of a fast 2xx) -- all N carry the same X-Shopify-Webhook-Id.
        Exactly one may process; every other must come back
        `duplicate_ignored`, even when they race each other.
        """
        body = json.dumps(
            {
                "id": _stress_order_id(1, 0),
                "title": "Stress Test Widget",
                "product_type": "home",
                "tags": "market:international",
                "images": [{"src": "https://cdn.example.com/x.jpg"}],
                "variants": [{"price": "5.00"}],
            }
        ).encode()
        headers = {
            "X-Shopify-Hmac-Sha256": _sign(body),
            "X-Shopify-Webhook-Id": _stress_webhook_id("dup-delivery", 0),
            "Content-Type": "application/json",
        }

        responses = await asyncio.gather(
            *[app_client.post("/webhook/product-created", content=body, headers=headers) for _ in range(20)]
        )

        statuses = [r.json()["status"] for r in responses]
        assert statuses.count("accepted") == 1
        assert statuses.count("duplicate_ignored") == 19


class TestConcurrentFraudDetection:
    async def test_concurrent_blacklisted_phone_orders_all_flagged(self, app_client):
        """
        The blacklist check reads an already-committed Postgres table at
        request time (no read-modify-write race like the dedup window
        below) -- every concurrent request should independently and
        correctly see HIGH_RISK_HOLD.
        """
        phone = _stress_phone(2, 0)
        from app.services.fraud import normalize_pakistani_phone

        await _insert_blacklist_entry(normalize_pakistani_phone(phone))

        bodies_and_ids = [
            (
                _order_body(_stress_order_id(2, i), phone=phone, address1=_stress_address(f"unique address {i}")),
                _stress_webhook_id("blacklist", i),
            )
            for i in range(15)
        ]

        async def _post(body, webhook_id):
            headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": webhook_id}
            return await app_client.post("/webhook/order-created", content=body, headers=headers)

        responses = await asyncio.gather(*[_post(b, w) for b, w in bodies_and_ids])
        risk_tags = [r.json()["risk_tag"] for r in responses]

        assert all(tag == "high_risk_hold" for tag in risk_tags)

    async def test_concurrent_near_duplicate_orders_from_same_customer(self, app_client):
        """
        N concurrent checkouts, same phone, near-identical (not identical)
        addresses, all within the same instant -- simulates a customer's
        multiple rapid double-clicks on a slow checkout page, or a retry
        storm. At least one must be flagged as a duplicate of another;
        exactly how many the Redis rolling window catches under true
        concurrency (a read-then-write pair, not a single atomic op) is
        the thing this test measures rather than assumes.
        """
        phone = _stress_phone(3, 0)
        bodies_and_ids = [
            (
                _order_body(
                    _stress_order_id(3, i),
                    phone=phone,
                    address1=_stress_address("House 12 Street 5 DHA Phase 2 Lahore"),
                ),
                _stress_webhook_id("neardup", i),
            )
            for i in range(10)
        ]

        async def _post(body, webhook_id):
            headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": webhook_id}
            return await app_client.post("/webhook/order-created", content=body, headers=headers)

        responses = await asyncio.gather(*[_post(b, w) for b, w in bodies_and_ids])
        risk_tags = [r.json()["risk_tag"] for r in responses]

        assert risk_tags.count("high_risk_hold") >= 1, (
            "expected at least one concurrent near-duplicate order to be caught; "
            f"got risk tags: {risk_tags}"
        )


class TestConcurrentMixedValidAndMalformed:
    async def test_malformed_orders_dont_affect_valid_ones_under_concurrency(self, app_client):
        valid_bodies = [
            (
                _order_body(
                    _stress_order_id(4, i), phone=_stress_phone(4, i), address1=_stress_address(f"valid address {i}")
                ),
                _stress_webhook_id("valid", i),
            )
            for i in range(8)
        ]
        malformed_bodies = [
            (
                json.dumps(
                    {"id": _stress_order_id(4, 90 + i), "currency": "PKR", "customer": {}, "shipping_address": {}}
                ).encode(),
                _stress_webhook_id("malformed", i),
            )
            for i in range(8)
        ]

        async def _post(body, webhook_id):
            headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": webhook_id}
            return await app_client.post("/webhook/order-created", content=body, headers=headers)

        all_requests = [(_post(b, w), "valid") for b, w in valid_bodies] + [
            (_post(b, w), "malformed") for b, w in malformed_bodies
        ]
        results = await asyncio.gather(*[coro for coro, _ in all_requests])

        for (_, kind), response in zip(all_requests, results):
            if kind == "valid":
                assert response.status_code == 200, response.text
            else:
                assert response.status_code == 400, response.text


class TestFullOrderLifecycle:
    async def test_create_confirm_then_rto_full_lifecycle(self, app_client):
        """
        Day 16 [HIGH]: extend the simulation to a full order lifecycle,
        including the not-yet-webhook-triggered RTO/return path (Day 22's
        courier integration is BLOCKED-ON-HUMAN, so RTO is driven directly
        through app.services.rto_financial here rather than through a
        real courier webhook -- see that module's docstring).
        """
        order_id = _stress_order_id(5, 0)
        phone = _stress_phone(5, 0)
        body = _order_body(order_id, phone=phone, address1=_stress_address("full lifecycle test address"))
        headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": _stress_webhook_id("lifecycle", 0)}
        response = await app_client.post("/webhook/order-created", content=body, headers=headers)
        assert response.status_code == 200
        assert response.json()["risk_tag"] == "clear"

        from decimal import Decimal

        from app.core.db import get_sessionmaker
        from app.repositories import blacklist_repo, order_repo
        from app.services import rto_financial
        from app.services.fraud import normalize_pakistani_phone

        async with get_sessionmaker()() as session:
            order = await order_repo.get_by_shopify_order_id(session, str(order_id))
            assert order is not None
            assert order.status.value == "pending_confirmation"

            await order_repo.mark_confirmed(session, order)
            await session.commit()
            assert order.status.value == "confirmed"

            await rto_financial.apply_rto_to_order(session, order, rto_penalty=Decimal("200"))
            await session.commit()
            assert order.status.value == "rto"
            assert order.rto_penalty == Decimal("200")

            phones = await blacklist_repo.get_all_normalized_phones(session)
            assert normalize_pakistani_phone(phone) in phones


class TestFullVolumeConcurrentLaunch:
    async def test_50_domestic_and_50_international_orders_concurrently(self, app_client):
        """
        Day 25: the roadmap's actual target launch volume -- "50
        simultaneous global + 50 domestic orders" -- fired as one single
        wave, both markets interleaved together (not run as two separate
        50-request batches), matching "simultaneous" literally. Every
        order is from a distinct customer with a distinct address, so
        none of them should trip the Day 12 fraud engine's near-duplicate
        detection -- Day 16 already proved the dedup window correctly
        catches genuine near-duplicates at a smaller scale; this proves
        it doesn't *false-positive* on 100 genuinely unrelated orders
        landing in the same instant, and that nothing gets silently
        dropped or double-counted once Postgres/Redis connection pool
        contention becomes real (rather than theoretical) at this volume.
        """
        # Day 16's fix already established why: a trailing loop index
        # (e.g. "...address 5" vs "...address 42") is NOT enough entropy
        # to keep Levenshtein similarity below the fraud engine's 0.85
        # threshold when the rest of a ~40-character string is identical
        # -- measured at ~0.95 for exactly that pattern. Each address
        # here gets its own high-entropy random component so 100
        # genuinely distinct customers don't look like near-duplicates
        # of each other.
        domestic_bodies_and_ids = [
            (
                _order_body(
                    _stress_order_id(6, i),
                    phone=_stress_phone(6, i),
                    address1=_stress_address(f"domestic launch address {uuid.uuid4().hex}"),
                    currency="PKR",
                ),
                _stress_webhook_id("launch-domestic", i),
            )
            for i in range(50)
        ]
        international_bodies_and_ids = [
            (
                _order_body(
                    _stress_order_id(7, i),
                    phone=_stress_phone(7, i),
                    address1=_stress_address(f"international launch address {uuid.uuid4().hex}"),
                    currency="USD",
                ),
                _stress_webhook_id("launch-intl", i),
            )
            for i in range(50)
        ]

        async def _post(body, webhook_id):
            headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": webhook_id}
            return await app_client.post("/webhook/order-created", content=body, headers=headers)

        # Interleaved, not batched-then-batched: zip the two 50-lists
        # together so the single asyncio.gather below actually fires
        # domestic and international requests interspersed with each
        # other, the way real simultaneous traffic from both markets
        # would arrive -- not 50 of one market completing before the
        # other 50 are even issued.
        interleaved = [
            item
            for pair in zip(domestic_bodies_and_ids, international_bodies_and_ids)
            for item in pair
        ]

        responses = await asyncio.gather(*[_post(b, w) for b, w in interleaved])

        failed = [r for r in responses if r.status_code != 200]
        assert not failed, f"{len(failed)}/100 requests did not return 200: {[r.text for r in failed[:3]]}"

        risk_tags = [r.json()["risk_tag"] for r in responses]
        assert risk_tags.count("clear") == 100, (
            f"expected all 100 distinct concurrent orders to be risk-clear, got: {dict(Counter(risk_tags))}"
        )

        # Confirm every order actually landed exactly once (no silent
        # drop, no duplicate row) with the market correctly inferred
        # from currency, even under this volume of concurrent writes.
        from app.core.db import get_sessionmaker
        from app.repositories import order_repo

        async with get_sessionmaker()() as session:
            for i in range(50):
                sid = str(_stress_order_id(6, i))
                order = await order_repo.get_by_shopify_order_id(session, sid)
                assert order is not None, f"domestic order {sid} missing after concurrent launch-volume wave"
                assert order.market.value == "pakistan_domestic"
                assert order.status.value == "pending_confirmation"

            for i in range(50):
                sid = str(_stress_order_id(7, i))
                order = await order_repo.get_by_shopify_order_id(session, sid)
                assert order is not None, f"international order {sid} missing after concurrent launch-volume wave"
                assert order.market.value == "international"
                assert order.status.value == "pending_confirmation"

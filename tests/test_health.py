"""
Day 6: /health route tests. Uses monkeypatch to simulate DB/Redis
up/down rather than requiring live services in CI's unit-test job —
the docker-compose stack is exercised separately in the integration/
stress-test pass (Day 16 / Day 25), not here.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    from app.main import app

    return TestClient(app)


def test_health_reports_ok_when_dependencies_up(client, monkeypatch):
    import app.main as main_module

    async def fake_db_ok():
        return True

    class FakeRedis:
        async def ping(self):
            return True

    monkeypatch.setattr(main_module, "check_database_connection", fake_db_ok)
    monkeypatch.setattr(main_module, "get_redis", lambda: FakeRedis())

    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["redis"] == "ok"


def test_health_reports_degraded_when_db_down(client, monkeypatch):
    import app.main as main_module

    async def fake_db_down():
        return False

    class FakeRedis:
        async def ping(self):
            return True

    monkeypatch.setattr(main_module, "check_database_connection", fake_db_down)
    monkeypatch.setattr(main_module, "get_redis", lambda: FakeRedis())

    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["database"] == "unreachable"


def test_health_reports_degraded_when_redis_down(client, monkeypatch):
    import app.main as main_module

    async def fake_db_ok():
        return True

    class FakeRedisDown:
        async def ping(self):
            raise ConnectionError("refused")

    monkeypatch.setattr(main_module, "check_database_connection", fake_db_ok)
    monkeypatch.setattr(main_module, "get_redis", lambda: FakeRedisDown())

    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["redis"] == "unreachable"

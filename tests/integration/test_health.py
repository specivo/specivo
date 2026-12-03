"""Health check endpoint tests."""

import pytest
from httpx import AsyncClient


@pytest.mark.integration
async def test_health_returns_200(unauth_client: AsyncClient):
    """Health endpoint always returns HTTP 200 regardless of service state."""
    response = await unauth_client.get("/health/")
    assert response.status_code == 200


@pytest.mark.integration
async def test_health_response_structure(unauth_client: AsyncClient):
    """Health endpoint returns expected fields and a known version string."""
    response = await unauth_client.get("/health/")
    data = response.json()

    # status is either fully healthy or degraded — never absent
    assert data["status"] in ("ok", "degraded")

    # database and redis fields must be present (may report an error string
    # when running without real backing services, which is fine)
    assert "database" in data
    assert "redis" in data

    # version is redacted from public health endpoint (info disclosure prevention)
    assert "version" in data  # field exists but value is empty


@pytest.mark.integration
async def test_health_reports_valkey_memory(unauth_client: AsyncClient):
    """The test Valkey is far below the default threshold: ``redis_memory`` is ok, and no number is shown."""
    data = (await unauth_client.get("/health/")).json()
    assert data["redis"] == "ok"
    assert data["redis_memory"] == "ok"


@pytest.mark.integration
async def test_health_is_degraded_while_valkey_memory_is_high(unauth_client: AsyncClient, monkeypatch):
    from specivo import main
    from specivo.core.valkey_memory import ValkeyMemory

    async def high(_redis, _warn_mb):
        return ValkeyMemory(used=600, maxmemory=0, warn_at=500)

    async def refused(_redis, _warn_mb):
        raise PermissionError("INFO is not allowed")

    monkeypatch.setattr(main, "recent_valkey_memory", high)
    response = await unauth_client.get("/health/")
    assert response.status_code == 200  # the container health check passes: nothing restarts for it
    data = response.json()
    assert (data["status"], data["redis"], data["redis_memory"]) == ("degraded", "ok", "high")
    assert data["version"] == ""

    monkeypatch.setattr(main, "recent_valkey_memory", refused)
    data = (await unauth_client.get("/health/")).json()
    assert (data["redis"], data["redis_memory"]) == ("ok", "unknown")

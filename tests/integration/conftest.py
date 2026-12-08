"""Integration fixtures: the local Compose Postgres (owner) and PgBouncer (nexus_app).

Run after ``docker compose ... up -d postgres pgbouncer`` and ``python -m nexus.store.migrate``
with ``NEXUS_OWNER_DATABASE_URL`` (owner, direct) and ``NEXUS_DATABASE_URL`` (nexus_app through
PgBouncer in transaction mode) and ``NEXUS_ADMIN_DATABASE_URL`` (nexus_admin,
direct). Skipped when any is unset. Every test creates its own
random tenants and removes its rows afterwards.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import pytest

from nexus.store.db import Database

OWNER_URL = os.environ.get("NEXUS_OWNER_DATABASE_URL")
APP_URL = os.environ.get("NEXUS_DATABASE_URL")
ADMIN_URL = os.environ.get("NEXUS_ADMIN_DATABASE_URL")

INTEGRATION_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    missing = not (OWNER_URL and APP_URL and ADMIN_URL)
    if missing and os.environ.get("NEXUS_REQUIRE_INTEGRATION") == "1":
        # The M1 gate and CI must not pass by silently skipping the database suites.
        msg = "NEXUS_REQUIRE_INTEGRATION=1 but the database URLs (owner, app, admin) are not set"
        raise pytest.UsageError(msg)
    skip = pytest.mark.skip(
        reason="NEXUS_DATABASE_URL / NEXUS_OWNER_DATABASE_URL / NEXUS_ADMIN_DATABASE_URL not set"
    )
    for item in items:
        if item.path.is_relative_to(INTEGRATION_DIR):
            item.add_marker(pytest.mark.integration)
            if missing:
                item.add_marker(skip)


@dataclass
class Tenants:
    a: uuid.UUID
    b: uuid.UUID
    project_a: uuid.UUID
    project_b: uuid.UUID


@pytest.fixture
async def owner() -> AsyncIterator[asyncpg.Connection]:
    assert OWNER_URL
    connection = await asyncpg.connect(OWNER_URL)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture
async def database() -> AsyncIterator[Database]:
    assert APP_URL
    database = await Database.connect(APP_URL, min_size=1, max_size=4)
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def admin_database() -> AsyncIterator[Database]:
    """The control-plane role (nexus_admin, direct): the only role that may change policy."""
    assert ADMIN_URL
    database = await Database.connect(ADMIN_URL, min_size=1, max_size=4)
    try:
        yield database
    finally:
        await database.close()


TENANT_TABLES = (
    "budget_reservation",
    "budget",
    "rate_limit",
    "shadow_policy",
    "route_active",
    "route",
    "routing_decision",
    "request_log",
    "price",
    "model_deployment",
    "api_key",
    "project",
    "admin_credential",
)


@pytest.fixture
async def tenants(owner: asyncpg.Connection) -> AsyncIterator[Tenants]:
    t = Tenants(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    for tenant, project in ((t.a, t.project_a), (t.b, t.project_b)):
        await owner.execute(
            "INSERT INTO nexus.tenant (id, name) VALUES ($1, $2)", tenant, f"test-{tenant}"
        )
        await owner.execute(
            "INSERT INTO nexus.project (id, tenant_id, name) VALUES ($1, $2, 'p')", project, tenant
        )
    try:
        yield t
    finally:
        for tenant in (t.a, t.b):
            await owner.execute(
                "DELETE FROM nexus.price WHERE deployment_id IN "
                "(SELECT id FROM nexus.model_deployment WHERE tenant_id = $1)",
                tenant,
            )
            for table in TENANT_TABLES:
                if table != "price":
                    await owner.execute(f"DELETE FROM nexus.{table} WHERE tenant_id = $1", tenant)
            await owner.execute("DELETE FROM nexus.tenant WHERE id = $1", tenant)

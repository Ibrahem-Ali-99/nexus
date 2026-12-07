"""Apply migrations and the versioned seed file as the schema owner.

Usage: ``uv run python -m nexus.store.migrate [--seed deploy/seed/registry.json]``

Needs ``NEXUS_OWNER_DATABASE_URL`` (owner role) and ``NEXUS_APP_DB_PASSWORD`` (the password the
request-serving role ``nexus_app`` gets). Each migration file runs once, in its own
transaction, and is recorded with its SHA-256 so an edited migration is detected.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from datetime import datetime
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

import asyncpg

from nexus.config import Settings

MIGRATIONS_PACKAGE = "nexus.store.migrations"
APP_ROLE = "nexus_app"


def migration_files() -> list[tuple[str, str]]:
    files = resources.files(MIGRATIONS_PACKAGE)
    return sorted(
        (entry.name, entry.read_text(encoding="utf-8"))
        for entry in files.iterdir()
        if entry.name.endswith(".sql")
    )


async def ensure_app_role(connection: asyncpg.Connection, password: str) -> None:
    exists = await connection.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", APP_ROLE)
    literal = await connection.fetchval("SELECT quote_literal($1)", password)
    verb = "ALTER" if exists else "CREATE"
    # Identifier is a constant; the password is quoted by the server.
    await connection.execute(
        f"{verb} ROLE {APP_ROLE} WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
        f"NOCREATEROLE PASSWORD {literal}"
    )


async def apply_migrations(connection: asyncpg.Connection) -> list[str]:
    await connection.execute(
        "CREATE TABLE IF NOT EXISTS public.nexus_schema_migrations ("
        " name text PRIMARY KEY, sha256 text NOT NULL,"
        " applied_at timestamptz NOT NULL DEFAULT now())"
    )
    applied = {
        r["name"]: r["sha256"]
        for r in await connection.fetch("SELECT name, sha256 FROM public.nexus_schema_migrations")
    }
    newly: list[str] = []
    for name, sql in migration_files():
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        if name in applied:
            if applied[name] != digest:
                msg = f"migration {name} changed after it was applied"
                raise RuntimeError(msg)
            continue
        async with connection.transaction():
            await connection.execute(sql)
            await connection.execute(
                "INSERT INTO public.nexus_schema_migrations (name, sha256) VALUES ($1, $2)",
                name,
                digest,
            )
        newly.append(name)
    return newly


async def apply_seed(connection: asyncpg.Connection, seed: dict[str, Any]) -> None:
    """Idempotent upsert of tenants, projects, global deployments and prices."""
    async with connection.transaction():
        for tenant in seed.get("tenants", []):
            await connection.execute(
                "INSERT INTO nexus.tenant (id, name, classification_floor, allowed_regions)"
                " VALUES ($1, $2, $3, $4) ON CONFLICT (id) DO UPDATE SET"
                " name = EXCLUDED.name, classification_floor = EXCLUDED.classification_floor,"
                " allowed_regions = EXCLUDED.allowed_regions",
                tenant["id"],
                tenant["name"],
                tenant.get("classification_floor", "public"),
                tenant.get("allowed_regions", []),
            )
            for project in tenant.get("projects", []):
                await connection.execute(
                    "INSERT INTO nexus.project (id, tenant_id, name) VALUES ($1, $2, $3)"
                    " ON CONFLICT (id) DO NOTHING",
                    project["id"],
                    tenant["id"],
                    project["name"],
                )
        for d in seed.get("deployments", []):
            await connection.execute(
                "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider,"
                " upstream_model, endpoint, api_key_env, privacy_tier, tier_attested_by, region,"
                " context_window, max_output_tokens, capabilities, allow_private_network,"
                " enabled) VALUES ($1, NULL, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,"
                " $13, $14) ON CONFLICT (id) DO UPDATE SET alias = EXCLUDED.alias,"
                " provider = EXCLUDED.provider, upstream_model = EXCLUDED.upstream_model,"
                " endpoint = EXCLUDED.endpoint, api_key_env = EXCLUDED.api_key_env,"
                " privacy_tier = EXCLUDED.privacy_tier,"
                " tier_attested_by = EXCLUDED.tier_attested_by, region = EXCLUDED.region,"
                " context_window = EXCLUDED.context_window,"
                " max_output_tokens = EXCLUDED.max_output_tokens,"
                " capabilities = EXCLUDED.capabilities,"
                " allow_private_network = EXCLUDED.allow_private_network,"
                " enabled = EXCLUDED.enabled",
                d["id"],
                d["alias"],
                d["provider"],
                d["upstream_model"],
                d["endpoint"],
                d.get("api_key_env"),
                d.get("privacy_tier", "public"),
                d.get("tier_attested_by"),
                d["region"],
                d["context_window"],
                d["max_output_tokens"],
                d.get("capabilities", []),
                d.get("allow_private_network", False),
                d.get("enabled", True),
            )
            for price in d.get("prices", []):
                await connection.execute(
                    "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok,"
                    " output_per_mtok, cached_input_per_mtok, reasoning_per_mtok)"
                    " VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING",
                    d["id"],
                    datetime.fromisoformat(price["effective_from"]),
                    Decimal(price["input_per_mtok"]),
                    Decimal(price["output_per_mtok"]),
                    _decimal_or_none(price.get("cached_input_per_mtok")),
                    _decimal_or_none(price.get("reasoning_per_mtok")),
                )


def _decimal_or_none(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


class OwnerRoleError(Exception):
    """The migration role cannot own an RLS-forced schema correctly."""


async def check_owner_role(connection: asyncpg.Connection) -> None:
    """The owner must bypass RLS: ``auth_lookup`` (SECURITY DEFINER) and the operator seed read
    and write FORCE-RLS tables without a tenant context."""
    bypasses = await connection.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if not bypasses:
        msg = "the migration role must be a superuser or have BYPASSRLS"
        raise OwnerRoleError(msg)


async def migrate(owner_dsn: str, app_password: str, seed_path: Path | None) -> list[str]:
    connection = await asyncpg.connect(owner_dsn)
    try:
        await check_owner_role(connection)
        await ensure_app_role(connection, app_password)
        applied = await apply_migrations(connection)
        if seed_path is not None:
            await apply_seed(connection, json.loads(seed_path.read_text(encoding="utf-8")))
        return applied
    finally:
        await connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, default=Path("deploy/seed/registry.json"))
    parser.add_argument("--no-seed", action="store_true")
    args = parser.parse_args(argv)
    settings = Settings()
    password = os.environ.get("NEXUS_APP_DB_PASSWORD")
    if settings.owner_database_url is None or not password:
        print("set NEXUS_OWNER_DATABASE_URL and NEXUS_APP_DB_PASSWORD", file=sys.stderr)
        return 2
    applied = asyncio.run(
        migrate(
            settings.owner_database_url.get_secret_value(),
            password,
            None if args.no_seed else args.seed,
        )
    )
    print(f"applied migrations: {applied or 'none (up to date)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

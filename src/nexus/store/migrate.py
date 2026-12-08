"""Apply migrations and the versioned seed file as the schema owner.

Usage: ``uv run python -m nexus.store.migrate [--seed deploy/seed/registry.json]``

Needs ``NEXUS_OWNER_DATABASE_URL`` (owner role), ``NEXUS_APP_DB_PASSWORD`` (for the
request-serving role ``nexus_app``) and ``NEXUS_ADMIN_DB_PASSWORD`` (for ``nexus_admin``, the
admin API's control-plane role). Each migration file runs once, in its own
transaction, and is recorded with its SHA-256 so an edited migration is detected.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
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
ADMIN_ROLE = "nexus_admin"  # the admin API's control-plane role (migration 0006, ADR-023)
MIGRATION_LOCK_KEY = 0x4E45585553  # arbitrary constant: serialises concurrent migrate runs
SCRAM_ITERATIONS = 4096

log = logging.getLogger("nexus.store.migrate")


def migration_files() -> list[tuple[str, str]]:
    files = resources.files(MIGRATIONS_PACKAGE)
    return sorted(
        (entry.name, entry.read_text(encoding="utf-8"))
        for entry in files.iterdir()
        if entry.name.endswith(".sql")
    )


def scram_sha256_verifier(password: str, *, salt: bytes | None = None) -> str:
    """The SCRAM-SHA-256 verifier Postgres stores (RFC 5802/7677 key derivation).

    Sending the verifier instead of the password keeps the plaintext out of the statement text,
    so statement logging cannot capture it. Postgres stores a value in this format as-is.
    """
    salt = secrets.token_bytes(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, SCRAM_ITERATIONS)
    client_key = hmac.digest(salted, b"Client Key", "sha256")
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${SCRAM_ITERATIONS}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


async def ensure_role(connection: asyncpg.Connection, role: str, password: str) -> None:
    if role not in {APP_ROLE, ADMIN_ROLE}:
        msg = f"unknown role {role!r}"
        raise ValueError(msg)
    exists = await connection.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
    literal = await connection.fetchval("SELECT quote_literal($1)", scram_sha256_verifier(password))
    verb = "ALTER" if exists else "CREATE"
    # The identifier is one of two constants; the verifier is quoted by the server.
    await connection.execute(
        f"{verb} ROLE {role} WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
        f"NOCREATEROLE NOINHERIT PASSWORD {literal}"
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
    if await connection.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
        # SECURITY DEFINER functions run as their owner; a superuser owner widens the blast
        # radius of any future defect in them. A non-superuser owner with BYPASSRLS suffices.
        log.warning(
            "the schema owner is a superuser; a dedicated non-superuser role with BYPASSRLS "
            "is recommended outside local development (SECURITY section 5)"
        )


async def migrate(
    owner_dsn: str, app_password: str, seed_path: Path | None, *, admin_password: str
) -> list[str]:
    connection = await asyncpg.connect(owner_dsn)
    try:
        await check_owner_role(connection)
        # Session-level lock: two replicas starting together must not both apply a migration.
        await connection.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_KEY)
        try:
            await ensure_role(connection, APP_ROLE, app_password)
            await ensure_role(connection, ADMIN_ROLE, admin_password)
            applied = await apply_migrations(connection)
            if seed_path is not None:
                await apply_seed(connection, json.loads(seed_path.read_text(encoding="utf-8")))
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_KEY)
        return applied
    finally:
        await connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, default=Path("deploy/seed/registry.json"))
    parser.add_argument("--no-seed", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings()
    password = os.environ.get("NEXUS_APP_DB_PASSWORD")
    admin_password = os.environ.get("NEXUS_ADMIN_DB_PASSWORD")
    if settings.owner_database_url is None or not password or not admin_password:
        print(
            "set NEXUS_OWNER_DATABASE_URL, NEXUS_APP_DB_PASSWORD and NEXUS_ADMIN_DB_PASSWORD",
            file=sys.stderr,
        )
        return 2
    if admin_password == password:
        print("NEXUS_ADMIN_DB_PASSWORD must differ from NEXUS_APP_DB_PASSWORD", file=sys.stderr)
        return 2
    applied = asyncio.run(
        migrate(
            settings.owner_database_url.get_secret_value(),
            password,
            None if args.no_seed else args.seed,
            admin_password=admin_password,
        )
    )
    print(f"applied migrations: {applied or 'none (up to date)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

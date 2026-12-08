"""Model registry (PV-5): deployments visible to a tenant, with their current price.

Read through the tenant's RLS context and cached per tenant with a short TTL (config changes
are operator actions; pub/sub invalidation arrives with Redis in a later milestone).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from nexus.store.db import Database, unavailable_as_error
from nexus.tiers import PrivacyTier


@dataclass(frozen=True)
class Price:
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    reasoning_per_mtok: Decimal | None = None


@dataclass(frozen=True)
class Deployment:
    id: uuid.UUID
    alias: str
    provider: str
    upstream_model: str
    endpoint: str
    api_key_env: str | None
    privacy_tier: PrivacyTier
    region: str
    context_window: int
    max_output_tokens: int
    capabilities: frozenset[str]
    allow_private_network: bool
    enabled: bool
    price: Price | None


REGISTRY_QUERY = """
SELECT d.id, d.alias, d.provider, d.upstream_model, d.endpoint, d.api_key_env, d.privacy_tier,
       d.region, d.context_window, d.max_output_tokens, d.capabilities,
       d.allow_private_network, d.enabled,
       p.input_per_mtok, p.output_per_mtok, p.reasoning_per_mtok
FROM nexus.model_deployment AS d
LEFT JOIN LATERAL (
    SELECT input_per_mtok, output_per_mtok, reasoning_per_mtok FROM nexus.price
    WHERE deployment_id = d.id AND effective_from <= now()
    ORDER BY effective_from DESC LIMIT 1
) AS p ON true
ORDER BY (d.tenant_id IS NOT NULL), d.alias  -- a tenant row overrides a global one with its alias
"""


class Registry:
    def __init__(
        self,
        database: Database,
        *,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._database = database
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[uuid.UUID, tuple[float, dict[str, Deployment]]] = {}

    async def deployments(self, tenant_id: uuid.UUID) -> dict[str, Deployment]:
        now = self._clock()
        cached = self._cache.get(tenant_id)
        if cached is not None and now < cached[0]:
            return cached[1]
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(REGISTRY_QUERY)
        by_alias: dict[str, Deployment] = {}
        for row in rows:
            price = (
                None
                if row["input_per_mtok"] is None
                else Price(row["input_per_mtok"], row["output_per_mtok"], row["reasoning_per_mtok"])
            )
            by_alias[row["alias"]] = Deployment(
                id=row["id"],
                alias=row["alias"],
                provider=row["provider"],
                upstream_model=row["upstream_model"],
                endpoint=row["endpoint"],
                api_key_env=row["api_key_env"],
                privacy_tier=PrivacyTier(row["privacy_tier"]),
                region=row["region"],
                context_window=row["context_window"],
                max_output_tokens=row["max_output_tokens"],
                capabilities=frozenset(row["capabilities"]),
                allow_private_network=row["allow_private_network"],
                enabled=row["enabled"],
                price=price,
            )
        self._cache[tenant_id] = (now + self._ttl, by_alias)
        return by_alias

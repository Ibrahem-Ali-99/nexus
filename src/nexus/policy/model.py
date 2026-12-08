"""Registry value types (PV-5), free of I/O so that selection and offline replay can use them
without importing the database layer."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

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
    # AC-2 per-deployment capacity (shared by all tenants); None = no limit.
    max_concurrency: int | None = None
    tokens_per_minute: int | None = None

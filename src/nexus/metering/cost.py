"""Token estimates and cost from registry prices (PV-6). Pure functions."""

from __future__ import annotations

import math
from decimal import Decimal

_MTOK = Decimal(1_000_000)
_QUANTUM = Decimal("0.000000001")  # request_log.cost_usd is numeric(18, 9)


def estimate_text_tokens(characters: int) -> int:
    """Coarse local estimate (about four characters per token), used only when the provider
    reports no usage or for the context-window pre-check; results are flagged ``estimated``."""
    return math.ceil(characters / 4) if characters > 0 else 0


def message_characters(messages: object) -> int:
    total = 0
    if not isinstance(messages, list):
        return 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total


def cost_usd(
    *,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int | None,
    input_per_mtok: Decimal,
    output_per_mtok: Decimal,
    reasoning_per_mtok: Decimal | None,
) -> Decimal:
    """Billed cost in USD. Reasoning tokens are part of the output count (OpenAI convention)
    and are re-priced only when the deployment has a separate reasoning price."""
    output = Decimal(output_tokens)
    reasoning_cost = Decimal(0)
    if reasoning_per_mtok is not None and reasoning_tokens:
        reasoning = Decimal(min(reasoning_tokens, output_tokens))
        output -= reasoning
        reasoning_cost = reasoning * reasoning_per_mtok
    total = (
        Decimal(input_tokens) * input_per_mtok + output * output_per_mtok + reasoning_cost
    ) / _MTOK
    return total.quantize(_QUANTUM)

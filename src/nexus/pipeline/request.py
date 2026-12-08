"""Chat request validation and capability extraction (GW-1, GW-10).

Fields known to the OpenAI Chat Completions schema are accepted; those not every model supports
become capability requirements for the constraint filter. Unknown fields are rejected with 400.
NEXUS options travel in the ``nexus`` object (``extra_body.nexus`` in the OpenAI SDK) and are
never forwarded upstream.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from nexus.pipeline.errors import GatewayError, invalid_request
from nexus.tiers import PrivacyTier

PASSTHROUGH_FIELDS = frozenset(
    {
        "messages", "model", "frequency_penalty", "logit_bias", "max_completion_tokens",
        "max_tokens", "metadata", "presence_penalty", "prompt_cache_key", "safety_identifier",
        "service_tier", "stop", "stream", "stream_options", "temperature", "top_p", "user",
        "verbosity",
    }
)  # fmt: skip

# Field -> capability the chosen deployment must declare.
CAPABILITY_FIELDS = {
    "tools": "tools",
    "tool_choice": "tools",
    "parallel_tool_calls": "tools",
    "functions": "tools",
    "function_call": "tools",
    "response_format": "response_format",
    "seed": "seed",
    "logprobs": "logprobs",
    "top_logprobs": "logprobs",
    "audio": "audio",
    "modalities": "audio",
    "prediction": "prediction",
    "reasoning_effort": "reasoning",
    "web_search_options": "web_search",
}

# Never forwarded: ``store`` asks the provider to retain the conversation, which the
# deployment's privacy-tier attestation does not cover. ``store: true`` is refused.
REFUSED_TRUE_FIELDS = frozenset({"store"})

KNOWN_FIELDS = PASSTHROUGH_FIELDS | CAPABILITY_FIELDS.keys() | {"n", "store", "nexus"}

# Model aliases are printable ASCII. Anything else (NUL, control characters, lone surrogates)
# is refused before it can reach logs, metrics labels or the usage ledger.
_MODEL_PATTERN = re.compile(r"[ -~]{1,256}")


def recordable_model(value: object) -> str:
    """The client's ``model`` value if it is safe to store, else an empty string."""
    if isinstance(value, str) and _MODEL_PATTERN.fullmatch(value):
        return value
    return ""


@dataclass(frozen=True)
class ChatRequest:
    model: str
    stream: bool
    client_wants_usage: bool
    requested_classification: PrivacyTier | None
    capabilities: frozenset[str]
    requested_output_tokens: int  # 0 when the client gave no limit
    upstream_body: dict[str, Any]  # what adapters receive (``model`` replaced per deployment)


def _optional_int(body: dict[str, Any], name: str, *, minimum: int) -> int | None:
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise invalid_request(f"'{name}' must be an integer >= {minimum}.", param=name)
    return value


def parse_chat_request(body: object) -> ChatRequest:
    if not isinstance(body, dict):
        raise invalid_request("The request body must be a JSON object.")
    unknown = sorted(set(body) - KNOWN_FIELDS)
    if unknown:
        raise invalid_request(
            f"Unrecognized request argument: {unknown[0][:64]}",
            param=unknown[0][:64],
            code="unknown_parameter",
        )
    model = body.get("model")
    if not isinstance(model, str) or not _MODEL_PATTERN.fullmatch(model):
        raise invalid_request("'model' must be 1-256 printable ASCII characters.", param="model")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise invalid_request("'messages' must be a non-empty array.", param="messages")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise invalid_request("Each message must be an object with a 'role'.", param="messages")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise invalid_request("'stream' must be a boolean.", param="stream")
    options = body.get("stream_options")
    if options is not None and (not isinstance(options, dict) or not stream):
        raise invalid_request(
            "'stream_options' must be an object and requires 'stream': true.",
            param="stream_options",
        )
    include_usage = bool(options.get("include_usage")) if isinstance(options, dict) else False
    if body.get("store") is True:
        raise invalid_request(
            "'store': true is not supported by this gateway.", param="store", code="unsupported"
        )
    max_tokens = _optional_int(body, "max_tokens", minimum=1)
    max_completion = _optional_int(body, "max_completion_tokens", minimum=1)
    n = _optional_int(body, "n", minimum=1)

    capabilities = {
        cap for name, cap in CAPABILITY_FIELDS.items() if body.get(name) not in (None, False)
    }
    if n is not None and n > 1:
        capabilities.add("n")

    requested_classification = _classification(body.get("nexus"))
    upstream = {k: v for k, v in body.items() if k not in {"nexus", "store"}}
    return ChatRequest(
        model=model,
        stream=stream,
        client_wants_usage=include_usage,
        requested_classification=requested_classification,
        capabilities=frozenset(capabilities),
        requested_output_tokens=max_completion or max_tokens or 0,
        upstream_body=upstream,
    )


def _classification(options: object) -> PrivacyTier | None:
    if options is None:
        return None
    if not isinstance(options, dict) or set(options) - {"classification"}:
        raise invalid_request(
            "'nexus' supports only 'classification' in this version.", param="nexus"
        )
    value = options.get("classification")
    if value is None:
        return None
    try:
        return PrivacyTier(value)
    except ValueError as error:
        raise _bad_classification() from error


def _bad_classification() -> GatewayError:
    return invalid_request(
        "'nexus.classification' must be one of public, zdr, restricted.",
        param="nexus.classification",
    )

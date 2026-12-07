"""OpenTelemetry tracing (OB-1) with a pinned GenAI attribute mapping.

Spans carry identifiers, model names, token counts and outcome codes only; prompt and
completion content are never recorded (ADR-012). Without an OTLP endpoint the API's no-op
tracer is used.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# GenAI semantic-convention attribute names, pinned to the version they were written against
# (semconv 1.37 GenAI, "development" status); a semconv upgrade is a deliberate change here.
GENAI_SEMCONV_VERSION = "1.37.0"
GEN_AI_OPERATION = "gen_ai.operation.name"
GEN_AI_PROVIDER = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"

TRACER_NAME = "nexus.gateway"


def configure_tracing(
    otlp_endpoint: str | None, *, service_name: str = "nexus-gateway"
) -> TracerProvider | None:
    """Install an SDK provider exporting over OTLP/HTTP, or leave the no-op tracer in place."""
    if not otlp_endpoint:
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
        OTLPSpanExporter,
    )

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint.rstrip("/") + "/v1/traces"))
    )
    trace.set_tracer_provider(provider)
    return provider


def tracer() -> trace.Tracer:
    return trace.get_tracer(
        TRACER_NAME, schema_url=f"https://opentelemetry.io/schemas/{GENAI_SEMCONV_VERSION}"
    )

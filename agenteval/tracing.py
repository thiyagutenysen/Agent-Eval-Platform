# opentelemetry tracing
# spans go to whatever OTEL_EXPORTER_OTLP_ENDPOINT points at (jaeger in docker compose).
# when it isn't set nothing is exported, so tests and laptops don't need a collector
import logging
import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

logger = logging.getLogger(__name__)

tracer = trace.get_tracer("agenteval")

_provider: TracerProvider | None = None


def setup_tracing(service_name: str, extra_exporter=None) -> TracerProvider:
    # the global tracer provider can only be set once per process, so the first caller wins
    global _provider
    if _provider is not None:
        if extra_exporter is not None:
            _provider.add_span_processor(SimpleSpanProcessor(extra_exporter))
        return _provider

    name = os.getenv("OTEL_SERVICE_NAME", service_name)
    _provider = TracerProvider(resource=Resource.create({"service.name": name}))
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        logger.info("sending traces to %s as %s", os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"), name)
    if extra_exporter is not None:
        _provider.add_span_processor(SimpleSpanProcessor(extra_exporter))
    trace.set_tracer_provider(_provider)

    # sql spans are noisy (seeding a run is ~60 inserts), so they are opt in
    if os.getenv("TRACE_SQL") == "1":
        from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor

        AsyncPGInstrumentor().instrument()
    return _provider


def flush():
    if _provider is not None:
        _provider.force_flush()


def instrument_store(app):
    # server spans for every store request, joined to the agent's trace through traceparent
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="health")


def instrument_http_client(client):
    # client spans for the tool calls, and the traceparent header that links the store's spans
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    HTTPXClientInstrumentor.instrument_client(client)

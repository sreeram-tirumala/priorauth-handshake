"""OpenTelemetry tracing for one agent.

A *trace* is the record of one request as it crosses processes; `traceparent`
is the short string that names the parent step, so the next process can attach
its own steps to the same trace. It travels in the signed envelope.

Off unless OTEL_TRACES_FILE (JSON lines) or OTEL_CONSOLE=1 is set. Spans carry
ids, types, outcomes and token counts only, never payload or chart text.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any


class Tracing:
    def __init__(self, service: str, *, file: str | None = None, console: bool = False):
        self._tracer = None
        if not (file or console):
            return
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            ConsoleSpanExporter,
            SimpleSpanProcessor,
            SpanExporter,
            SpanExportResult,
        )

        class JsonLines(SpanExporter):
            def export(self, spans: Sequence[Any]) -> SpanExportResult:
                lines = "".join(
                    json.dumps(
                        {
                            "service": service,
                            "name": s.name,
                            "trace_id": f"{s.context.trace_id:032x}",
                            "span_id": f"{s.context.span_id:016x}",
                            "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                            "start_ns": s.start_time,
                            "duration_ms": round((s.end_time - s.start_time) / 1e6, 3),
                            "attributes": dict(s.attributes or {}),
                        },
                        sort_keys=True,
                    )
                    + "\n"
                    for s in spans
                )
                fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                os.write(fd, lines.encode())  # one append, so two processes do not interleave
                os.close(fd)
                return SpanExportResult.SUCCESS

        provider = TracerProvider(resource=Resource.create({"service.name": service}))
        if file:
            provider.add_span_processor(SimpleSpanProcessor(JsonLines()))
        if console:
            provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(out=sys.stdout)))
        self._tracer = provider.get_tracer("priorauth")

    @property
    def enabled(self) -> bool:
        return self._tracer is not None

    @contextmanager
    def span(self, name: str, *, parent: str | None = None, **attributes: Any) -> Iterator[Any]:
        """A span named `name`, child of `parent` (a traceparent) or of the current span."""
        if self._tracer is None:
            yield None
            return
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        context = TraceContextTextMapPropagator().extract({"traceparent": parent}) if parent else None
        # Exceptions are not recorded: their messages could carry payload text.
        with self._tracer.start_as_current_span(
            name, context=context, attributes=attributes, record_exception=False, set_status_on_exception=False
        ) as span:
            yield span

    def traceparent(self) -> str | None:
        """The current span as a traceparent string, or None when tracing is off."""
        if self._tracer is None:
            return None
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        carrier: dict[str, str] = {}
        TraceContextTextMapPropagator().inject(carrier)
        return carrier.get("traceparent")

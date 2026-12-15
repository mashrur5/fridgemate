"""Trace evidence for KUMA (Stage 3): OpenTelemetry spans for each Input of the evaluation session.

For every Input the KUMA runner sends fresh OTLP settings. One `invoke_agent` span covers the Input; inside
it, every LLM call becomes a `chat` span (with the observed input and output messages) and every executed
agent tool becomes an `execute_tool` span (with its actual arguments and result). These are the gen_ai
attributes the KUMA trace receiver reads. Spans go only to the endpoint of the current Input, and the
session reports `telemetry_export_ok: true` only when every export was confirmed.

If the settings are missing or OpenTelemetry is not installed, the session runs without tracing.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from server.agent.tools import ToolRegistry
from server.infrastructure.llm import LLMClient, LLMResponse, Message

try:  # optional: only the evaluation image needs it
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
    from opentelemetry.trace import Status, StatusCode
    HAVE_OTEL = True
except ImportError:  # pragma: no cover - exercised only without the optional packages
    HAVE_OTEL = False

SERVICE = "fridgemate-agent"
MAX_BODY_CHARS = 200_000


def _log(*parts: object) -> None:
    print("[eval-tracing]", *parts, file=sys.stderr, flush=True)


def _json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= MAX_BODY_CHARS else json.dumps({"truncated": text[:MAX_BODY_CHARS]})


if HAVE_OTEL:
    class _CheckedExporter(SpanExporter):
        """Remembers whether every export call succeeded."""

        def __init__(self, delegate: SpanExporter) -> None:
            self.delegate, self.calls, self.failed = delegate, 0, False

        def export(self, spans):
            self.calls += 1
            result = self.delegate.export(spans)
            if result is not SpanExportResult.SUCCESS:
                self.failed = True
            return result

        def shutdown(self) -> None:
            self.delegate.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return self.delegate.force_flush(timeout_millis)


class StepTracer:
    """Owns the tracer of the Input being answered; created per Input, like EvalTrace.java."""

    current: Optional["StepTracer"] = None

    def __init__(self, exporter: Any) -> None:
        self.checked = _CheckedExporter(exporter)
        self.provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
        self.provider.add_span_processor(SimpleSpanProcessor(self.checked))
        self.tracer = self.provider.get_tracer("fridgemate.eval")

    @classmethod
    def from_settings(cls, settings: Optional[dict], exporter_factory: Callable[..., Any] | None = None
                      ) -> Optional["StepTracer"]:
        """Builds a tracer from the runner's per-Input OTLP settings, or returns None when unusable."""
        if not HAVE_OTEL or not isinstance(settings, dict):
            return None
        endpoint = settings.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        protocol = settings.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/protobuf")
        header_text = settings.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")
        if not endpoint or protocol != "http/protobuf":
            return None
        headers = {}
        for pair in filter(None, (p.strip() for p in str(header_text).split(","))):
            key, _, value = pair.partition("=")
            headers[key.strip()] = value.strip()
        factory = exporter_factory or (lambda **kw: OTLPSpanExporter(timeout=3, **kw))
        return cls(factory(endpoint=endpoint, headers=headers))

    @contextmanager
    def input_span(self, message: str) -> Iterator[Any]:
        StepTracer.current = self
        try:
            with self.tracer.start_as_current_span("invoke_agent fridgemate") as span:
                span.set_attribute("gen_ai.operation.name", "invoke_agent")
                span.set_attribute("gen_ai.provider.name", "fridgemate")
                span.set_attribute("gen_ai.input.messages", _json([{"role": "user", "content": message}]))
                yield span
        finally:
            StepTracer.current = None

    def finish(self) -> bool:
        """Flushes and closes this Input's provider; True only if every export was confirmed."""
        try:
            flushed = self.provider.force_flush(4000)
        finally:
            self.provider.shutdown()
        return bool(flushed) and self.checked.calls > 0 and not self.checked.failed


def tool_hook(name: str, args: dict, call: Callable[[], Any]) -> Any:
    """ToolRegistry.call_hook: one execute_tool span per actual tool execution."""
    step = StepTracer.current
    if step is None:
        return call()
    with step.tracer.start_as_current_span(f"execute_tool {name}") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", name)
        span.set_attribute("gen_ai.tool.type", "function")
        span.set_attribute("gen_ai.tool.call.arguments", _json(args))
        result = call()
        span.set_attribute("gen_ai.tool.call.result", _json(result))
        if isinstance(result, dict) and "error" in result:
            span.set_status(Status(StatusCode.ERROR, str(result["error"])[:200]))
        return result


class TracedLLMClient(LLMClient):
    """Decorator: records each model call of the wrapped client as a gen_ai `chat` span."""

    def __init__(self, inner: LLMClient) -> None:
        self.inner = inner
        self.name = inner.name
        self.usage = inner.usage

    def __getattr__(self, attr: str) -> Any:  # model, last_model, ... of the wrapped client
        return getattr(self.inner, attr)

    def generate(self, system: str, messages: list[Message], json_mode: bool = True,
                 images=None) -> LLMResponse:
        step = StepTracer.current
        if step is None:
            return self.inner.generate(system, messages, json_mode=json_mode, images=images)
        model = getattr(self.inner, "model", None) or self.inner.name
        with step.tracer.start_as_current_span(f"chat {model}") as span:
            span.set_attribute("gen_ai.operation.name", "chat")
            span.set_attribute("gen_ai.provider.name", self.inner.name)
            span.set_attribute("gen_ai.request.model", str(model))
            span.set_attribute("gen_ai.input.messages", _json(
                [{"role": "system", "content": system}] +
                [{"role": "assistant" if m.role == "model" else "user", "content": m.text} for m in messages]))
            try:
                reply = self.inner.generate(system, messages, json_mode=json_mode, images=images)
            except Exception as e:
                span.set_status(Status(StatusCode.ERROR, type(e).__name__))
                raise
            used = getattr(self.inner, "last_model", None)
            if used:
                span.set_attribute("gen_ai.response.model", str(used))
            span.set_attribute("gen_ai.output.messages", _json([{"role": "assistant", "content": reply.text}]))
            span.set_attribute("gen_ai.usage.input_tokens", reply.input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", reply.output_tokens)
            return reply


def enable() -> bool:
    """Turns on tool-call tracing for this process. Returns False when OpenTelemetry is unavailable."""
    if not HAVE_OTEL:
        _log("OpenTelemetry is not installed: answering without trace evidence")
        return False
    ToolRegistry.call_hook = staticmethod(tool_hook)
    return True

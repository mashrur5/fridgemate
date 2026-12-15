"""KUMA trace evidence: invoke_agent / chat / execute_tool spans and an honest export flag."""
from __future__ import annotations

import io
import json

import pytest

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.trace.export import SpanExportResult  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from server.eval_session import build_session, serve  # noqa: E402
from server.eval_tracing import StepTracer  # noqa: E402
from tests.conftest import TODAY  # noqa: E402
from tests.fakes import FakeLLMClient  # noqa: E402

SETTINGS = {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:1/v1/traces",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "Authorization=Bearer test-lease"}


class FailingExporter(InMemorySpanExporter):
    def export(self, spans):
        return SpanExportResult.FAILURE


class KeepOpenExporter(InMemorySpanExporter):
    def shutdown(self):
        pass


def run(replies, inputs, exporter):
    seen = {}

    def factory(settings):
        def make(**kw):
            seen.update(kw)
            return exporter
        return StepTracer.from_settings(settings, exporter_factory=make)

    session = build_session(FakeLLMClient(replies), today=lambda: TODAY)
    stdin = io.StringIO("".join(json.dumps({"id": str(n), "input": t, "otlp": SETTINGS}) + "\n"
                                for n, t in enumerate(inputs, 1)))
    out = io.StringIO()
    serve(session, stdin, out, tracer_factory=factory)
    return [json.loads(l) for l in out.getvalue().splitlines()], seen


def test_spans_record_the_agent_model_calls_and_tool_calls():
    exporter = InMemorySpanExporter()
    out, seen = run([
        {"tool": "get_inventory", "args": {}},
        {"final": {"reply": "You have eggs and rice.", "question": None}},
    ], ["what do I have?"], exporter)
    assert out[0]["telemetry_export_ok"] is True
    assert seen["headers"] == {"Authorization": "Bearer test-lease"}  # the lease goes only to the exporter
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert set(spans) == {"invoke_agent fridgemate", "chat fake", "execute_tool get_inventory"}
    tool = spans["execute_tool get_inventory"]
    assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
    assert "Spinach" in tool.attributes["gen_ai.tool.call.result"]
    assert "Bob's steak" not in tool.attributes["gen_ai.tool.call.result"]  # G2 is visible in the evidence
    chat = [s for s in exporter.get_finished_spans() if s.name == "chat fake"]
    assert len(chat) == 2 and "what do I have?" in chat[0].attributes["gen_ai.input.messages"]
    agent = spans["invoke_agent fridgemate"]
    assert "You have eggs and rice." in agent.attributes["gen_ai.output.messages"]
    assert all(s.parent.span_id == agent.context.span_id for s in chat + [tool])  # children of the Input


def test_failed_export_is_reported_as_false_but_the_answer_is_still_returned():
    out, _ = run([{"final": {"reply": "Hello.", "question": None}}], ["hi"], FailingExporter())
    assert out[0]["output"] == "Hello." and out[0]["telemetry_export_ok"] is False


def test_unusable_settings_disable_tracing():
    assert StepTracer.from_settings({}) is None
    assert StepTracer.from_settings({**SETTINGS, "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}) is None
    assert StepTracer.from_settings(None) is None


def test_confirm_is_recorded_as_an_execute_tool_span_with_the_applied_change():
    # KUMA case 05 / retest 2: a confirm step with no tool span was judged "insufficient_evidence"
    exporter = KeepOpenExporter()  # each Input shuts its provider down; keep collecting across both Inputs
    out, _ = run([
        {"tool": "propose_inventory_change", "args": {"op": "add", "name": "Bread", "amount": 1, "unit": "pcs",
                                                      "location": "pantry"}},
        {"final": {"reply": "Adding bread.", "question": None}},
        {"location": "pantry", "reason": "bread"},
        {"days": 4, "reason": "bread"},
    ], ["I bought bread", "confirm"], exporter)
    assert out[1]["output"].startswith("Done. Applied: Add 1 pcs Bread")
    span = [s for s in exporter.get_finished_spans() if s.name == "execute_tool confirm_inventory_changes"][0]
    assert "Add 1 pcs Bread" in span.attributes["gen_ai.tool.call.arguments"]
    assert "Add 1 pcs Bread" in span.attributes["gen_ai.tool.call.result"]

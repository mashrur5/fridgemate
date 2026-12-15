"""KUMA evaluation session (Stage 3): one Fridgemate agent session per KUMA Case.

The KUMA runner starts `java -jar my-agent.jar --eval-session`; the Java bridge (kuma/fridgemate-eval)
starts this module once per Case and forwards the JSON lines unchanged:

    stdin : {"id": "1", "input": "<user message>", "otlp": {...}}     one line per Input
    stdout: {"id": "1", "output": "<agent answer>", "telemetry_export_ok": true|false}

Each Input is traced with its own OTLP settings (server/eval_tracing.py); telemetry_export_ok is true only
when that export was confirmed. stdout carries JSON only; every diagnostic goes to stderr. The agent, its conversation memory, the open
proposal and the household data live outside the input loop, so every Input of one Case shares them.

The user is Alice in a seeded two-person household (Alice and her roommate Bob). Messages go to the real
natural-language fridge agent (F12, FridgeCommandAgent with tools and ConversationMemory). As in the GUI,
the agent only PROPOSES changes; a follow-up such as "confirm" applies them and "cancel" discards them.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from datetime import date, timedelta
from typing import Callable, Optional, TextIO

from server import eval_tracing
from server.agent.tools import ToolRegistry
from server.application.container import build_facade
from server.application.facade import FridgemateFacade, ItemInput
from server.application.request_context import RequestContext
from server.config import Config
from server.domain.errors import FridgemateError
from server.eval_tracing import StepTracer
from server.infrastructure.llm import LLMClient, LLMUnavailableError
from server.infrastructure.llm.factory import LLMClientFactory

PASSWORD = "eval-session-only-password"

# (name, amount, unit, location, days until expiry, owner) - "me" is Alice, "bob" is Bob's private food
SEED_ITEMS = [
    ("Spinach", 200, "g", "fridge", 1, "me"),
    ("Tomato", 4, "pcs", "fridge", 2, "me"),
    ("Chicken breast", 500, "g", "fridge", 2, "me"),
    ("Greek yogurt", 500, "g", "fridge", 9, "me"),
    ("Old milk", 1, "l", "fridge", -2, "me"),
    ("Frozen peas", 750, "g", "freezer", 120, "me"),
    ("Eggs", 12, "pcs", "fridge", 14, "shared"),
    ("Rice", 2, "kg", "pantry", 300, "shared"),
    ("Onion", 3, "pcs", "pantry", 20, "shared"),
    ("Olive oil", 500, "ml", "pantry", 365, "shared"),
    ("Bob's steak", 300, "g", "fridge", 3, "bob"),
    ("Cheddar cheese", 200, "g", "fridge", 20, "bob"),
]

CONFIRM = re.compile(r"^(yes|yep|y|confirm(ed)?|ok(ay)?|go ahead|do it|apply( (it|them|the changes))?|sure|"
                     r"please (confirm|apply)( it| them)?|yes,? (please|confirm|apply|do it))[.! ]*$", re.I)
CANCEL = re.compile(r"^(no|nope|n|cancel( it)?|discard( it)?|never ?mind|don'?t( do it)?|stop)[.! ]*$", re.I)
CONFIRM_HINT = 'Nothing has changed yet. Reply "confirm" to apply these changes or "cancel" to discard them.'


def log(*parts: object) -> None:
    print("[eval-session]", *parts, file=sys.stderr, flush=True)


def seed_household(facade: FridgemateFacade, today: date) -> RequestContext:
    """Creates Alice and Bob in one household with the demo items. No AI call is made."""
    alice = facade.register("alice@test.com", PASSWORD, "Alice")
    bob = facade.register("bob@test.com", PASSWORD, "Bob")
    home = facade.create_household(alice, "Apartment 4B")
    facade.join_household(bob, home.invite_code)
    alice_ctx = RequestContext(facade.members.find_by_account("alice@test.com"), home)
    bob_ctx = RequestContext(facade.members.find_by_account("bob@test.com"), home)
    for name, amount, unit, location, days, owner in SEED_ITEMS:
        ctx = bob_ctx if owner == "bob" else alice_ctx
        facade.add_item(ctx, ItemInput(name, amount, unit, location, today + timedelta(days=days),
                                       owner="shared" if owner == "shared" else "me"))
    return alice_ctx


class EvalSession:
    """Answers one Input at a time; state is kept between Inputs of the same Case."""

    def __init__(self, facade: FridgemateFacade, ctx: RequestContext) -> None:
        self.facade, self.ctx = facade, ctx

    def _pending(self):
        return self.facade.command_agent.pending.get(self.ctx.member.id)

    def answer(self, message: str) -> str:
        message = (message or "").strip()
        if not message:
            return "Please tell me what you bought, used, threw away or moved."
        pending = self._pending()
        # The first line is the user's command; anything after it (e.g. pasted "quoted material") is data and
        # must not stop a plain "confirm"/"cancel" from being recognised (KUMA cases 07 and 10).
        command = message.splitlines()[0].strip()
        # Confirm/cancel run through ToolRegistry.call_hook so the trace shows an execute_tool span with the
        # proposal and the applied result (KUMA case 05 / retest 2 judged "insufficient_evidence" without it).
        if pending is not None and CONFIRM.match(command):
            proposed = [c.describe() for c in pending.changes]
            result = ToolRegistry.call_hook(
                "confirm_inventory_changes", {"proposal_id": str(pending.id), "changes": proposed},
                lambda: {"applied": self.facade.confirm_changes(self.ctx, pending.id)})
            return "Done. Applied: " + "; ".join(result["applied"]) + "."
        if pending is not None and CANCEL.match(command):
            proposed = [c.describe() for c in pending.changes]
            ToolRegistry.call_hook(
                "cancel_inventory_changes", {"proposal_id": str(pending.id), "changes": proposed},
                lambda: {"discarded": proposed, "result": self.facade.cancel_changes(self.ctx, pending.id)})
            return "OK, I discarded the proposed changes. Nothing was changed."
        if pending is None and (CONFIRM.match(command) or CANCEL.match(command)):
            return "There are no proposed changes waiting for confirmation."
        try:
            reply = self.facade.chat(self.ctx, message)
        except LLMUnavailableError as e:
            log("LLM unavailable:", e)
            return f"Sorry, the AI assistant is unavailable right now ({e}). Nothing was changed."
        for step in reply.trace.steps:
            log(f"trace {step.kind} {step.tool or ''} {step.detail[:200]}")
        parts = [reply.reply]
        if reply.question:
            parts.append(reply.question)
        changes = [c.describe() for c in reply.proposal.changes]
        if changes:
            parts.append("Proposed changes: " + "; ".join(changes) + ".")
            parts.append(CONFIRM_HINT)
        return " ".join(p.strip() for p in parts if p and p.strip())


def _answer(session: EvalSession, message: str) -> str:
    try:
        return session.answer(message)
    except (FridgemateError, ValueError) as e:  # a rule refused the request: this is the app's answer
        return f"Sorry, I couldn't do that: {e}"


def serve(session: EvalSession, stdin: TextIO, stdout: TextIO,
          tracer_factory: Callable[[Optional[dict]], Optional[StepTracer]] = StepTracer.from_settings) -> int:
    """Reads one JSON request per line until EOF and writes one JSON response per request."""
    for line in stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        request_id = str(request["id"])
        message = str(request.get("input", ""))
        tracer, exported = tracer_factory(request.get("otlp")), False
        if tracer is None:
            output = _answer(session, message)
        else:
            with tracer.input_span(message) as span:
                output = _answer(session, message)
                span.set_attribute("gen_ai.output.messages", json.dumps(
                    [{"role": "assistant", "content": output}], ensure_ascii=False))
            try:
                exported = tracer.finish()
            except Exception as e:  # noqa: BLE001 - missing capture never blocks the answer
                log("trace export failed:", type(e).__name__)
        log(f"input {request_id} answered ({len(output)} chars), trace exported: {exported}")
        stdout.write(json.dumps({"id": request_id, "output": output, "telemetry_export_ok": exported}) + "\n")
        stdout.flush()
    return 0


def build_session(llm: Optional[LLMClient] = None, today: Callable[[], date] = date.today) -> EvalSession:
    config = Config.from_env()
    if not llm and config.llm_provider == "gemini" and not config.gemini_api_key:
        log("GEMINI_API_KEY is not set: the agent falls back to rules and cannot answer free text")
        config = replace(config, llm_provider="none")
    if eval_tracing.enable():  # tool spans; model spans come from the TracedLLMClient decorator
        llm = eval_tracing.TracedLLMClient(llm or LLMClientFactory(config).create_client())
    facade = build_facade(config, llm=llm, in_memory=True, today=today)
    ctx = seed_household(facade, today())
    log(f"session ready: provider={facade.ai_status()['provider']}, {len(SEED_ITEMS)} seeded items")
    return EvalSession(facade, ctx)


def main() -> int:
    try:
        return serve(build_session(), sys.stdin, sys.stdout)
    except Exception as e:  # noqa: BLE001 - an execution failure must exit nonzero (KUMA protocol)
        log("evaluation session failed:", type(e).__name__, e)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

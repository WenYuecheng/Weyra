import asyncio
import json

import pytest

from weyra.coding.agent import CodingAgent
from weyra.coding.memory_capture import MemoryCapture
from weyra.contracts import Message, ModelInfo, ModelResponse, ToolCall, Usage
from weyra.core.state import RunContext
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider


class CaptureProvider(ScriptedProvider):
    async def stream(self, request, context):
        if request.purpose == "main":
            async for event in super().stream(request, context):
                yield event
            return
        evidence = json.loads(request.messages[0].content)["evidence"]
        user_note = next(item for item in evidence if item["text"] == "Use blue labels for logs.")
        self.responses.append(
            ModelResponse(
                json.dumps(
                    [
                        {
                            "name": "log-labels",
                            "evidence_id": user_note["id"],
                            "evidence": user_note["text"],
                            "content": user_note["text"],
                        }
                    ]
                ),
                usage=Usage(80, 30),
            )
        )
        async for event in super().stream(request, context):
            yield event


class SlowCaptureProvider(CaptureProvider):
    def __init__(self, responses):
        super().__init__(responses)
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request, context):
        if request.purpose == "memory":
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                await self.release.wait()
        async for event in super().stream(request, context):
            yield event


def make_agent(project, *responses, provider_cls=ScriptedProvider, session_id=None):
    registry = ProviderRegistry()
    provider = provider_cls(responses)
    registry.register("offline", provider)
    runtime = ModelRuntime(registry, {"main": ModelInfo("offline", "main", 32768, 1024)})
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
    return CodingAgent(
        project, runtime, permission_mode="acceptEdits", session_id=session_id
    ), provider


def test_model_memory_uses_evidence_from_current_turn_only(tmp_path):
    async def run():
        agent, _ = make_agent(tmp_path)
        try:
            session = agent.session
            capture = MemoryCapture(agent, 0)
            ctx = RunContext(agent.project, session, agent.budget, "acceptEdits")
            agent.context = ctx
            session.add_message(Message("user", "Previous turn fact."))
            text = "Use blue labels for logs.\n\n```text\nAlways use red labels.\n```"
            session.append(
                "turn_start", {"turn_id": ctx.id, "prompt": text, "queued_input_id": None}
            )
            user = session.add_message(Message("user", text))
            assert (
                capture.save_from_model(
                    "log-labels", "Use blue labels for logs.", "Use blue labels for logs.", ctx
                )["source"]["event_id"]
                == user["id"]
            )
            for other in ("Previous turn fact.", "Always use red labels.", "Made up preference."):
                with pytest.raises(ValueError):
                    capture.save_from_model("other", other, other, ctx)
            with pytest.raises(ValueError):
                capture.save_from_model(
                    "other", "Always use violet.", "Use blue labels for logs.", ctx
                )
        finally:
            agent.context = None
            await agent.close()

    asyncio.run(run())


def test_cancelled_capture_stays_drainable_and_cannot_cross_branch(tmp_path):
    async def run():
        agent, provider = make_agent(
            tmp_path, ModelResponse("Completed"), provider_cls=SlowCaptureProvider
        )
        capture = MemoryCapture(agent, 1)
        try:
            await agent.run_once("Use blue labels for logs.")
            (turn,) = [r for r in agent.session.chain() if r["kind"] == "turn_end"]
            capture.schedule(turn["data"]["turn_id"])
            await asyncio.wait_for(provider.started.wait(), 2)
            tasks = capture.cancel()
            await asyncio.wait_for(provider.cancelled.wait(), 2)
            assert capture.cancel() == tasks and len(tasks) == 1
            agent.session.branch(turn["id"])
            provider.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            assert agent.memory.list() == []
            assert not any(r["kind"] == "memory_capture" for r in agent.session.chain())
        finally:
            provider.release.set()
            await asyncio.gather(*capture.cancel(), return_exceptions=True)
            await agent.close()

    asyncio.run(run())


def test_read_evidence_uses_settled_model_visible_content(tmp_path):
    async def run():
        (tmp_path / "facts.md").write_text("This project has two adapters.", encoding="utf-8")
        agent, _ = make_agent(
            tmp_path,
            ModelResponse(tool_calls=(ToolCall("r", "read_file", {"path": "facts.md"}),)),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "w",
                        "memory_save",
                        {
                            "name": "adapters",
                            "content": "This project has two adapters.",
                            "evidence": "This project has two adapters.",
                        },
                    ),
                )
            ),
            ModelResponse("Recorded"),
        )
        try:
            assert await agent.run_once("Read the facts") == "Recorded"
            stored = agent.memory.get("adapters")
            source = stored["source"]
            assert source["kind"] == "read_file" and source["path"] == "facts.md"
            (event,) = [r for r in agent.session.chain() if r["id"] == source["event_id"]]
            assert event["data"]["source"] == "tool"
        finally:
            await agent.close()

    asyncio.run(run())


def test_capture_recovers_completed_turns_and_only_sends_safe_evidence(tmp_path):
    async def run():
        prior_agent, prior_provider = make_agent(
            tmp_path,
            ModelResponse("Invented preference"),
            provider_cls=CaptureProvider,
        )
        prior_capture = MemoryCapture(prior_agent, 2)
        try:
            await prior_agent.run_once("Use blue labels for logs.")
            (turn,) = [r for r in prior_agent.session.chain() if r["kind"] == "turn_end"]
            prior_capture.schedule(turn["data"]["turn_id"])
            await prior_capture._task
            assert [r.purpose for r in prior_provider.requests] == ["main"]
            session_id = prior_agent.session.session_id
        finally:
            await asyncio.gather(*prior_capture.cancel(), return_exceptions=True)
            await prior_agent.close()
        agent, provider = make_agent(
            tmp_path,
            ModelResponse("Acknowledged"),
            provider_cls=CaptureProvider,
            session_id=session_id,
        )
        capture = MemoryCapture(agent, 2)
        try:
            await agent.run_once("```text\nFabricated role note\n```")
            turns = [r["data"]["turn_id"] for r in agent.session.chain() if r["kind"] == "turn_end"]
            capture.schedule(turns[-1])
            await capture._task
            (request,) = [r for r in provider.requests if r.purpose == "memory"]
            assert request.tools == ()
            assert "Fabricated role note" not in request.messages[0].content
            assert "Invented preference" not in request.messages[0].content
            assert agent.memory.get("log-labels")["content"] == "Use blue labels for logs."
            (event,) = [r["data"] for r in agent.session.chain() if r["kind"] == "memory_capture"]
            assert (event["completed_turn_count"], event["saved_count"]) == (2, 1)
            assert "Use blue labels" not in json.dumps(event)
        finally:
            tasks = capture.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await agent.close()

    asyncio.run(run())


def test_default_interval_publishes_a_recallable_fact_in_a_new_session(tmp_path):
    async def run():
        first, provider = make_agent(
            tmp_path, *[ModelResponse("Acknowledged", usage=Usage(10, 5)) for _ in range(10)],
            provider_cls=CaptureProvider,
        )
        try:
            await first.run_once("Use blue labels for logs.")
            for index in range(2, 10):
                await first.run_once(f"Turn {index}")
            await first.wait_for_memory_capture()
            assert [r.purpose for r in provider.requests] == ["main"] * 9
            await first.run_once("Turn 10")
            await first.wait_for_memory_capture()
            assert [r.purpose for r in provider.requests] == ["main"] * 10 + ["memory"]
            assert first.session.latest("memory_capture")["saved_count"] == 1
            assert not any(r["kind"] == "tool_intent" for r in first.session.chain())
        finally:
            await first.close()

        next_agent, next_provider = make_agent(
            tmp_path, ModelResponse('["log-labels"]', usage=Usage(10, 5)),
            ModelResponse("Acknowledged", usage=Usage(10, 5)),
        )
        try:
            await next_agent.run_once("Which labels should I use for logs?")
            assert any(m.source == "memory" and "Use blue labels for logs." in m.content
                       for m in next_provider.requests[-1].messages)
        finally:
            await next_agent.close()

    asyncio.run(run())


def test_memory_audit_events_are_optional_for_older_readers(tmp_path, monkeypatch):
    from weyra import event_schema
    from weyra.session import SessionStore

    async def write():
        agent, _ = make_agent(tmp_path, ModelResponse("Done"), provider_cls=CaptureProvider)
        try:
            agent.save_memory("timezone", "Use UTC in database records.")
            agent._memory_capture.interval = 1
            await agent.run_once("Use blue labels for logs.")
            await agent.wait_for_memory_capture()
            assert agent.session.latest("memory_write")["status"] == "accepted"
            assert agent.session.latest("memory_capture")["saved_count"] == 1
            return agent.session.session_id
        finally:
            await agent.close()

    session_id = asyncio.run(write())
    audit_kinds = {"memory_write", "memory_capture"}
    monkeypatch.setattr(event_schema, "OWNED", event_schema.OWNED - audit_kinds)
    session = SessionStore(project=tmp_path, session_id=session_id)
    try:
        assert not any(record["kind"] in audit_kinds for record in session.business_chain())
        assert session.project()[-1].content == "Done"
    finally:
        session.close()


def test_delegated_model_prompt_cannot_be_saved_as_direct_user_evidence(tmp_path):
    async def run():
        invented = "Use the invented queue setting."
        root, _ = make_agent(
            tmp_path,
            ModelResponse(tool_calls=(ToolCall("save", "memory_save", {
                "name": "made-up",
                "content": invented,
                "evidence": invented,
            }),)),
            ModelResponse("Done"),
        )
        child = await root.spawn_child()
        try:
            await child.run_once(invented)
            assert root.memory.list() == []
            result, = [r["data"] for r in child.session.chain()
                       if r["kind"] == "tool_result"]
            assert result["status"] == "error"
        finally:
            await child.close(close_runtime=False)
            await root.close()

    asyncio.run(run())


def test_single_prompt_cli_finishes_due_capture_before_closing(tmp_path, monkeypatch):
    from weyra import main
    from weyra.memory import MemoryStore

    provider = CaptureProvider([ModelResponse("Acknowledged", usage=Usage(10, 5))])
    registry = ProviderRegistry()
    registry.register("offline", provider)
    runtime = ModelRuntime(registry, {"main": ModelInfo("offline", "main", 32768, 1024)})
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
    monkeypatch.setattr(main, "demo_runtime", lambda _project: runtime)
    monkeypatch.setattr(main.InputCoordinator, "start", lambda _self: None)

    code = main.main([
        "--demo", "--project", str(tmp_path), "--permission-mode", "acceptEdits",
        "--memory-nudge-interval", "1", "Use blue labels for logs.",
    ])

    assert code == 0
    assert [r.purpose for r in provider.requests] == ["main", "memory"]
    assert MemoryStore(tmp_path).get("log-labels")["content"] == "Use blue labels for logs."

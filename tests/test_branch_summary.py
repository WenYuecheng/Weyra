import asyncio
import json

import pytest

from weyra.coding.agent import CodingAgent
from weyra.llm.types import Message, ModelInfo, ModelResponse, ToolCall, Usage
from weyra.main import InputCoordinator, interactive
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.presentation import project_raw_session_records
from weyra.service import WeyraAppService
from weyra.session import SessionError, SessionStore
from weyra.session_commands import run_session_command


class WaitingBranchProvider(ScriptedProvider):
    def __init__(self):
        super().__init__([ModelResponse("The lock failed", usage=Usage(20, 5))])
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def stream(self, request, context):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        async for event in super().stream(request, context):
            yield event


def waiting_branch_runtime():
    provider = WaitingBranchProvider()
    registry = ProviderRegistry()
    registry.register("offline", provider)
    model = ModelInfo("offline", "summary", 32768, 512)
    runtime = ModelRuntime(registry, {"main": model})
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
    return runtime, provider


def make_agent(project, *responses):
    registry = ProviderRegistry()
    registry.register("offline", ScriptedProvider(list(responses)))
    main = ModelInfo("offline", "main", 32768, 1024)
    summary = ModelInfo("offline", "summary", 32768, 512)
    runtime = ModelRuntime(registry, {"main": main, "compression": summary})
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
    return CodingAgent(project, runtime, enable_memory=False, enable_evolution=False)


def test_branch_command_summarizes_only_departing_path_and_replays_summary(tmp_path):
    summary = "Redis 锁因事务边界不一致仍会重复写入。下一步可验证数据库行锁。"

    async def run():
        agent = make_agent(
            tmp_path, ModelResponse(summary, usage=Usage(80, 32)),
            ModelResponse("Verify that row locks cover the write", usage=Usage(120, 15)),
        )
        try:
            session = agent.session
            common = session.add_message(Message("user", "shared request"))["id"]
            target = session.add_message(Message("assistant", "target branch"))["id"]
            agent.branch(common)
            session.add_message(Message("user", "Try a Redis lock"))
            departed = session.add_message(Message("assistant", "The transaction boundaries differ"))["id"]

            outputs = []
            await run_session_command(agent, f"/branch {target}", outputs.append)

            assert "summary saved" in outputs[-1].lower()
            event, = [r for r in session.chain() if r["kind"] == "branch_summary"]
            assert event["data"] == {"summary": summary, "source_leaf": departed}
            assert any(r["id"] == target for r in session.chain())
            assert session.project(departed)[-1].content == "The transaction boundaries differ"
            request, = [r["data"] for r in session.records if r["kind"] == "model_request"]
            contents = request["messages"][0]["content"]
            assert "Try a Redis lock" in contents and "transaction boundaries differ" in contents
            assert "shared request" not in contents and "target branch" not in contents
            provider = agent.runtime.registry.get("offline")
            assert provider.requests[0].tools == ()
            assert request["model"]["model_id"] == "summary"
            assert (agent.budget.calls, agent.budget.total_tokens) == (1, 112)
            visible = agent.context_manager.request().messages
            assert [m.content for m in visible[-3:-1]] == ["shared request", "target branch"]
            assert summary in visible[-1].content and visible[-1].source_kind == "fact"
            assert [c.content for c in project_raw_session_records(session.chain())][-1] == summary
            await agent.run_once("What should we verify next?")
            main_request, = [item for item in provider.requests if item.purpose == "main"]
            assert any(m.source == "branch_summary" and summary in m.content for m in main_request.messages)
            assert not any("Try a Redis lock" in m.content for m in main_request.messages)
            return session.session_id
        finally:
            await agent.close()

    session_id = asyncio.run(run())
    session = SessionStore(project=tmp_path, session_id=session_id)
    try:
        summary_message, = [m for m in session.project() if m.source == "branch_summary"]
        assert summary in summary_message.content
        assert "Try a Redis lock" not in json.dumps(session.messages_state())
    finally:
        session.close()


def test_branch_skips_model_for_opt_out_unchanged_context_and_invalid_target(tmp_path):
    async def run():
        agent = make_agent(tmp_path)
        try:
            session = agent.session
            output = []
            start = session.leaf
            await run_session_command(agent, "/branch", output.append)
            session.add_message(Message("user", "discard this without a summary"))
            await run_session_command(agent, f"/branch {start} --no-summary", output.append)
            await run_session_command(agent, f"/branch {start}", output.append)
            session.add_message(Message("user", "cleared conversation"))
            agent.clear_session()
            await run_session_command(agent, f"/branch {start}", output.append)
            incomplete = session.add_message(Message("assistant", tool_calls=(ToolCall("c", "test"),)))["id"]
            with pytest.raises(SessionError, match="incomplete tool batch"):
                await run_session_command(agent, f"/branch {incomplete}", output.append)
            count = len(session.records)
            with pytest.raises(SessionError, match="Invalid branch summary payload"):
                session.branch(start, summary=" ", source_leaf=incomplete)
            assert len(session.records) == count
            assert session.leaf == incomplete
            assert agent.budget.calls == 0
            assert not any(r["kind"] == "branch_summary" for r in session.records)
        finally:
            await agent.close()

    asyncio.run(run())


def test_service_serializes_and_cancels_branch_summary(tmp_path):
    async def run():
        started = asyncio.Event()

        class WaitingProvider(ScriptedProvider):
            async def stream(self, request, context):
                started.set()
                await asyncio.Future()
                async for event in super().stream(request, context):
                    yield event

        registry = ProviderRegistry()
        registry.register("offline", WaitingProvider())
        model = ModelInfo("offline", "summary", 32768, 512)
        runtime = ModelRuntime(registry, {"main": model})
        runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
        service = WeyraAppService(
            tmp_path, runtime_factory=lambda: runtime, enable_memory=False, enable_evolution=False,
        )
        await service.start()
        try:
            session = service.agent.session
            target = session.leaf
            departure = session.add_message(Message("assistant", "Prior attempt failed"))["id"]
            switch = asyncio.create_task(
                service.execute_command(f"/branch {target}", client_request_id="branch")
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            with pytest.raises(RuntimeError, match="wait for the branch switch"):
                await service.submit("new input", client_request_id="prompt")
            with pytest.raises(RuntimeError, match="Wait for the branch switch"):
                service.agent.follow_up("new input")
            concurrent = await service.execute_command("/branch", client_request_id="another")
            assert concurrent.code == "busy"
            assert (await service.cancel_turn()).ok
            result = await asyncio.wait_for(switch, timeout=2)
            assert not result.ok and "cancelled" in result.message.lower()
            assert departure in {r["id"] for r in session.chain()}
            assert not any(r["kind"] in {"branch", "branch_summary"} for r in session.records)
            assert (await service.execute_command("/branch", client_request_id="retry")).ok
        finally:
            await service.close()

    asyncio.run(run())


def test_invalid_model_summary_reports_fallback_and_creates_branch(tmp_path):
    async def run():
        agent = make_agent(tmp_path, ModelResponse("partial", stop_reason="length", usage=Usage(10, 5)))
        try:
            session = agent.session
            target = session.leaf
            session.add_message(Message("assistant", "The lock failed"))
            output = []
            await run_session_command(agent, f"/branch {target}", output.append)
            assert "summary unavailable" in output[-1].lower()
            assert any(r["kind"] == "branch" for r in session.chain())
            assert not any(r["kind"] == "branch_summary" for r in session.records)
            assert agent.budget.calls == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_branch_summary_filters_recognizable_credentials_on_both_sides(tmp_path):
    async def run():
        private_note = "password=synthetic-secret-for-branch"
        agent = make_agent(tmp_path, ModelResponse(private_note, usage=Usage(20, 5)))
        try:
            session = agent.session
            target = session.leaf
            session.add_message(Message("user", private_note))
            session.add_message(Message("assistant", "The prior attempt timed out"))
            _, note = await agent.branch_with_summary(target)
            provider = agent.runtime.registry.get("offline")
            request, = provider.requests
            assert "The prior attempt timed out" in request.messages[0].content
            assert private_note not in request.messages[0].content
            assert "summary unavailable" in note.lower()
            assert not any(r["kind"] == "branch_summary" for r in session.chain())
        finally:
            await agent.close()

    asyncio.run(run())


def test_plain_cli_accepts_cancel_while_branch_summary_is_running(tmp_path, capsys):
    async def run():
        runtime, provider = waiting_branch_runtime()
        agent = CodingAgent(tmp_path, runtime, enable_memory=False, enable_evolution=False)
        inputs = InputCoordinator()
        target = agent.session.leaf
        agent.session.add_message(Message("assistant", "Prior attempt failed"))
        cli = asyncio.create_task(interactive(agent, inputs))
        try:
            inputs.queue.put_nowait(f"/branch {target}")
            await asyncio.wait_for(provider.started.wait(), timeout=2)
            inputs.queue.put_nowait("/cancel")
            await asyncio.wait_for(provider.cancelled.wait(), timeout=2)
            assert not any(r["kind"] == "branch" for r in agent.session.records)
        finally:
            provider.release.set()
            inputs.queue.put_nowait(None)
            await asyncio.wait_for(cli, timeout=2)
            await agent.close()

    asyncio.run(run())
    assert "Branch switch cancelled" in capsys.readouterr().out


def test_tui_accepts_ctrl_c_while_branch_summary_is_running(tmp_path):
    pytest.importorskip("textual")
    from weyra.tui.app import WeyraTUIApp
    from weyra.tui.widgets.editor import PromptEditor

    async def run():
        runtime, provider = waiting_branch_runtime()
        service = WeyraAppService(
            tmp_path, runtime_factory=lambda: runtime, enable_memory=False, enable_evolution=False,
        )
        app = WeyraTUIApp(service)
        async with app.run_test() as pilot:
            session = service.agent.session
            target = session.leaf
            session.add_message(Message("assistant", "Prior attempt failed"))
            app.post_message(PromptEditor.Submitted(f"/branch {target}"))
            await asyncio.wait_for(provider.started.wait(), timeout=2)
            interrupt = asyncio.create_task(pilot.press("ctrl+c"))
            try:
                await asyncio.wait_for(provider.cancelled.wait(), timeout=2)
                assert not any(r["kind"] == "branch" for r in session.records)
            finally:
                provider.release.set()
                await interrupt

    asyncio.run(run())

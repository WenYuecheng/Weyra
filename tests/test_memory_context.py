import asyncio

from weyra.coding.agent import CodingAgent
from weyra.contracts import Message, ModelInfo, ModelResponse, ToolCall, Usage
from weyra.core.hooks import HookResult, ToolResultHook
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.session_commands import run_session_command


def response(text="", *calls):
    return ModelResponse(text, tool_calls=calls, usage=Usage(10, 5))


def make_agent(project, main=(), memory=(), **kwargs):
    registry = ProviderRegistry()
    main_provider = ScriptedProvider(list(main))
    recall_provider = ScriptedProvider(list(memory))
    registry.register("main", main_provider)
    registry.register("recall", recall_provider)
    runtime = ModelRuntime(registry, {
        "main": ModelInfo("main", "main", 32768, 1024),
        "memory": ModelInfo("recall", "recall", 32768, 512),
    })
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 512}
    agent = CodingAgent(project, runtime, permission_mode="bypassPermissions",
                        enable_evolution=False, **kwargs)
    return agent, main_provider, recall_provider


def test_disabled_session_does_not_create_memory_or_offer_commands(tmp_path):
    async def run():
        agent, provider, recall = make_agent(tmp_path, [response("done")], enable_memory=False)
        try:
            await run_session_command(agent, '/memory save item "content"', lambda _: None)
            await agent.run_once("hello")
            assert not (tmp_path / ".weyra" / "memory").exists()
            assert not any(name.startswith("memory_") for name in agent.tools.specs)
            assert not any(m.source == "memory" for m in provider.requests[-1].messages)
            assert not recall.requests
        finally:
            await agent.close()

    asyncio.run(run())


def test_disabled_resume_hides_prior_memory_messages_without_rewriting_history(tmp_path):
    async def run():
        agent, _, _ = make_agent(tmp_path)
        agent.session.add_message(Message("user", "prior memory index", source="memory"))
        agent.session.add_message(Message("user", "ordinary message"))
        session_id = agent.session.session_id
        await agent.close()
        resumed, provider, _ = make_agent(
            tmp_path, [response("done")], session_id=session_id, enable_memory=False,
        )
        try:
            await resumed.run_once("resume")
            assert not any(m.source == "memory" for m in provider.requests[-1].messages)
            assert any(m.content == "ordinary message" for m in provider.requests[-1].messages)
            assert any("prior memory index" in m.content for m in resumed.session.project())
        finally:
            await resumed.close()

    asyncio.run(run())


def test_same_turn_delete_invalidates_auto_and_search_results(tmp_path):
    async def run():
        agent, provider, _ = make_agent(
            tmp_path,
            [
                response("", ToolCall("search", "memory_search", {"query": "deploy"})),
                response("", ToolCall("delete", "memory_delete", {"name": "release"})),
                response("done"),
            ],
            [response('["release"]')],
        )
        try:
            agent.memory.update("release", "deploy old-release-marker")
            await agent.run_once("deploy")
            before, after = provider.requests[-2:]
            assert any(m.name == "memory_search" and "old-release-marker" in m.content
                       for m in before.messages)
            assert not any("old-release-marker" in m.content for m in after.messages)
            search_result, = [m for m in after.messages if m.tool_call_id == "search"]
            assert search_result.role == "tool"
            assert any(c.id == "search" for m in after.messages for c in m.tool_calls)
            assert any("old-release-marker" in m.content for m in agent.session.project())
        finally:
            await agent.close()

    asyncio.run(run())


def test_memory_search_respects_tool_result_hook(tmp_path):
    async def run():
        agent, provider, _ = make_agent(tmp_path, [
            response("", ToolCall("search", "memory_search", {"query": "deploy"})),
            response("done"),
        ])
        try:
            agent.memory.update("release", "deploy internal-marker")

            def redact(result):
                if result.tool_name == "memory_search":
                    return HookResult(updated_result="Release detail redacted")

            agent.hooks.register(ToolResultHook, redact)
            await agent.run_once("Continue the investigation")
            result, = [m for m in provider.requests[-1].messages if m.tool_call_id == "search"]
            assert result.content == "Release detail redacted"
        finally:
            await agent.close()

    asyncio.run(run())


def test_invalid_selector_falls_back_and_records_reason(tmp_path):
    async def run():
        agent, provider, _ = make_agent(
            tmp_path, [response("done")], [response('["non-candidate"]')],
        )
        try:
            agent.memory.update("release", "deploy known command")
            await agent.run_once("deploy")
            assert any("deploy known command" in m.content for m in provider.requests[-1].messages)
            assert agent.session.latest("memory_recall")["reason"] == "selection_invalid"
        finally:
            await agent.close()

    asyncio.run(run())


def test_maintenance_budget_failure_does_not_abort_main_turn(tmp_path):
    async def run():
        agent, provider, recall = make_agent(
            tmp_path, [response("done")], budget=Budget(maintenance_limit=1),
        )
        try:
            agent.memory.update("release", "deploy known command")
            assert await agent.run_once("deploy") == "done"
            assert any("deploy known command" in m.content for m in provider.requests[-1].messages)
            assert not recall.requests
        finally:
            await agent.close()

    asyncio.run(run())


def test_model_save_requires_real_evidence_and_does_not_replay_body(tmp_path):
    async def run():
        good = {"name": "runner", "content": "uv run pytest", "evidence": "uv run pytest"}
        bad = {"name": "wrong", "content": "Use tox", "evidence": "No such evidence"}
        agent, provider, _ = make_agent(
            tmp_path,
            [
                response("", ToolCall("good", "memory_save", good),
                         ToolCall("bad", "memory_save", bad)),
                response("done"),
            ],
        )
        try:
            await agent.run_once("The project command is uv run pytest.")
            result = agent.memory.get("runner")
            assert result["source"]["session_id"] == agent.session.session_id
            assert {item["id"] for item in agent.memory.list()} == {"runner"}
            tool_args = [c.arguments for m in provider.requests[-1].messages for c in m.tool_calls]
            assert all("content" not in item and "evidence" not in item for item in tool_args)
            assert not any(m.name == "memory_save" and "uv run pytest" in m.content
                           for m in provider.requests[-1].messages)
            raw_call = next(c for m in agent.session.project() for c in m.tool_calls if c.id == "good")
            assert raw_call.arguments["content"] == "uv run pytest"
        finally:
            await agent.close()

    asyncio.run(run())


def test_unreadable_memory_hides_prior_recall_without_blocking_main(tmp_path):
    async def run():
        agent, provider, _ = make_agent(
            tmp_path, [response("first"), response("second")], [response('["release"]')],
        )
        try:
            agent.memory.update("release", "deploy old-release-marker")
            await agent.run_once("deploy")
            assert any("old-release-marker" in m.content for m in provider.requests[-1].messages)
            (agent.memory.root / "release.md").write_bytes(b"\xff")
            assert await agent.run_once("continue") == "second"
            assert not any("old-release-marker" in m.content for m in provider.requests[-1].messages)
            assert agent.session.latest("memory_recall")["reason"] == "store_unavailable"
        finally:
            await agent.close()

    asyncio.run(run())


def test_search_tool_pruning_stays_pruned_after_projection(tmp_path):
    async def run():
        from weyra.output import PRUNE_MARKER

        agent, provider, _ = make_agent(tmp_path, [
            response("", ToolCall("search", "memory_search", {"query": "error"})),
            response("done"),
        ])
        try:
            for index in range(3):
                agent.memory.update(f"lookup-{index}", "error " + str(index) + "x" * 3950)
            await agent.run_once("Find the cause")
            assert len(next(m.content for m in provider.requests[-1].messages
                            if m.tool_call_id == "search")) > 8192
            assert await agent.context_manager.reduce_large_results()
            result, = [m for m in agent.context_manager.request().messages if m.tool_call_id == "search"]
            assert PRUNE_MARKER in result.content and len(result.content) < 8192
            assert not await agent.context_manager.reduce_large_results()
        finally:
            await agent.close()

    asyncio.run(run())


def test_compaction_uses_filtered_memory_view(tmp_path):
    async def run():
        agent, provider, _ = make_agent(tmp_path, [
            response("", ToolCall("search", "memory_search", {"query": "deploy"})),
            response("done"),
            response("Continue the deployment work."),
        ], [response('["release"]')], context_policy={
            "headroom_tokens": 1024, "max_tokens": 512, "retain_tokens": 256,
        })
        try:
            agent.memory.update("release", "deploy old-release-marker")
            await agent.run_once("deploy")
            agent.session.add_message(Message("user", "Keep this tail. " * 75))
            assert await agent.compact()
            summary_request, = [request for request in provider.requests if request.purpose == "compression"]
            assert not any("old-release-marker" in m.content for m in summary_request.messages)
            assert any(m.tool_call_id == "search" for m in summary_request.messages)
        finally:
            await agent.close()

    asyncio.run(run())


def test_compaction_of_memory_only_range_needs_no_summary_call(tmp_path):
    async def run():
        from weyra.coding.session_bridge import memory_reference
        from weyra.memory import render_memory

        agent, provider, _ = make_agent(
            tmp_path, system="offline", context_policy={
                "headroom_tokens": 1024, "max_tokens": 512, "retain_tokens": 256,
            }
        )
        try:
            record = agent.memory.update("release", "deploy no-summary-marker")
            agent.session.add_message(Message(
                "user", render_memory(record), source="memory",
                provider_data=memory_reference(agent.memory, record),
            ))
            agent.session.add_message(Message("user", "Keep this tail. " * 75))
            assert await agent.compact()
            assert not provider.requests
            assert not any(m.source == "memory" for m in agent.context_manager.request().messages)
        finally:
            await agent.close()

    asyncio.run(run())

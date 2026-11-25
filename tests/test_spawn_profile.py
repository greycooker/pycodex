import pytest

from pycodex import AgentsManager, AssistantMessage, ContextConfig, ModelResponse, ToolCall
from pycodex import bootstrap
from pycodex.bootstrap import ProfileModelFactory
from pycodex.model import ResponsesProviderConfig
from pycodex.protocol import AgentMessage
from pycodex.tools.spawn_agent_tool import SpawnAgentTool
from tests.fakes import ScriptedModelClient, wait_for_runtime_idle


class FakeProfiles:
    def __init__(self, clients):
        self.clients = clients
        self.calls = []

    def profiles(self):
        return sorted(self.clients)

    def __call__(self, profile):
        if profile not in self.clients:
            raise ValueError("unknown profile: " + profile)
        self.calls.append(profile)
        return self.clients[profile], ContextConfig(model_auto_compact_token_limit=1234)


def make_root(tmp_path, root_model, factory):
    return AgentsManager(
        root_model, ContextConfig(cwd=tmp_path, codex_home=tmp_path),
        model_factory=factory,
    ).create_root_runtime()


@pytest.mark.asyncio
async def test_profile_child_uses_profile_client_and_reports_to_parent(tmp_path):
    root_model = ScriptedModelClient([ModelResponse([AssistantMessage("root")])], model="claude")
    gpt = ScriptedModelClient([ModelResponse([AssistantMessage("gpt done")])], model="gpt")
    factory = FakeProfiles({"gpt-profile": gpt})
    root = make_root(tmp_path, root_model, factory)
    manager = root.agents_manager
    try:
        path = await manager.spawn_agent(
            root.agent.agent_id, "worker", "do it", fork_turns="none",
            profile="gpt-profile",
        )
        child = manager.get_runtime(manager._resolve_agent_id(root.agent.agent_id, path))
        await wait_for_runtime_idle(child)
        assert factory.calls == ["gpt-profile"]
        assert child.agent.model_client.model == "gpt"
        assert child.agent.model_client._openai_subagent == "collab_spawn"
        assert child.agent.context_manager.config.model_auto_compact_token_limit == 1234
        assert root_model.call_count == 0
        notes = [item for item in root._steer_queue if isinstance(item, AgentMessage)]
        assert notes and notes[-1].text.endswith("gpt done")
    finally:
        await root.close()


@pytest.mark.asyncio
async def test_profile_spawn_validation(tmp_path):
    root_model = ScriptedModelClient([ModelResponse([AssistantMessage("root")])])
    root = make_root(tmp_path, root_model, FakeProfiles({}))
    manager = root.agents_manager
    try:
        with pytest.raises(ValueError, match="fork_turns"):
            await manager.spawn_agent(
                root.agent.agent_id, "a", "x", fork_turns="all", profile="p",
            )
        with pytest.raises(ValueError, match="unknown profile"):
            await manager.spawn_agent(
                root.agent.agent_id, "b", "x", fork_turns="none", profile="p",
            )
        assert [a["agent_path"] for a in manager.list_agents(root.agent.agent_id)] == ["/root"]
    finally:
        await root.close()

    plain = AgentsManager(root_model, ContextConfig(cwd=tmp_path, codex_home=tmp_path))
    plain_root = plain.create_root_runtime()
    try:
        with pytest.raises(ValueError, match="not configured"):
            await plain.spawn_agent(
                plain_root.agent.agent_id, "c", "x", fork_turns="none", profile="p",
            )
    finally:
        await plain_root.close()


@pytest.mark.asyncio
async def test_spawn_profile_tool_is_separate_and_runs_child(tmp_path):
    gem = ScriptedModelClient([ModelResponse([AssistantMessage("reviewed")])], model="gemini")

    def respond(prompt, count):
        if count == 1:
            return ModelResponse([ToolCall(
                "spawn", "spawn_profile_agent",
                {"task_name": "reviewer", "message": "review", "profile": "gem"},
            )])
        return ModelResponse([AssistantMessage("root done")])

    root_model = ScriptedModelClient(response_factory=respond)
    root = make_root(tmp_path, root_model, FakeProfiles({"gem": gem}))
    names = root.agent.tool_registry.names()
    assert "spawn_profile_agent" in names
    tool = root.agent.tool_registry.get_tool("spawn_profile_agent")
    assert tool.input_schema["properties"]["profile"]["enum"] == ["gem"]
    assert "gem" in tool.description
    spawn = root.agent.tool_registry.get_tool("collaboration.spawn_agent") or next(
        t for t in root.agent.tool_registry.tools() if t.name == "spawn_agent"
    )
    assert spawn.input_schema is SpawnAgentTool.input_schema
    plain = AgentsManager(
        root_model, ContextConfig(cwd=tmp_path, codex_home=tmp_path),
    ).create_root_runtime()
    assert "spawn_profile_agent" not in plain.agent.tool_registry.names()
    await plain.close()
    await root.start()
    try:
        result = await root.submit_user_turn("go")
        assert result.output_text == "root done"
        agents = root.agents_manager.list_agents(root.agent.agent_id)
        assert [a["agent_path"] for a in agents] == ["/root", "/root/reviewer"]
        child = root.agents_manager.get_runtime(agents[1]["agent_id"])
        assert child.agent.model_client.model == "gemini"
    finally:
        await root.close()


def test_profile_factory_shares_compat_server(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text(
        'model = "base"\nmodel_provider = "p"\n'
        '[model_providers.p]\nbase_url = "https://example.invalid/v1"\n'
        'env_key = "TEST_KEY"\nwire_api = "responses"\n',
        encoding="utf-8",
    )
    (tmp_path / "claude.config.toml").write_text(
        'model = "claude-x"\ncompat_api = "messages"\nmodel_auto_compact_token_limit = 777\n',
        encoding="utf-8",
    )
    (tmp_path / "gpt.config.toml").write_text('model = "gpt-x"\n', encoding="utf-8")
    launched = []

    class FakeServer:
        base_url = "http://127.0.0.1:1/v1"

        def stop(self):
            pass

    def launch(*args, **kwargs):
        launched.append((args, kwargs))
        return FakeServer()

    monkeypatch.setattr(bootstrap, "launch_chat_completion_compat_server", launch)
    monkeypatch.setattr(bootstrap, "_SHARED_COMPAT_SERVERS", {})
    factory = ProfileModelFactory(tmp_path / "config.toml")
    assert factory.profiles() == ["claude", "gpt"]
    first, context = factory("claude")
    second, _ = factory("claude")
    gpt, _ = factory("gpt")
    assert len(launched) == 1
    assert launched[0][1]["outcomming_api"] == "messages"
    assert first.model == second.model == "claude-x"
    assert first.endpoint.startswith("http://127.0.0.1:1")
    assert context.model_auto_compact_token_limit == 777
    assert gpt.model == "gpt-x" and gpt.endpoint.startswith("https://example.invalid")
    with pytest.raises(ValueError, match="unknown profile"):
        factory("missing")
    assert isinstance(first._config, ResponsesProviderConfig)

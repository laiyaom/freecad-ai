"""Test Codex's model picker and turn routing without consuming a subscription."""

from unittest.mock import Mock

import pytest

from freecad_ai.config import AppConfig
from freecad_ai.llm.codex_subscription import CodexAppServer, CodexRequestError, _codex_executable


def test_model_selection_round_trips_in_config():
    cfg = AppConfig(chat_backend="codex", codex_model="chosen-model",
                    codex_reasoning_effort="high")
    loaded = AppConfig.from_dict(cfg.to_dict())
    assert loaded.chat_backend == "codex"
    assert loaded.codex_model == "chosen-model"
    assert loaded.codex_reasoning_effort == "high"
    assert AppConfig.from_dict({}).codex_model == ""
    assert AppConfig.from_dict({}).codex_reasoning_effort == ""


def test_model_catalog_follows_pages_and_skips_hidden_models():
    server = CodexAppServer(lambda: False)
    server._request = Mock(side_effect=[
        {"data": [{"model": "one"}, {"model": "hidden", "hidden": True}],
         "nextCursor": "next"},
        {"data": [{"model": "two"}], "nextCursor": None},
    ])
    assert [model["model"] for model in server.list_models()] == ["one", "two"]
    assert server._request.call_args_list[1].args[1]["cursor"] == "next"


def test_configured_model_for_default_picker():
    server = CodexAppServer(lambda: False)
    server._request = Mock(return_value={"config": {"model": "local-model"}})
    assert server.configured_model() == "local-model"
    server._request.assert_called_once_with("config/read", {"includeLayers": False})


def test_effort_picker_follows_model_catalog(monkeypatch):
    from types import SimpleNamespace
    from freecad_ai.ui import chat_widget
    from freecad_ai.ui.compat import QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = AppConfig(codex_model="first", codex_reasoning_effort="high")
    monkeypatch.setattr(chat_widget, "get_config", lambda: cfg)
    monkeypatch.setattr(chat_widget, "save_current_config", Mock())
    dock = SimpleNamespace(
        conversation=SimpleNamespace(codex_selection=None),
        codex_effort_combo=QtWidgets.QComboBox(),
        _turn_open=False,
        _codex_configured_model="",
        _codex_models=[
            {"model": "first", "defaultReasoningEffort": "low",
             "supportedReasoningEfforts": [{"reasoningEffort": "low"},
                                           {"reasoningEffort": "high"}]},
            {"model": "second", "isDefault": True, "defaultReasoningEffort": "medium",
             "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
        ],
    )
    combo = dock.codex_effort_combo
    sync = chat_widget.ChatDockWidget._sync_codex_efforts
    sync(dock)
    assert combo.currentData() == "high"
    assert [combo.itemData(i) for i in range(combo.count())] == ["", "low", "high"]
    cfg.codex_model = "second"
    sync(dock)
    assert combo.currentData() == ""
    assert cfg.codex_reasoning_effort == "high"
    dock.conversation.codex_selection = None
    assert combo.itemText(0) == "Default"
    assert [combo.itemData(i) for i in range(combo.count())] == ["", "medium"]
    cfg.codex_model = ""
    sync(dock)
    assert combo.findData("medium") == 1
    assert combo.findData("high") == -1
    dock._codex_configured_model = "first"
    sync(dock)
    assert combo.findData("high") >= 0
    assert combo.findData("medium") == -1
    combo.deleteLater()


@pytest.mark.parametrize("model", ["", "chosen-model"])
@pytest.mark.parametrize("can_create_document", [False, True])
@pytest.mark.parametrize("effort", ["", "high"])
def test_turn_routes_to_selected_model(model, can_create_document, effort):
    server = CodexAppServer(lambda: False)
    server._workspace = Mock(name="workspace")
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": model or "default"})
    server._send = Mock()
    server._receive = Mock(side_effect=[
        {"method": "item/agentMessage/delta", "params": {"threadId": "t", "delta": "OK"}},
        {"method": "turn/completed", "params": {"threadId": "t", "turn": {"status": "completed"}}},
    ])
    on_text = Mock()
    tools = [{"name": "create_document", "description": "Create a document",
              "inputSchema": {"type": "object"}}] if can_create_document else []
    server.turn("Instructions", [{"role": "user", "content": "Hello"}],
                tools, on_text, Mock(), model=model, effort=effort)
    method, params = server._request.call_args.args
    assert method == "thread/start"
    assert params["model"] == (model or None)
    assert params["modelProvider"] == "openai"
    assert not params["allowProviderModelFallback"]
    assert bool(params["dynamicTools"]) == can_create_document
    assert ("call create_document before inspecting" in
            params["baseInstructions"]) == can_create_document
    turn_request = server._send.call_args.args[0]
    assert turn_request["method"] == "turn/start"
    assert turn_request["params"].get("effort", "") == effort
    on_text.assert_called_once_with("OK")


def test_turn_rejects_unexpected_model_substitution():
    server = CodexAppServer(lambda: False)
    server._workspace = Mock()
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": "other"})
    server._send = Mock()
    with pytest.raises(RuntimeError, match="instead of chosen-model"):
        server.turn("Instructions", [], [], Mock(), Mock(), model="chosen-model")
    server._send.assert_not_called()


def test_subscription_resumes_only_unsent_messages_and_reports_compaction():
    server = CodexAppServer(lambda: False)
    server._workspace = Mock()
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": "chosen"})
    server._send = Mock()
    server._receive = Mock(side_effect=[
        {"method": "thread/tokenUsage/updated", "params": {"threadId": "t",
            "tokenUsage": {"last": {"totalTokens": 123}}}},
        {"method": "thread/compacted", "params": {"threadId": "t"}},
        {"method": "item/completed", "params": {"threadId": "t",
                                                 "item": {"type": "contextCompaction"}}},
        {"method": "turn/completed", "params": {"threadId": "t", "turn": {"status": "completed"}}},
    ])
    on_compacted = Mock()
    thread = server.turn("Updated instructions", [{"role": "user", "content": "Old history"}],
                         [], Mock(), Mock(), model="chosen", effort="low", thread_id="t",
                         new_messages=[{"role": "user", "content": "Follow-up"}],
                         on_compacted=on_compacted)
    method, params = server._request.call_args.args
    assert method == "thread/resume"
    assert params["threadId"] == thread == "t"
    assert params["excludeTurns"] is True
    assert params["model"] == "chosen"
    assert "Updated instructions" in params["baseInstructions"]
    assert server._send.call_args.args[0]["params"]["input"] == [
        {"type": "text", "text": "[user]"}, {"type": "text", "text": "Follow-up"}]
    on_compacted.assert_called_once_with()
    assert server.token_usage["last"]["totalTokens"] == 123


def test_subscription_recovers_missing_native_thread_with_local_history():
    server = CodexAppServer(lambda: False)
    server._workspace = Mock()
    server._request = Mock(side_effect=[CodexRequestError("no rollout found for thread id old"),
                                        {"thread": {"id": "new"}, "model": "default"}])
    server._send = Mock()
    server._receive = Mock(return_value={"method": "turn/completed", "params": {
        "threadId": "new", "turn": {"status": "completed"}}})
    restarted = Mock()
    result = server.turn("Instructions", [{"role": "user", "content": "Local history"}],
                         [], Mock(), Mock(), thread_id="old", new_messages=[], on_restarted=restarted)
    assert result == "new"
    assert server._request.call_args.args[0] == "thread/start"
    assert server._request.call_args.args[1]["ephemeral"] is False
    assert server._send.call_args.args[0]["params"]["input"][-1]["text"] == "Local history"
    restarted.assert_called_once_with()


def test_api_key_keeps_ephemeral_thread():
    server = CodexAppServer(lambda: False, api_key="example")
    server._workspace = Mock()
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": "default"})
    server._send = Mock()
    server._receive = Mock(return_value={"method": "turn/completed", "params": {
        "threadId": "t", "turn": {"status": "completed"}}})
    result = server.turn("Instructions", [], [], Mock(), Mock(), thread_id="old", new_messages=[])
    assert result == ""
    assert server._request.call_args.args[0] == "thread/start"
    assert server._request.call_args.args[1]["ephemeral"] is True


def test_native_resume_error_is_not_retried_as_a_new_thread():
    server = CodexAppServer(lambda: False)
    server._workspace = Mock()
    server._request = Mock(side_effect=CodexRequestError("workspace unavailable"))
    server._send = Mock()
    with pytest.raises(CodexRequestError, match="workspace unavailable"):
        server.turn("Instructions", [], [], Mock(), Mock(), thread_id="old", new_messages=[])
    assert server._request.call_count == 1
    server._send.assert_not_called()


def test_worker_sends_only_messages_after_native_checkpoint(monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace
    from freecad_ai.core.conversation import Conversation, CodexSession
    from freecad_ai.ui.chat_widget import _CodexWorker

    history = Conversation()
    history.add_user_message("Earlier" * 30000)
    history.add_assistant_message("Answered")
    history.codex_session = CodexSession("native-thread", 2, sha256(b"[]").hexdigest())
    history.add_user_message("Follow-up")
    server = Mock()
    server.turn.return_value = "native-thread"
    server.__enter__ = Mock(return_value=server)
    server.__exit__ = Mock(return_value=False)
    server.turn_dispatched = True
    monkeypatch.setattr("freecad_ai.llm.codex_subscription.CodexAppServer", Mock(return_value=server))
    worker = SimpleNamespace(
        _work=history.fork_for_turn(), start_index=history.window_start(), registry=None,
        isInterruptionRequested=lambda: False, api_key=None, model="", effort="", system_prompt="SYS",
        _on_codex_text=Mock(), _on_codex_tool=Mock(), _emit=Mock(), fallback_note=Mock(),
        response_finished=Mock(), error_occurred=Mock(), _full_response="")
    _CodexWorker.run(worker)
    assert "Earlier" in server.turn.call_args.args[1][0]["content"]
    kwargs = server.turn.call_args.kwargs
    assert kwargs["thread_id"] == worker.completed_thread_id == "native-thread"
    assert kwargs["new_messages"] == [{"role": "user", "content": "Follow-up"}]
    worker._emit.assert_called_once_with(worker.response_finished, "")
    assert worker.retry_checkpoint is None

    # A login failure before turn/start retains the acknowledged checkpoint.
    server.__enter__.side_effect = RuntimeError("Login unavailable")
    server.turn_dispatched = False
    worker._emit.reset_mock()
    _CodexWorker.run(worker)
    assert worker.retry_checkpoint == history.codex_session
    worker._emit.assert_called_once_with(worker.error_occurred, "Login unavailable")


def test_codex_continues_past_legacy_tool_iteration_limit(monkeypatch):
    from types import SimpleNamespace
    from freecad_ai.ui.chat_widget import _CodexWorker

    monkeypatch.setattr("freecad_ai.hooks.fire_hook", lambda *args: {})
    registry = Mock()
    registry.get.return_value.main_thread = False
    registry.execute.return_value = SimpleNamespace(success=True, output="ok", error="")
    worker = SimpleNamespace(
        isInterruptionRequested=lambda: False,
        _max_tool_turns=30,
        _tool_results=[],
        _tool_timeline=[],
        _full_response="",
        _emit=Mock(),
        tool_call_started=Mock(),
        tool_call_finished=Mock(),
        registry=registry,
    )
    for i in range(31):
        success, output = _CodexWorker._on_codex_tool(worker, "test_tool", {}, str(i))
        assert success and output == "ok"
    assert registry.execute.call_count == 31


def test_desktop_codex_takes_precedence_over_old_path_cli(monkeypatch):
    from freecad_ai.llm import codex_subscription as module
    desktop = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    monkeypatch.setattr(module.os.path, "isfile", lambda path: path == desktop)
    monkeypatch.setattr(module.os, "access", lambda path, mode: path == desktop)
    monkeypatch.setattr(module.shutil, "which", lambda name: "/opt/homebrew/bin/codex")
    assert _codex_executable() == desktop


def test_codex_access_modes_keep_separate_model_and_effort():
    cfg = AppConfig(chat_backend="codex", codex_model="subscription-model",
                    codex_reasoning_effort="high")
    cfg.chat_backend = "codex_api"
    cfg.selected_codex_model = "api-model"
    cfg.selected_codex_effort = "low"
    cfg.codex_api_key = "file:/some-key-file"
    loaded = AppConfig.from_dict(cfg.to_dict())
    assert loaded.uses_codex
    assert loaded.codex_auth_key == "file:/some-key-file"
    assert loaded.selected_codex_model == "api-model"
    assert loaded.selected_codex_effort == "low"
    loaded.chat_backend = "codex"
    assert loaded.codex_auth_key is None
    assert loaded.selected_codex_model == "subscription-model"
    assert loaded.selected_codex_effort == "high"
    loaded.chat_backend = "provider"
    assert not loaded.uses_codex


def test_api_login_uses_isolated_home_and_cleans_it(monkeypatch):
    from pathlib import Path
    from freecad_ai.llm import codex_subscription as module

    monkeypatch.setenv("CODEX_HOME", "/shared-user-codex-home")
    monkeypatch.setenv("OPENAI_API_KEY", "inherited-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(module, "_codex_executable", lambda: "codex")
    process = Mock()
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(module.subprocess, "Popen", popen)
    monkeypatch.setattr(module.threading, "Thread", Mock())
    server = CodexAppServer(lambda: False, api_key="test-api-key")
    server._request = Mock(side_effect=[{}, {"type": "apiKey"}, {"account": {"type": "apiKey"}}])
    server._send = Mock()
    with server:
        env = popen.call_args.kwargs["env"]
        home = Path(env["CODEX_HOME"])
        assert home.is_dir()
        assert str(home) != "/shared-user-codex-home"
        assert "OPENAI_API_KEY" not in env
        assert "OPENAI_BASE_URL" not in env
        assert 'cli_auth_credentials_store="file"' in popen.call_args.args[0]
        assert "test-api-key" not in popen.call_args.args[0]
        server._request.assert_any_call("account/login/start",
                                        {"type": "apiKey", "apiKey": "test-api-key"})
    assert not home.exists()
    assert module.os.environ["CODEX_HOME"] == "/shared-user-codex-home"


def test_default_install_keeps_all_api_presets_unselected(tmp_config_dir):
    from freecad_ai.config import load_config, save_config, ProviderConfig, PROVIDER_PRESETS

    fresh = load_config()
    assert fresh.chat_backend == "codex"
    assert set(fresh.profiles) == set(PROVIDER_PRESETS)
    assert fresh.active_profile == ""
    assert "provider" not in fresh.to_dict()
    assert all(profile == ProviderConfig.from_preset(label)
               for label, profile in fresh.profiles.items())
    del fresh.profiles["gemini"]
    save_config(fresh)
    assert "gemini" not in load_config().profiles
    assert load_config().active_profile == ""

    preset = ProviderConfig.from_preset("openai")
    for label, profile in (("anthropic", ProviderConfig()),
                           ("anthropic", preset), ("openai", preset)):
        save_config(AppConfig(chat_backend="codex", profiles={label: profile}))
        restored = load_config()
        assert set(restored.profiles) == set(PROVIDER_PRESETS)
        assert restored.active_profile == ""
        assert restored.profiles["anthropic"].name == "anthropic"

    local = ProviderConfig.from_preset("ollama")
    save_config(AppConfig(chat_backend="codex", profiles={"local": local}))
    assert load_config().profiles["local"] == local

    configured = AppConfig(chat_backend="codex",
                           profiles={"anthropic": ProviderConfig(api_key="example")},
                           active_profile="anthropic")
    save_config(configured)
    assert load_config().active_profile == ""
    assert load_config().profiles["anthropic"].api_key == "example"
    configured.chat_backend = "provider"
    save_config(configured)
    restored = load_config()
    assert restored.chat_backend == "provider"
    assert restored.active_profile == "anthropic"


def test_old_codex_api_credentials_migrate_to_openai(tmp_config_dir):
    from freecad_ai.config import load_config, save_config, ProviderConfig

    save_config(AppConfig(chat_backend="codex_api"))
    assert load_config().chat_backend == "codex"

    save_config(AppConfig(chat_backend="codex_api", codex_api_key="example",
                          codex_api_model="gpt-5", codex_api_reasoning_effort="high"))
    cfg = load_config()
    assert cfg.chat_backend == "provider"
    assert cfg.active_profile == "openai"
    assert cfg.profiles["openai"].api_key == "example"
    assert cfg.profiles["openai"].model == "gpt-5"
    assert cfg.profiles["openai"].thinking == "high"
    assert cfg.codex_api_key == ""
    assert load_config().active_profile == "openai"

    gateway = ProviderConfig(name="openai", base_url="https://example.invalid/v1",
                             model="custom")
    save_config(AppConfig(chat_backend="codex", codex_api_key="example",
                          profiles={"openai": gateway}))
    cfg = load_config()
    assert cfg.chat_backend == "codex"
    assert cfg.active_profile == ""
    assert cfg.profiles["openai"] == gateway
    assert cfg.profiles["OpenAI 2"].api_key == "example"
    assert cfg.profiles["OpenAI 2"].base_url == "https://api.openai.com/v1"
    assert cfg.codex_api_key == ""
    assert load_config().profiles == cfg.profiles


def test_old_codex_key_reuses_existing_official_openai_profile(tmp_config_dir):
    from freecad_ai.config import load_config, save_config, ProviderConfig

    profile = ProviderConfig.from_preset("openai")
    profile.model = "custom-api-model"
    profile.params = {"temperature": 0.7}
    save_config(AppConfig(chat_backend="codex", codex_api_key="example",
                          profiles={"openai": profile}))
    cfg = load_config()
    assert cfg.profiles["openai"].model == "custom-api-model"
    assert cfg.profiles["openai"].params == {"temperature": 0.7}
    assert cfg.profiles["openai"].api_key == "example"
    assert "OpenAI 2" not in cfg.profiles
    assert cfg.active_profile == ""
    assert cfg.chat_backend == "codex"


def test_unlisted_model_preserves_effort():
    from freecad_ai.ui.compat import QtWidgets
    from freecad_ai.ui.codex_models import fill_effort_combo

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    combo = QtWidgets.QComboBox()
    assert fill_effort_combo(combo, [{"model": "old"}], "", "new", "high") == "high"


def test_catalog_shares_inflight_and_cached_requests(monkeypatch):
    from freecad_ai.ui.compat import QtWidgets
    from freecad_ai.ui.codex_models import SubscriptionCatalog, CodexModelsWorker

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    catalog = SubscriptionCatalog(app)
    start = Mock()
    monkeypatch.setattr(CodexModelsWorker, "start", start)
    catalog.refresh()
    catalog.refresh(force=True)
    catalog.worker.models_ready.emit([{"model": "first"}], "first", "Plus")
    catalog.worker.finished.emit()
    catalog.refresh()
    start.assert_called_once()
    assert catalog.status == "Connected · Plus"
    catalog.refresh(force=True)
    catalog.worker.error_occurred.emit("Sign in")
    catalog.worker.finished.emit()
    assert catalog.models is None and "Sign in" in catalog.status


def test_connection_reuse_and_recovery(monkeypatch):
    from freecad_ai.llm import codex_subscription as transport
    servers = []

    def create(interrupted):
        server = Mock(account={"type": "chatgpt"})
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock()
        server._process.poll.return_value = None
        server._request.return_value = {"account": server.account}
        servers.append(server)
        return server

    monkeypatch.setattr(transport, "CodexAppServer", create)
    pool = transport.SubscriptionConnection()
    with pool.acquire(lambda: False) as first:
        first.turn_dispatched = True
        first.token_usage = {"last": 100}
        first.completed_thread = "sample"
    first._request.assert_called_once_with("thread/unsubscribe", {"threadId": "sample"})
    with pool.acquire(lambda: False) as second:
        assert second is first and not second.turn_dispatched and not second.token_usage
        second._process.poll.return_value = -9
    with pytest.raises(transport.CodexInterrupted):
        with pool.acquire(lambda: False) as third:
            assert third is not first
            raise transport.CodexInterrupted()
    assert len(servers) == 2
    for server in servers:
        server.__exit__.assert_called_once()
    pool.close()
    with pytest.raises(transport.CodexInterrupted):
        with pool.acquire(lambda: False):
            pytest.fail("Closed pool accepted a turn")

"""Test Codex's model picker and turn routing without consuming a subscription."""

from unittest.mock import Mock

import pytest

from freecad_ai.config import AppConfig
from freecad_ai.llm.codex_subscription import CodexAppServer, _codex_executable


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
    assert combo.currentData() == cfg.codex_reasoning_effort == ""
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

"""Test Codex's model picker and turn routing without consuming a subscription."""

from unittest.mock import Mock

import pytest

from freecad_ai.config import AppConfig
from freecad_ai.llm.codex_subscription import CodexAppServer, _codex_executable


def test_model_selection_round_trips_in_config():
    cfg = AppConfig(chat_backend="codex", codex_model="chosen-model")
    loaded = AppConfig.from_dict(cfg.to_dict())
    assert loaded.chat_backend == "codex"
    assert loaded.codex_model == "chosen-model"
    assert AppConfig.from_dict({}).codex_model == ""


def test_model_catalog_follows_pages_and_skips_hidden_models():
    server = CodexAppServer(lambda: False)
    server._request = Mock(side_effect=[
        {"data": [{"model": "one"}, {"model": "hidden", "hidden": True}],
         "nextCursor": "next"},
        {"data": [{"model": "two"}], "nextCursor": None},
    ])
    assert [model["model"] for model in server.list_models()] == ["one", "two"]
    assert server._request.call_args_list[1].args[1]["cursor"] == "next"


@pytest.mark.parametrize("model", ["", "chosen-model"])
def test_turn_routes_to_selected_model(model):
    server = CodexAppServer(lambda: False)
    server._workspace = Mock(name="workspace")
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": model or "default"})
    server._send = Mock()
    server._receive = Mock(side_effect=[
        {"method": "item/agentMessage/delta", "params": {"threadId": "t", "delta": "OK"}},
        {"method": "turn/completed", "params": {"threadId": "t", "turn": {"status": "completed"}}},
    ])
    on_text = Mock()
    server.turn("Instructions", [{"role": "user", "content": "Hello"}], [], on_text, Mock(), model=model)
    method, params = server._request.call_args.args
    assert method == "thread/start"
    assert params["model"] == (model or None)
    assert params["modelProvider"] == "openai"
    assert not params["allowProviderModelFallback"]
    assert params["dynamicTools"] == []
    on_text.assert_called_once_with("OK")


def test_turn_rejects_unexpected_model_substitution():
    server = CodexAppServer(lambda: False)
    server._workspace = Mock()
    server._request = Mock(return_value={"thread": {"id": "t"}, "model": "other"})
    server._send = Mock()
    with pytest.raises(RuntimeError, match="instead of chosen-model"):
        server.turn("Instructions", [], [], Mock(), Mock(), model="chosen-model")
    server._send.assert_not_called()


def test_desktop_codex_takes_precedence_over_old_path_cli(monkeypatch):
    from freecad_ai.llm import codex_subscription as module
    desktop = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    monkeypatch.setattr(module.os.path, "isfile", lambda path: path == desktop)
    monkeypatch.setattr(module.os, "access", lambda path, mode: path == desktop)
    monkeypatch.setattr(module.shutil, "which", lambda name: "/opt/homebrew/bin/codex")
    assert _codex_executable() == desktop

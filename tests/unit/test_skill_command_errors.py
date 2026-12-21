"""A /command whose skill returns {"error": ...} must say so in the chat.

Regression: _handle_skill_command only knew inject_prompt and output, so a
handler that raised (or optimize-skill's "No skills found") did nothing
visible at all.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

try:
    import PySide6  # noqa: F401
except ImportError:
    try:
        import PySide2  # noqa: F401
    except ImportError:
        pytest.skip("PySide6/PySide2 not available", allow_module_level=True)

from freecad_ai.core.conversation import Conversation  # noqa: E402
from freecad_ai.extensions import skills as skills_mod  # noqa: E402
from freecad_ai.ui import chat_widget as cw  # noqa: E402


@pytest.fixture
def broken_skill(tmp_path, monkeypatch):
    skill_dir = tmp_path / "skills" / "broken"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Broken\nA skill whose handler raises.\n")
    (skill_dir / "handler.py").write_text(
        "def execute(args):\n    raise RuntimeError('boom from handler')\n")
    monkeypatch.setattr(skills_mod, "SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setattr(skills_mod, "BUILTIN_SKILLS_DIR", str(tmp_path / "none"))


def _fake_dock():
    strip = MagicMock()
    strip.get_images.return_value = []
    strip.get_documents.return_value = []
    return SimpleNamespace(
        conversation=Conversation(), _attachment_strip=strip,
        _append_html=MagicMock(), _continue_send=MagicMock())


def test_handler_error_is_shown_in_chat(broken_skill):
    dock = _fake_dock()

    assert cw.ChatDockWidget._handle_skill_command(dock, "/broken") is True

    shown = "".join(c.args[0] for c in dock._append_html.call_args_list)
    assert "boom from handler" in shown
    dock._continue_send.assert_not_called()


@pytest.mark.parametrize("worker_type", [cw._LLMWorker, cw._CodexWorker])
def test_guide_only_reaches_current_turn(worker_type, tmp_config_dir):
    dock = _fake_dock()
    dock._attachment_strip.get_references.return_value = []
    dock._attachment_strip.get_images.return_value = [
        {"type": "image", "media_type": "image/png", "data": "AAAA"}]
    assert cw.ChatDockWidget._handle_skill_command(dock, "/gear 20 teeth")
    prompt = dock._continue_send.call_args.kwargs["skill_prompt"]
    worker = worker_type(dock.conversation, "system", skill_prompt=prompt)
    assert "result_shape" in str(worker._work.get_messages_for_api())
    dock.conversation.save()
    saved = Conversation.load(dock.conversation.conversation_id)
    assert len(saved.messages) == 1
    blocks = saved.messages[0]["content"]
    assert blocks[0]["text"] == "/gear 20 teeth" and blocks[1]["data"] == "AAAA"
    assert "result_shape" not in str(saved.messages)


def test_codex_gets_full_skill_but_history_keeps_receipt(tmp_config_dir, monkeypatch):
    from freecad_ai.tools.registry import ToolRegistry
    from freecad_ai.tools.freecad_tools import USE_SKILL, EXECUTE_CODE
    registry = ToolRegistry()
    registry.register(USE_SKILL)
    registry.register(EXECUTE_CODE)
    worker = cw._CodexWorker(Conversation(), "system", registry=registry)
    dispatch = MagicMock(return_value={"success": True, "output": "private skill guide"})
    monkeypatch.setattr(worker, "_execute_tool_on_main_thread", dispatch)
    ok, output = worker._on_codex_tool("use_skill", {"name": "gear"}, "1")
    assert ok and output == "private skill guide"
    assert "private skill guide" not in str(worker._tool_results)
    ok, output = worker._on_codex_tool("execute_code", {"code": "pass"}, "2")
    assert not ok and "isolated_label" in output
    assert dispatch.call_count == 1
    ok, _ = worker._on_codex_tool("execute_code", {"code": "pass", "isolated_label": "Gear"}, "3")
    assert ok and dispatch.call_count == 2

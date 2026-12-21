"""Exercise the chat layout with Qt's actual rich text engine."""

import base64

import pytest

from freecad_ai.ui.compat import QtCore, QtGui, QtWidgets
from freecad_ai.ui import chat_widget
from freecad_ai.ui.message_view import render_execution_result, render_tool_summary


@pytest.mark.parametrize("width", [320, 480])
def test_chat_content_wraps_to_viewport(width, monkeypatch, tmp_config_dir):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(chat_widget.ChatDockWidget, "_refresh_codex_models", lambda self: None)
    dock = chat_widget.ChatDockWidget()
    try:
        dock.resize(width, 640)
        dock.show()
        token = "unbroken_path_" + "x" * 700
        code = '    name = "' + token + '"'
        image = QtGui.QImage(1200, 800, QtGui.QImage.Format_RGB32)
        image.fill(QtGui.QColor("blue"))
        data = QtCore.QByteArray()
        buffer = QtCore.QBuffer(data)
        buffer.open(QtCore.QIODevice.WriteOnly)
        image.save(buffer, "PNG")
        dock.conversation.messages = [
            {"role": "user", "content": [
                {"type": "text", "text": "创建一个游戏手柄"},
                {"type": "image", "media_type": "image/png",
                 "data": base64.b64encode(bytes(data)).decode("ascii")},
            ]},
            {"role": "assistant", "content":
                "## 建模结果\n\n- 主体已创建\n- 路径：`" + token + "`\n\n"
                "```python\n" + code + "\n```"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call", "name": "execute_code", "arguments": {"code": token}},
            ]},
            {"role": "tool_result", "tool_call_id": "call",
             "content": "Error: " + token},
        ]
        dock._rerender_chat()
        dock._append_html(render_execution_result(False, token, token))
        dock._append_html(render_tool_summary([
            {"name": token, "success": True, "elapsed": 0.1, "turn": 0},
        ]))
        app.processEvents()

        settings, new_chat, load = dock._theme_ui_conflict_buttons
        assert max(btn.width() for btn in (settings, new_chat, load)) - min(
            btn.width() for btn in (settings, new_chat, load)
        ) <= 1
        assert settings.height() == new_chat.height() == load.height()
        assert settings.geometry().left() == dock.send_btn.geometry().left()
        assert settings.geometry().right() == dock.send_btn.geometry().right()

        display = dock.chat_display
        assert display.horizontalScrollBarPolicy() == QtCore.Qt.ScrollBarAlwaysOff
        assert display.horizontalScrollBar().maximum() == 0
        assert display.document().size().width() <= display.viewport().width()
        plain = display.toPlainText()
        assert "建模结果" in plain and "• 主体已创建" in plain
        assert code in plain
        assert "Error: " in plain
        assert token in plain

        dock._on_tool_call_finished("execute_code", "live", True, "done")
        dock._on_token("Live response: " + token)
        dock._on_token("\n    indented line")
        app.processEvents()
        assert display.horizontalScrollBar().maximum() == 0
        assert display.document().size().width() <= display.viewport().width()
        assert "done\nLive response: " in display.toPlainText()
        assert "\n    indented line" in display.toPlainText()
    finally:
        dock.close()
        dock.deleteLater()
        app.processEvents()


def test_subscription_defaults_refresh_the_active_chat_picker(monkeypatch, tmp_config_dir):
    from freecad_ai.config import get_config, notify_config_changed

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(chat_widget.ChatDockWidget, "_refresh_codex_models", lambda self: None)
    cfg = get_config()
    dock = chat_widget.ChatDockWidget()
    try:
        dock._codex_models = [
            {"model": "first", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            {"model": "second", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
        ]
        cfg.codex_model = "second"
        cfg.codex_reasoning_effort = "medium"
        notify_config_changed()
        assert dock.codex_model_combo.currentData() == "second"
        assert dock.codex_effort_combo.currentData() == "medium"
    finally:
        dock.close()
        dock.deleteLater()
        app.processEvents()

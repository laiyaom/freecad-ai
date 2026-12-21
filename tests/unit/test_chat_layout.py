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
        dock.codex_model_combo.setCurrentIndex(dock.codex_model_combo.findData("first"))
        dock.codex_effort_combo.setCurrentIndex(dock.codex_effort_combo.findData("high"))
        assert (cfg.codex_model, cfg.codex_reasoning_effort) == ("second", "medium")
        chat = dock.conversation
        chat.add_user_message("Test")
        chat.save()
        assert chat.fork_for_turn().codex_selection == ("first", "high")
        assert chat.load(chat.conversation_id).codex_selection == ("first", "high")
        dock._new_chat()
        assert dock.codex_model_combo.currentData() == "second"
        assert dock.codex_effort_combo.currentData() == "medium"
    finally:
        dock.close()
        dock.deleteLater()
        app.processEvents()


def test_stop_during_compaction_prevents_followup(monkeypatch, tmp_config_dir):
    from unittest.mock import Mock

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(chat_widget.ChatDockWidget, "_refresh_codex_models", lambda self: None)
    dock = chat_widget.ChatDockWidget()
    try:
        worker = chat_widget._CompactionWorker("history", parent=dock)
        dock._compaction_worker = worker
        worker.summary = "late summary"
        worker.finished.connect(dock._on_compaction_finished)
        dock._continue_send = Mock()
        dock._set_loading(True)
        dock._send_message()
        worker.finished.emit()
        assert not dock._detached_workers
        assert not dock._progress_timer.isActive()
        dock._continue_send.assert_not_called()
    finally:
        dock.close()
        dock.deleteLater()
        app.processEvents()


def test_table_format_and_streaming_scrollback(monkeypatch, tmp_config_dir):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(chat_widget.ChatDockWidget, "_refresh_codex_models", lambda self: None)
    dock = chat_widget.ChatDockWidget()
    try:
        dock.resize(320, 510)
        dock.show()
        display = dock.chat_display
        assert dock._progress.isHidden()
        dock.conversation.messages = [{"role": "assistant", "content": (
            "| 部件 | 参数 | 说明 |\n"
            "| --- | :---: | ---: |\n"
            "| 外壳 | `2 ** 3 * r` | `a|b` |\n\n"
            + "长段落\n\n" * 50 + "https://example.org/" + "a" * 500
        )}]
        dock._rerender_chat()
        app.processEvents()
        plain = display.toPlainText()
        assert "部件: 外壳" in plain and "参数: 2 ** 3 * r" in plain
        assert "说明: a|b" in plain and "| ---" not in plain
        assert display.horizontalScrollBar().maximum() == 0
        bar = display.verticalScrollBar()
        assert bar.maximum() > 100
        bar.setValue(55)
        dock._on_token("streaming" * 50)
        dock._append_html("<p>tool result</p>")
        app.processEvents()
        assert bar.value() == 55
        dock._rerender_chat()
        assert bar.value() == 55
        display.selectAll()
        selected = display.textCursor().selectedText()
        dock._on_token("new text")
        assert display.textCursor().hasSelection()
        assert display.textCursor().selectedText().startswith(selected)
    finally:
        dock.close()
        dock.deleteLater()
        app.processEvents()


def test_stream_batches_and_preserves_old_blocks(monkeypatch, tmp_config_dir):
    import time
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(chat_widget.ChatDockWidget, "_refresh_codex_models", lambda self: None)
    dock = chat_widget.ChatDockWidget()
    try:
        dock.conversation.messages = [{"role": "user", "content": "old"}] * 100
        dock._rerender_chat()
        display = dock.chat_display
        reader = display.document().find("old")
        display.setTextCursor(reader)
        dock._turn_start = len(dock.conversation.messages)
        dock._turn_anchor = display.document().characterCount() - 1
        dock._started_at = time.monotonic()
        dock._first_token = None
        dock._flush_count = dock._step_count = 0
        dock._turn_open = True
        dock._append_html("<p>streaming</p>")
        for _ in range(1000):
            dock._on_token("x")
        assert dock._flush_count == 0
        dock._append_html("<p>after</p>")
        assert dock._flush_count == 1
        assert "x" * 1000 in display.toPlainText()
        dock._on_token("tail")
        dock._on_response_finished("**completed**")
        app.processEvents()
        plain = display.toPlainText()
        assert "streaming" not in plain and "tail" not in plain
        assert plain.count("old") == 100 and plain.count("completed") == 1
        assert display.textCursor().selectedText() == "old"
        assert "2 updates" in dock._progress.toolTip()
    finally:
        dock.close()

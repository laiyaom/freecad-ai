"""The isolated path must never replay user code in the host."""
from unittest.mock import Mock

import pytest

from freecad_ai.core import executor, active_document
from freecad_ai.tools import freecad_tools


@pytest.mark.parametrize("failure", ["missing", "crash", "timeout", "cancel", "changed"])
def test_rejected_stage_cannot_edit_or_fall_back(monkeypatch, failure):
    doc = Mock()
    live = Mock()
    monkeypatch.setattr(freecad_tools, "execute_code", live)
    monkeypatch.setattr(active_document, "get_synced_active_document",
                        Mock(side_effect=[doc, Mock()]))
    monkeypatch.setattr(executor, "_find_freecad_cmd",
                        lambda: "" if failure == "missing" else "FreeCADCmd")
    child = Mock(return_value=Mock(returncode=-11))
    if failure == "timeout":
        child.side_effect = executor.subprocess.TimeoutExpired("cmd", 1)
    elif failure == "cancel":
        child.side_effect = RuntimeError("cancelled")
    elif failure == "changed":
        monkeypatch.setattr(executor, "_sandbox_test", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(executor, "_run_sandbox_process", child)
    result = freecad_tools._handle_execute_code("result_shape = Part.makeBox(3,4,5)", "Body")
    expected = {"missing": "unavailable", "crash": "CRASHED", "timeout": "timed out",
                "cancel": "cancelled", "changed": "document changed"}
    assert not result.success and expected[failure] in result.error
    live.assert_not_called()
    doc.addObject.assert_not_called()
    doc.openTransaction.assert_not_called()

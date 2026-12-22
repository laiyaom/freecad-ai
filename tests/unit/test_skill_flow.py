"""Automatic guide selection and event handling in both chat backends."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from freecad_ai.core.conversation import Conversation
from freecad_ai.extensions.skill_flow import SkillFlow, match_guides
from freecad_ai.tools.registry import ToolRegistry, ToolResult

CONTROLLER = ["complex-modeling", "surface-modeling", "isolated-modeling"]


@pytest.mark.parametrize("request_text, expected", [
    ("创建一个Xbox游戏手柄", CONTROLLER),
    ("Build an Xbox controller", CONTROLLER),
    ("制作一个带摇杆和扳机的手柄", CONTROLLER),
    ("创建一个可编辑的游戏手柄", CONTROLLER[:2] + ["partdesign-modeling"]),
    ("设计一个包含底座、支架和转轴的模型", ["complex-modeling", "isolated-modeling"]),
    ("Create a curved housing", CONTROLLER[1:]),
    ("创建一个参数化齿轮", ["partdesign-modeling"]),
    ("创建带沉头孔的游戏手柄", CONTROLLER + ["fastener-hole"]),
    ("制作一个齿轮", ["gear"]),
    ("Build a honeycomb", ["lattice"]),
    ("生成一个电子外壳", ["enclosure"]),
    ("先检查模型尺寸，再创建游戏手柄", CONTROLLER),
    ("先修复草图再创建参数化曲面", ["model-repair", "surface-modeling", "partdesign-modeling"]),
    ("Modify the existing Body with a loft", ["surface-modeling", "partdesign-modeling"]),
    ("只检查模型，不要修改游戏手柄", ["geometry-validation"]),
    ("检查模型尺寸", ["geometry-validation"]),
    ("Repair the broken solid", ["model-repair"]),
    ("创建一个简单方块", []),
    ("怎么创建一个Xbox游戏手柄？", []),
    ("Explain how to build a gear", []),
    ("修复 Python 脚本", []),
    ("/other build a gamepad", []),
])
def test_routes(request_text, expected):
    assert match_guides(request_text) == expected


def test_explicit_and_attachments(tmp_config_dir):
    assert match_guides("create a gamepad", "gear") == ["gear"]
    assert match_guides("gamepad", "complex-modeling") == CONTROLLER
    assert not SkillFlow.for_turn([{"role": "user", "content": [
        {"text": "hello"}, {"text": "create a gamepad"}]}])
    assert not SkillFlow.for_turn([{"role": "user", "content": "create a gamepad"},
                                   {"role": "user", "content": "hello"}])


def test_handler_and_budget():
    registry = Mock()
    registry.get_skill.side_effect = [
        SimpleNamespace(has_handler=True, body="skip"),
        SimpleNamespace(has_handler=False, body="x" * 7201),
        SimpleNamespace(has_handler=False, body="ok")]
    registry.render_references_manifest.return_value = ""
    flow = SkillFlow(CONTROLLER, registry)
    assert flow.loaded == ["isolated-modeling"]
    assert flow.isolated
    assert flow.deferred == ["surface-modeling"]
    assert "x" * 100 not in flow.prompt
    registry.execute_skill.assert_not_called()


def test_separate_event_budgets(tmp_config_dir):
    flow = SkillFlow.for_turn([{"role": "user", "content": "Create a gear"}])
    assert flow.isolated
    assert "[geometry-validation]" in flow.feedback("create_primitive", {}, True, "ok")
    assert flow.feedback("create_primitive", {}, True, "ok") == "ok"
    assert "[model-repair]" in flow.feedback("fillet_edges", {}, False, "bad")
    assert flow.blocked("pocket_sketch")
    flow.feedback("get_document_state", {}, False, "bad")
    assert flow.blocked("pocket_sketch")
    flow.feedback("get_document_state", {}, True, "ok")
    assert not flow.blocked("pocket_sketch")


@pytest.mark.parametrize("volume,valid", [(2, True), (0, False), (float("nan"), False)])
def test_named_solid(volume, valid):
    shape = SimpleNamespace(isNull=lambda: False, isValid=lambda: True,
                            Volume=volume, Solids=[1], BoundBox=SimpleNamespace(
                                XLength=1, YLength=2, ZLength=1))
    doc = Mock()
    doc.getObject.return_value = SimpleNamespace(Shape=shape, State=[])
    result = ToolResult(True, "done", {"name": "Part001"})
    with patch("freecad_ai.core.active_document.resolve_active_document", return_value=doc):
        SkillFlow.check_result("create_primitive", {}, result)
    assert result.success is valid
    assert "Checked Part001" in result.output if valid else "already applied" in result.error


@pytest.fixture
def turn(tmp_config_dir):
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    from freecad_ai.tools.freecad_tools import CREATE_PRIMITIVE, GET_DOCUMENT_STATE
    registry = ToolRegistry()
    registry.register(CREATE_PRIMITIVE)
    registry.register(GET_DOCUMENT_STATE)
    conversation = Conversation()
    conversation.add_user_message("创建一个Xbox游戏手柄")
    yield conversation, registry, SkillFlow.for_turn(conversation.messages)
    assert app


def test_api_turn(turn):
    from freecad_ai.ui.chat_widget import _LLMWorker
    from tests.unit._worker_harness import DONE, ScriptedClient, call, run_worker, text
    conversation, registry, flow = turn
    worker = _LLMWorker(conversation, "system", registry=registry, skill_flow=flow)
    client = ScriptedClient([[call("a", "create_primitive"), DONE], [text("ok"), DONE]])
    run_worker(worker, client)
    assert "[complex-modeling]" in str(client.sent[0]["messages"])
    assert "[geometry-validation]" in str(client.sent[1]["messages"])
    assert "[geometry-validation]" not in str(worker._tool_results)
    assert "[complex-modeling]" not in str(conversation.messages)


def test_subscription_recovery(turn):
    from freecad_ai.ui.chat_widget import _CodexWorker
    conversation, registry, flow = turn
    worker = _CodexWorker(conversation, "system", registry=registry, skill_flow=flow)
    execute = Mock(side_effect=[{"success": False, "error": "broken"},
                                {"success": True, "output": "doc"},
                                {"success": True, "output": "part"}])
    worker._execute_tool_on_main_thread = execute
    with patch("freecad_ai.hooks.fire_hook", return_value={}):
        call = worker._on_codex_tool
        assert "isolated_label" in call("execute_code", {}, "a")[1]
        assert "[model-repair]" in call("create_primitive", {}, "b")[1]
        assert "get_document_state" in call("create_primitive", {}, "c")[1]
        assert execute.call_count == 1
        assert call("get_document_state", {}, "d")[0]
        assert "[geometry-validation]" in call("create_primitive", {}, "e")[1]
    assert "[model-repair]" not in str(worker._tool_results)


def test_late_guide_can_reach_tools_omitted_by_reranking(turn):
    from freecad_ai.tools.freecad_tools import USE_SKILL
    from freecad_ai.ui.chat_widget import _LLMWorker
    from tests.unit._worker_harness import DONE, ScriptedClient, call, run_worker, text
    conversation, registry, _ = turn
    registry.register(USE_SKILL)
    worker = _LLMWorker(conversation, "system", registry=registry, filter_names={"use_skill"})
    load_guide = call("a", "use_skill")
    load_guide.tool_call.arguments["name"] = "complex-modeling"
    client = ScriptedClient([[load_guide, DONE], [text("ok"), DONE]])
    run_worker(worker, client)
    assert "create_primitive" not in str(client.sent[0]["tools"])
    assert "create_primitive" in str(client.sent[1]["tools"])

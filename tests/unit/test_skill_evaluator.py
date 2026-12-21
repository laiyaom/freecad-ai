"""Tests for skill evaluation framework."""
import json
import os
from freecad_ai.extensions.skill_evaluator import EvalResult, OptimizationState, compute_composite_score, _score_single


class TestEvalResult:
    def test_defaults(self):
        r = EvalResult(test_case="test")
        assert r.tool_calls == 0
        assert r.errors == 0
        assert r.retries == 0
        assert r.completed is False
        assert r.error_messages == []
        assert r.measurements == {}
        assert r.visual_score is None
        assert r.run_scores == []

    def test_with_values(self):
        r = EvalResult(
            test_case="100x60x40",
            tool_calls=12,
            errors=2,
            completed=True,
            error_messages=["Sketch not found"],
        )
        assert r.tool_calls == 12
        assert r.errors == 2
        assert len(r.error_messages) == 1


class TestOptimizationState:
    def test_init_creates_directory(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        assert os.path.isdir(tmp_path / "test-skill" / ".optimize")

    def test_save_and_get_original(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        state.save_original("# Original content")
        orig_path = tmp_path / "test-skill" / "SKILL.md.original"
        assert orig_path.read_text() == "# Original content"

    def test_save_original_not_overwritten(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        state.save_original("# First")
        state.save_original("# Second")
        orig_path = tmp_path / "test-skill" / "SKILL.md.original"
        assert orig_path.read_text() == "# First"

    def test_save_version(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        state.save_version(1, "# V1 content", score=0.65, kept=True)
        v1 = tmp_path / "test-skill" / ".optimize" / "v1.md"
        assert v1.read_text() == "# V1 content"

    def test_get_best_initial(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        content, score = state.get_best()
        assert content == ""
        assert score == 0.0

    def test_get_best_after_saves(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        state.save_version(1, "# V1", score=0.65, kept=True)
        state.save_version(2, "# V2", score=0.82, kept=True)
        state.save_version(3, "# V3", score=0.71, kept=False)
        content, score = state.get_best()
        assert content == "# V2"
        assert score == 0.82

    def test_history_persists(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        state.save_version(1, "# V1", score=0.65, kept=True)
        state.save_version(2, "# V2", score=0.82, kept=True)
        history = state.get_history()
        assert len(history) == 2
        assert history[0]["iteration"] == 1
        assert history[1]["score"] == 0.82

    def test_history_reload(self, tmp_path):
        state1 = OptimizationState("test-skill", base_dir=str(tmp_path))
        state1.save_version(1, "# V1", score=0.65, kept=True)
        state2 = OptimizationState("test-skill", base_dir=str(tmp_path))
        assert len(state2.get_history()) == 1

    def test_restore_best(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir(exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# Current")
        state.save_version(1, "# V1 best", score=0.90, kept=True)
        state.restore_best()
        assert (skill_dir / "SKILL.md").read_text() == "# V1 best"

    def test_is_config_stale(self, tmp_path):
        state = OptimizationState("test-skill", base_dir=str(tmp_path))
        config = {"model": "gpt-4o", "provider": "openai"}
        state.save_version(1, "# V1", score=0.65, kept=True, config=config)
        assert state.is_config_stale(config) is False
        assert state.is_config_stale({"model": "llama3", "provider": "ollama"}) is True


class TestScoring:
    def test_perfect_score(self):
        results = [EvalResult(
            test_case="test", tool_calls=10, errors=0, retries=0, completed=True,
        )]
        config = {
            "metrics": ["completion", "error_rate", "retries", "efficiency"],
            "weights": {"completion": 0.30, "error_rate": 0.25, "retries": 0.10, "efficiency": 0.10},
            "budget": 30,
        }
        score = compute_composite_score(results, config)
        assert score > 0.9

    def test_zero_score_not_completed(self):
        results = [EvalResult(test_case="test", completed=False, tool_calls=30)]
        config = {"metrics": ["completion"], "weights": {"completion": 1.0}, "budget": 30}
        score = compute_composite_score(results, config)
        assert score == 0.0

    def test_error_rate_reduces_score(self):
        results = [EvalResult(test_case="test", tool_calls=10, errors=5, completed=True)]
        config = {"metrics": ["error_rate"], "weights": {"error_rate": 1.0}, "budget": 30}
        score = compute_composite_score(results, config)
        assert abs(score - 0.5) < 0.01

    def test_geometric_correctness(self):
        results = [EvalResult(
            test_case="test", completed=True, tool_calls=10,
            measurements={"bbox": [100, 60, 40]},
        )]
        config = {
            "metrics": ["correctness"], "weights": {"correctness": 1.0}, "budget": 30,
            "test_cases": [{"args": "test", "expected_bbox": [100, 60, 40]}],
        }
        assert compute_composite_score(results, config) == 1.0

    def test_geometric_correctness_partial(self):
        results = [EvalResult(
            test_case="test", completed=True, tool_calls=10,
            measurements={"bbox": [110, 60, 40]},
        )]
        config = {
            "metrics": ["correctness"], "weights": {"correctness": 1.0}, "budget": 30,
            "test_cases": [{"args": "test", "expected_bbox": [100, 60, 40]}],
        }
        score = compute_composite_score(results, config)
        assert 0.9 < score < 1.0

    def test_missing_metric_weight_redistributed(self):
        results = [EvalResult(test_case="test", completed=True, tool_calls=10, errors=0)]
        config = {
            "metrics": ["completion", "correctness"],
            "weights": {"completion": 0.5, "correctness": 0.5},
            "budget": 30, "test_cases": [{"args": "test"}],
        }
        assert compute_composite_score(results, config) == 1.0

    def test_multiple_test_cases_averaged(self):
        results = [
            EvalResult(test_case="a", completed=True, tool_calls=10, errors=0),
            EvalResult(test_case="b", completed=False, tool_calls=30, errors=10),
        ]
        config = {"metrics": ["completion"], "weights": {"completion": 1.0}, "budget": 30}
        score = compute_composite_score(results, config)
        assert abs(score - 0.5) < 0.01


class TestScoringWithValidation:
    def test_correctness_from_pass_rate(self):
        """When measurements has pass_rate, correctness metric fires."""
        result = EvalResult(
            test_case="test",
            completed=True,
            tool_calls=10,
            errors=0,
            measurements={"pass_rate": 0.5},
        )
        config = {"metrics": ["completion", "correctness"],
                  "weights": {"completion": 0.15, "correctness": 0.45},
                  "budget": 30}
        score, weight = _score_single(result, config)
        # completion=1.0*0.15 + correctness=0.5*0.45 = 0.375
        # total_weight = 0.60
        # score = 0.375 / 0.60 = 0.625
        assert abs(score - 0.625) < 0.01

    def test_correctness_disabled_without_pass_rate(self):
        """Without pass_rate, correctness metric doesn't fire."""
        result = EvalResult(
            test_case="test", completed=True, tool_calls=10, errors=1,
        )
        config = {"metrics": ["completion", "error_rate", "correctness"],
                  "budget": 30}
        score, weight = _score_single(result, config)
        # correctness should not contribute — no pass_rate in measurements
        # Only completion (0.30) + error_rate (0.25) active
        assert abs(weight - 0.55) < 0.01


from unittest.mock import MagicMock
from freecad_ai.extensions.skill_evaluator import SkillEvaluator


class TestSkillEvaluator:
    def _make_config(self, **overrides):
        config = {
            "metrics": ["completion", "error_rate", "efficiency"],
            "weights": {"completion": 0.4, "error_rate": 0.4, "efficiency": 0.2},
            "budget": 10, "timeout": 60,
            "test_cases": [{"args": "50x30x20mm"}],
        }
        config.update(overrides)
        return config

    def test_init(self):
        evaluator = SkillEvaluator(self._make_config(), tool_executor=MagicMock())
        assert evaluator._config is not None

    def test_run_skill_headless_completes(self):
        """LLM returns no tool calls -- skill completes immediately."""
        evaluator = SkillEvaluator(self._make_config(), tool_executor=MagicMock())
        mock_client = MagicMock()
        resp = MagicMock()
        resp.tool_calls = []
        resp.text = "Done"
        mock_client.send_with_tools.return_value = resp
        result = evaluator._run_skill_headless(
            "# Test", "50x30x20mm", mock_client, [], "system")
        assert result.completed is True
        assert result.tool_calls == 0

    def test_run_skill_headless_counts_tool_calls(self):
        """LLM makes one tool call then stops."""
        from freecad_ai.tools.registry import ToolResult
        executor = MagicMock()
        executor.execute.return_value = ToolResult(success=True, output="Created box")
        evaluator = SkillEvaluator(self._make_config(), tool_executor=executor)
        mock_client = MagicMock()

        call1 = MagicMock()
        tc = MagicMock(); tc.name = "create_primitive"; tc.id = "tc1"; tc.arguments = {}
        call1.tool_calls = [tc]; call1.text = ""
        call2 = MagicMock(); call2.tool_calls = []; call2.text = "Done"
        mock_client.send_with_tools.side_effect = [call1, call2]

        result = evaluator._run_skill_headless(
            "# Test", "50x30x20mm", mock_client, [], "system")
        assert result.completed is True
        assert result.tool_calls == 1
        assert result.errors == 0

    def test_run_skill_headless_counts_errors(self):
        """Failed tool calls increment error count."""
        from freecad_ai.tools.registry import ToolResult
        executor = MagicMock()
        executor.execute.return_value = ToolResult(
            success=False, output="", error="Sketch not found")
        evaluator = SkillEvaluator(self._make_config(), tool_executor=executor)
        mock_client = MagicMock()

        call1 = MagicMock()
        tc = MagicMock(); tc.name = "pad_sketch"; tc.id = "tc1"; tc.arguments = {}
        call1.tool_calls = [tc]; call1.text = ""
        call2 = MagicMock(); call2.tool_calls = []; call2.text = "Failed"
        mock_client.send_with_tools.side_effect = [call1, call2]

        result = evaluator._run_skill_headless(
            "# Test", "50x30x20mm", mock_client, [], "system")
        assert result.errors == 1
        assert any("Sketch not found" in msg for msg in result.error_messages)

    def test_run_skill_headless_budget_exceeded(self):
        """Loop stops at budget limit."""
        from freecad_ai.tools.registry import ToolResult
        executor = MagicMock()
        executor.execute.return_value = ToolResult(success=True, output="ok")
        evaluator = SkillEvaluator(self._make_config(budget=2), tool_executor=executor)
        mock_client = MagicMock()

        call_count = [0]
        def make_response(*a, **kw):
            r = MagicMock()
            tc = MagicMock(); tc.name = "tool"; tc.id = f"tc{call_count[0]}"; tc.arguments = {}
            r.tool_calls = [tc]; r.text = ""
            call_count[0] += 1
            return r
        mock_client.send_with_tools.side_effect = make_response

        result = evaluator._run_skill_headless(
            "# Test", "test", mock_client, [], "system")
        assert result.completed is False
        assert result.tool_calls == 2


def test_efficiency_accounts_for_elapsed_time():
    cfg = {"metrics": ["efficiency"], "timeout": 100, "budget": 10}
    fast = EvalResult("plate", completed=True, tool_calls=3, elapsed_s=1)
    slow = EvalResult("plate", completed=True, tool_calls=3, elapsed_s=80)
    assert _score_single(fast, cfg)[0] > _score_single(slow, cfg)[0]


def test_evaluation_document_ownership(monkeypatch):
    import sys
    from types import SimpleNamespace
    from freecad_ai.tools.optimize_tools import create_eval_registry
    from freecad_ai.core import active_document

    original = SimpleNamespace(Name="Existing")
    docs = {"Existing": original}
    app = SimpleNamespace(ActiveDocument=original, listDocuments=lambda: docs,
                          closeDocument=docs.pop)

    def new(name):
        app.ActiveDocument = docs[name] = SimpleNamespace(Name=name)
        return app.ActiveDocument

    app.newDocument = new
    monkeypatch.setitem(sys.modules, "FreeCAD", app)
    monkeypatch.setattr(active_document, "get_synced_active_document", lambda: app.ActiveDocument)
    registry = create_eval_registry()
    call = registry.execute
    assert not call("_eval_create_doc", {"name": "Existing"}).success
    assert call("_eval_create_doc", {"name": "Test"}).success
    assert "isolated_label" in call("execute_code", {"code": "pass"}).error
    assert registry.get("switch_document") is None
    assert registry.get("run_macro") is None
    assert not call("_eval_close_doc", {"name": "Existing"}).success
    app.ActiveDocument = original
    assert "no longer active" in call("create_body", {}).error
    assert call("_eval_close_doc", {"name": "Test"}).success
    assert docs == {"Existing": original}


def test_eval_isolates_private_tools_in_both_provider_formats(tmp_config_dir, monkeypatch):
    from unittest.mock import Mock
    from freecad_ai.extensions.skill_evaluator import SkillEvaluator
    from freecad_ai.tools.registry import ToolResult
    from freecad_ai.llm import client

    for style in ("openai", "anthropic"):
        model = Mock(api_style=style, model="test")
        model.send_with_tools.return_value = Mock(tool_calls=[], text="Done")
        monkeypatch.setattr(client, "create_client", lambda *args: model)
        executor = Mock()
        executor.execute.return_value = ToolResult(True, "")
        evaluator = SkillEvaluator({}, executor)
        result, = evaluator.evaluate("sample", "Check dimensions", [{"args": "plate"}], 1)
        schema = model.send_with_tools.call_args.kwargs["tools"]
        names = {t.get("function", t)["name"] for t in schema}
        assert "measure" in names and "execute_code" in names
        assert not any(n.startswith("_eval_") for n in names)
        assert not names.intersection({"run_macro", "switch_document", "save_document"})
        create, close = executor.execute.call_args_list
        assert create.args[0] == "_eval_create_doc" and close.args[0] == "_eval_close_doc"
        assert create.args[1] == close.args[1]
        assert result.elapsed_s > 0


def test_failed_eval_document_creation_stops_before_model_call(tmp_config_dir, monkeypatch):
    import pytest
    from unittest.mock import Mock
    from freecad_ai.extensions.skill_evaluator import SkillEvaluator
    from freecad_ai.tools.registry import ToolResult
    from freecad_ai.llm import client

    model = Mock(api_style="openai")
    monkeypatch.setattr(client, "create_client", lambda *args: model)
    executor = Mock()
    executor.execute.return_value = ToolResult(False, "", error="Cannot create")
    with pytest.raises(RuntimeError, match="Cannot create"):
        SkillEvaluator({}, executor).evaluate("sample", "Build plate", [{"args": ""}], 1)
    model.send_with_tools.assert_not_called()
    assert executor.execute.call_count == 1

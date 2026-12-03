"""Tests gate déterministe : outils/skills inconnus refusés sans LLM."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.plan_models import Plan, PlanStep, StepType, is_mission_success, is_simple_data_condition
from core.plan_validator import (
    find_unknown_plan_tools,
    find_malformed_step_args,
    find_reserved_plan_tools,
    PlanValidator,
)


def _plan(*steps):
    return Plan(goal="test", steps=list(steps))


def _tool_step(tool_name, args="{}"):
    return PlanStep(
        id="s1", description="d", type=StepType.TOOL_CALL,
        tool_name=tool_name, tool_args_json=args,
        expected_result="true",
    )


def test_known_tool_passes():
    plan = _plan(_tool_step("extract_json_value"))
    assert find_unknown_plan_tools(plan, {"extract_json_value"}, set()) == []


def test_unknown_tool_flagged():
    plan = _plan(_tool_step("click"))
    assert find_unknown_plan_tools(plan, {"extract_json_value"}, set()) == ["tool:click"]


def test_execute_skill_needs_production():
    plan = _plan(_tool_step("execute_skill", '{"skill_id": "x.y"}'))
    assert find_unknown_plan_tools(plan, {"execute_skill"}, {"x.y"}) == []
    assert find_unknown_plan_tools(plan, {"execute_skill"}, set()) == ["skill:x.y"]
    assert find_unknown_plan_tools(plan, {"execute_skill"}, {"other"}) == ["skill:x.y"]


def test_no_referential_means_no_check():
    plan = _plan(_tool_step("anything"))
    assert find_unknown_plan_tools(plan, None, None) == []


def test_non_tool_steps_ignored():
    plan = _plan(PlanStep(id="s1", description="d", type=StepType.DIRECT_ANSWER,
                          expected_result="any"))
    assert find_unknown_plan_tools(plan, set(), set()) == []


def test_direct_answer_pseudo_tool_is_normalized():
    # Mission fb915631 : `type=tool_call, tool_name=direct_answer` était refusé
    # comme outil inconnu alors que la même intention, écrite avec
    # `type=direct_answer`, passait. Une seule intention = un seul verdict.
    step = PlanStep(
        id="s1", description="d", type=StepType.TOOL_CALL,
        tool_name="direct_answer", tool_args_json='{"texte": "ok"}',
        response_text="Voici la réponse.", expected_result="true",
    )
    assert step.type == StepType.DIRECT_ANSWER
    assert step.tool_name is None
    assert step.tool_args_json == "{}"
    assert find_unknown_plan_tools(_plan(step), set(), set()) == []


def test_direct_answer_spellings_have_identical_verdict():
    as_type = PlanStep(id="s1", description="d", type=StepType.DIRECT_ANSWER,
                       response_text="réponse", expected_result="any")
    as_tool = PlanStep(id="s1", description="d", type=StepType.TOOL_CALL,
                       tool_name="direct_answer", response_text="réponse",
                       expected_result="any")
    assert find_unknown_plan_tools(_plan(as_type), set(), set()) == \
        find_unknown_plan_tools(_plan(as_tool), set(), set())


def test_mission_success_needs_material_action():
    assert is_mission_success(False, 0) == (True, "")
    assert is_mission_success(True, 2)[0] is True
    ok, why = is_mission_success(True, 0)
    assert ok is False and "matérielle" in why


def test_simple_data_condition():
    assert is_simple_data_condition('$@_data_fenetre == "cmd"') is True
    assert is_simple_data_condition('$@_a == "x" and $@_b != "y"') is True
    assert is_simple_data_condition('$@_bool_x == True') is True
    assert is_simple_data_condition('$@_data_x.result == "y"') is False
    assert is_simple_data_condition('"a" in $@_data_x') is False
    assert is_simple_data_condition('$@_data_x.startswith("y")') is False


def test_step_accepts_simple_data_condition():
    s = PlanStep(id="s1", description="d", type=StepType.TOOL_CALL,
                 tool_name="perceive", tool_args_json="{}",
                 expected_result="true",
                 execute_if='$@_data_fenetre == "cmd"')
    assert s.execute_if == '$@_data_fenetre == "cmd"'


def test_malformed_args_flagged():
    bad = _plan(_tool_step("type_text", '{"text": "x"} ", "text": "y"}'))
    assert find_malformed_step_args(bad) == ["s1"]
    good = _plan(_tool_step("type_text", '{"text": "Bonjour"}'))
    assert find_malformed_step_args(good) == []
    empty = _plan(_tool_step("type_text", "{}"))
    assert find_malformed_step_args(empty) == []


def test_reserved_tool_flagged():
    plan = _plan(_tool_step("human_validation"))
    assert find_reserved_plan_tools(plan) == ["s1"]
    ok_plan = _plan(_tool_step("force_user_options"))
    assert find_reserved_plan_tools(ok_plan) == []


def test_implicit_validation_survives_replan():
    from types import SimpleNamespace
    v = PlanValidator(llm=None, prompt_loader=None, rules_text="",
                      human_validation_history=[{
                          "approved": True, "risk_level": "critical",
                          "goal": "fermer", "steps": ["Fermer avec Alt+F4"],
                          "tools": ["keyboard"],
                      }])
    step = _tool_step("keyboard", '{"key": "ALT+F4"}')
    step.is_irreversible = True
    plan = _plan(step)
    decision = SimpleNamespace(irreversibility_flags=["s1"])
    assert v._check_implicit_validation(plan, decision) is True


def test_implicit_validation_new_tool_fails():
    from types import SimpleNamespace
    v = PlanValidator(llm=None, prompt_loader=None, rules_text="",
                      human_validation_history=[{
                          "approved": True, "risk_level": "low",
                          "goal": "x", "steps": [], "tools": ["perceive"],
                      }])
    step = _tool_step("keyboard", '{"key": "ALT+F4"}')
    step.is_irreversible = True
    plan = _plan(step)
    decision = SimpleNamespace(irreversibility_flags=["s1"])
    assert v._check_implicit_validation(plan, decision) is False

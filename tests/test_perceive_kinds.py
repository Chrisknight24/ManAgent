"""Tests kinds + méta-outil perceive_understand (rapides, sans LLM réel)."""
import sys
import os
import asyncio

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.tools_manager import ToolsManager
from tools import internal_tools as IT
from core.plan_models import Plan, PlanStep, StepType
from core.plan_validator import find_direct_perception_calls, repair_direct_perception_calls


def _tool_step(tool_name, sid="s1", args="{}"):
    if tool_name == "perceive_understand" and (not args or args == "{}"):
        import json as _json
        args = _json.dumps({"question": "que voir ?",
                            "source_tool": "lidar_scan", "source_args": {}})
    return PlanStep(id=sid, description="d", type=StepType.TOOL_CALL,
                    tool_name=tool_name, tool_args_json=args,
                    expected_result="true")


def test_kind_defaults_to_action():
    tm = ToolsManager()
    tm.register_tool(name="x", role="r", description="d", parameters_schema={})
    assert tm._tools["x"]["kind"] == "action"
    assert "x" not in tm.perception_tool_names()


def test_manifest_kind_forwarded():
    tm = ToolsManager()
    tm.load_tools_from_payload([
        {"name": "lidar_scan", "kind": "perception"},
        {"name": "move_arm", "kind": "action"},
        {"name": "vieux_sans_kind"},
    ])
    assert tm.perception_tool_names() == {"lidar_scan"}
    assert "vieux_sans_kind" not in tm.perception_tool_names()


def test_internal_view_shows_kinds_and_meta_tool():
    tm = ToolsManager()
    view = {t["name"]: t for t in tm._get_internal_tools_view()}
    assert view["perceive_understand"]["kind"] == "perception"
    assert view["execute_skill"]["kind"] == "action"
    assert "perceive_understand" in tm.known_tool_names()


def test_gate_direct_perception():
    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("perceive_understand", "s2"),
        _tool_step("move_arm", "s3"),
    ])
    assert find_direct_perception_calls(plan, {"lidar_scan"}) == ["s1"]
    assert find_direct_perception_calls(plan, None) == []


def test_repair_rewrites_in_place():
    plan = Plan(goal="voir la porte", steps=[
        _tool_step("lidar_scan", "s1"),
    ])
    plan.steps[0].description = "Scanner autour pour trouver la porte."
    ids = repair_direct_perception_calls(plan, {"lidar_scan"})
    assert ids == ["s1"]
    assert plan.steps[0].tool_name == "perceive_understand"
    import json
    args = json.loads(plan.steps[0].tool_args_json)
    assert args["source_tool"] == "lidar_scan"
    assert "porte" in args["question"]
    assert find_direct_perception_calls(plan, {"lidar_scan"}) == []


def test_repair_skips_consumed_output():
    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("move_arm", "s2", args='{"direction": "$@_data_s1"}'),
    ])
    assert repair_direct_perception_calls(plan, {"lidar_scan"}) == []
    assert plan.steps[0].tool_name == "lidar_scan"


def test_repair_skips_wait():
    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1", args='{"mode": "wait"}'),
    ])
    assert repair_direct_perception_calls(plan, {"lidar_scan"}) == []
    assert plan.steps[0].tool_name == "lidar_scan"


def test_repair_skips_output_target():
    plan = Plan(goal="g", steps=[_tool_step("lidar_scan", "s1")])
    plan.steps[0].output_target_name = "btn"
    assert repair_direct_perception_calls(plan, {"lidar_scan"}) == []
    assert plan.steps[0].tool_name == "lidar_scan"


def test_repair_skips_target_flow():
    from types import SimpleNamespace

    class _Mgr:
        def get_target_contract(self, name):
            if name == "lidar_scan":
                return SimpleNamespace(producers=[object()], consumers=[])
            return None

    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        # Le méta-outil déclare explicitement cette perception comme source :
        # c'est une consommation réelle de ses candidates.
        _tool_step(
            "perceive_action", "s2",
            args='{"action_tool": "move_arm", "source_tool": "lidar_scan"}',
        ),
    ])
    assert repair_direct_perception_calls(
        plan, {"lidar_scan"}, tools_mgr=_Mgr()) == []
    assert plan.steps[0].tool_name == "lidar_scan"


def test_repair_allows_cell_consumer_even_if_target_exists_downstream():
    """Régression plan-00095 : vision + target(cell) ne consomme pas la vision."""
    from types import SimpleNamespace
    import json

    class _Mgr:
        def get_target_contract(self, name):
            if name == "lidar_scan":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="ui_preset")],
                    consumers=[],
                )
            if name == "target":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="target")],
                    consumers=[
                        SimpleNamespace(param="preset", scope="ui_preset",
                                        raw_allow=False),
                        SimpleNamespace(param="cell", scope="cell",
                                        raw_allow=True),
                    ],
                )
            return None

    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("target", "s2", args='{"cell": "c5"}'),
    ])
    assert repair_direct_perception_calls(
        plan, {"lidar_scan"}, tools_mgr=_Mgr()) == ["s1"]
    assert plan.steps[0].tool_name == "perceive_understand"
    args = json.loads(plan.steps[0].tool_args_json)
    assert args["source_tool"] == "lidar_scan"


def test_repair_skips_raw_preset_consumer():
    """Un target(preset=tN) consomme implicitement les candidates de la vision."""
    from types import SimpleNamespace

    class _Mgr:
        def get_target_contract(self, name):
            if name == "lidar_scan":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="ui_preset")],
                    consumers=[],
                )
            if name == "target":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="target")],
                    consumers=[
                        SimpleNamespace(param="preset", scope="ui_preset",
                                        raw_allow=False),
                    ],
                )
            return None

    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("target", "s2", args='{"preset": "t1"}'),
    ])
    assert repair_direct_perception_calls(
        plan, {"lidar_scan"}, tools_mgr=_Mgr()) == []
    assert plan.steps[0].tool_name == "lidar_scan"


def test_unconsumed_warning_matches_repair_decision():
    """L'avertissement ne doit pas contredire ce que la réparation a décidé."""
    from types import SimpleNamespace
    from core.plan_validator import (
        find_unconsumed_perception_steps,
        repair_direct_perception_calls,
    )

    class _Mgr:
        def get_target_contract(self, name):
            if name == "lidar_scan":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="ui_preset")],
                    consumers=[],
                )
            if name == "target":
                return SimpleNamespace(
                    producers=[SimpleNamespace(scope="target")],
                    consumers=[
                        SimpleNamespace(param="preset", scope="ui_preset",
                                        raw_allow=False),
                        SimpleNamespace(param="cell", scope="cell",
                                        raw_allow=True),
                    ],
                )
            return None

    cell_plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("target", "s2", args='{"cell": "c5"}'),
    ])
    # La vision ne nourrit pas le target(cell) : elle sera réparée ET signalée
    # comme non consommée si elle reste un appel direct.
    assert find_unconsumed_perception_steps(
        cell_plan, {"lidar_scan"}, tools_mgr=_Mgr()) == [
            ("s1", "lidar_scan", "")
        ]
    assert repair_direct_perception_calls(
        cell_plan, {"lidar_scan"}, tools_mgr=_Mgr()) == ["s1"]

    preset_plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1"),
        _tool_step("target", "s2", args='{"preset": "t1"}'),
    ])
    # Flux de ciblage réel : ni réparation ni alerte "perception morte".
    assert find_unconsumed_perception_steps(
        preset_plan, {"lidar_scan"}, tools_mgr=_Mgr()) == []
    assert repair_direct_perception_calls(
        preset_plan, {"lidar_scan"}, tools_mgr=_Mgr()) == []


def test_repair_generic_question_mentions_goal_and_advice():
    plan = Plan(goal="g", steps=[_tool_step("lidar_scan", "s1")])
    plan.steps[0].description = ""
    ids = repair_direct_perception_calls(
        plan,
        {"lidar_scan"},
        mission_goal="prendre une capture de l'editeur de registre",
    )
    assert ids == ["s1"]
    import json
    args = json.loads(plan.steps[0].tool_args_json)
    assert "prendre une capture de l'editeur de registre" in args["question"]
    assert "quelles actions" in args["question"]


def test_repair_keeps_existing_question():
    plan = Plan(goal="g", steps=[
        _tool_step("lidar_scan", "s1", args='{"question": "Ou est la porte ?"}'),
    ])
    repair_direct_perception_calls(plan, {"lidar_scan"}, mission_goal="autre chose")
    import json
    args = json.loads(plan.steps[0].tool_args_json)
    assert args["question"] == "Ou est la porte ?"


def test_mission_regedit_vision_direct_reparee_puis_avertissement():
    """Cas réel : capture directe non consommée -> perceive + warning."""
    from core.plan_validator import find_unconsumed_perception_steps
    plan = Plan(goal="prendre une capture de l'editeur de registre", steps=[
        _tool_step("vision", "step_4", args='{"mode": "image"}'),
        _tool_step("keyboard", "step_5", args='{"mode": "text", "text": "x"}'),
    ])
    plan.steps[0].output_variable_name = "data_capture_registre"
    ids = repair_direct_perception_calls(
        plan, {"vision"}, mission_goal=plan.goal)
    assert ids == ["step_4"]
    assert plan.steps[0].tool_name == "perceive_understand"
    import json
    args = json.loads(plan.steps[0].tool_args_json)
    assert args["source_tool"] == "vision"
    assert "prendre une capture de l'editeur de registre" in args["question"]
    assert "quelles actions" in args["question"]
    # La sortie reste non consommée : la convergence recevra un warning.
    assert find_unconsumed_perception_steps(plan, {"vision"}) == [
        ("step_4", "perceive_understand", "data_capture_registre")
    ]


class _FakeMgr:
    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    async def execute_tool(self, name, args, llm=None):
        import json
        self.calls.append((name, args))
        return json.dumps(self._payload)


def _fake_state(payload):
    from types import SimpleNamespace
    return SimpleNamespace(tools_manager=_FakeMgr(payload))


def test_meta_tool_happy_path(monkeypatch):
    seen = {}

    async def fake_run(data, query, runtime_state, tag="", media_assets=None):
        seen["q"] = query
        return {"result": True, "data": {"direction": "devant"}, "error_reason": None}

    monkeypatch.setattr(IT, "_run_llm_analysis", fake_run)
    st = _fake_state({"result": True, "data": {"scan": [1, 2]}})
    out = asyncio.run(IT.perceive_understand(
        {"question": "où est la porte ?",
         "source_tool": "lidar_scan", "source_args": {"angle": 360},
         "format_response": "direction et distance"},
        st))
    assert out["result"] is True
    assert "direction et distance" in seen["q"]
    assert st.tools_manager.calls[0][0] == "lidar_scan"


def test_meta_tool_refuses_self_and_missing():
    st = _fake_state({"result": True})
    out = asyncio.run(IT.perceive_understand(
        {"question": "x", "source_tool": "perceive_understand"}, st))
    assert out["result"] is False
    out2 = asyncio.run(IT.perceive_understand({}, st))
    assert out2["result"] is False

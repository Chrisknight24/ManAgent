"""Correctifs issus de l'alignement cerveau/hôte du 17-18/11.

Chaque cas couvre un comportement AGNOSTIQUE : aucun nom d'outil d'hôte, aucun
nom de surface, aucune fenêtre codée en dur. Tout se branche sur le schéma
déclaré (`key`/`hotkey`, `enum`, `required`), sur des faits de protocole
(`error_code`) ou sur les compteurs de la mission.

1. `error_code` lu sur tous les canaux du nœud (bundle skill, résultat d'outil,
   champ interne) et échec de convergence classé INFRA quand le code l'est.
2. Refus `non_blocking` du juge : converti en avertissement, jamais en mur.
3. `required` du schéma : refus AVANT dispatch quand un argument manque.
4. Anti faux-succès : verdict par plan, pas cumulé sur les tentatives.
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.execution_models import ExecutionNode, FailureClass, INFRA_FAILURE_CODES
from core.executor import _failure_error_code
from core.plan_models import Plan, PlanStep, StepType, is_mission_success
from core.plan_validator import (
    PlanValidator,
    find_missing_required_args,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _step(sid, *, tool="clavier", args=None, desc=None):
    return PlanStep(
        id=sid,
        description=desc or f"etape {sid}",
        type=StepType.TOOL_CALL,
        tool_name=tool,
        tool_args_json=json.dumps(args or {}),
    )


class _SchemaTools:
    """Gestionnaire d'outils minimal : ne publie que ce que le test déclare."""

    def __init__(self, tools):
        self._tools = tools


KEYBOARD_SCHEMA = {
    "parameters": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["text", "key"]},
            "text": {"type": "string"},
            "key": {"type": "string", "enum": ["enter", "tab", "esc", "space"]},
        },
        "required": ["mode"],
    }
}

TEXT_ONLY_SCHEMA = {
    "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
    }
}


class _Loader:
    def load(self, name, **kwargs):
        return name


class _Judge:
    def __init__(self, decision):
        self._decision = decision

    async def generate_structured(self, prompt, schema, tag=None, **kwargs):
        return self._decision


def _validator(judge, tools):
    return PlanValidator(
        llm=judge,
        prompt_loader=_Loader(),
        rules_text="",
        language="fr",
        available_tools=set(tools._tools),
        tools_manager=tools,
    )


# ---------------------------------------------------------------------------
# 1. `error_code` : tous les canaux, et classification infra à la convergence
# ---------------------------------------------------------------------------


def test_error_code_lu_sur_le_resultat_d_outil():
    node = ExecutionNode(
        step_id="step_1",
        description="d",
        step_type="tool_call",
        status="failed",
        result={"result": False, "error": {"code": "PROVIDER_UNAVAILABLE"}},
    )
    assert _failure_error_code(node) == "PROVIDER_UNAVAILABLE"
    assert _failure_error_code(node) in INFRA_FAILURE_CODES


def test_error_code_lu_sur_le_champ_interne():
    node = ExecutionNode(
        step_id="step_1",
        description="d",
        step_type="tool_call",
        status="failed",
        error_code="PROVIDER_QUOTA_EXHAUSTED",
    )
    assert _failure_error_code(node) == "PROVIDER_QUOTA_EXHAUSTED"


def test_error_code_absent_ne_devine_rien():
    node = ExecutionNode(
        step_id="step_1", description="d", step_type="tool_call", status="failed"
    )
    assert _failure_error_code(node) == ""


# ---------------------------------------------------------------------------
# 2. Refus `non_blocking` : avertissement, jamais un mur
# ---------------------------------------------------------------------------


def _decision(**overrides):
    from core.plan_models import PlanValidationDecision, RefusalBasis, RiskLevel

    values = dict(
        is_conformant=False,
        reason="doute non bloquant",
        risk_level=RiskLevel.LOW,
        refusal_basis=RefusalBasis.NON_BLOCKING,
    )
    values.update(overrides)
    return PlanValidationDecision(**values)


def test_refus_non_blocking_devient_avertissement():
    plan = Plan(goal="g", steps=[
        _step("step_1", args={"mode": "text", "text": "bonjour"}),
    ])
    tools = _SchemaTools({"clavier": KEYBOARD_SCHEMA})
    outcome = asyncio.run(
        _validator(_Judge(_decision()), tools).validate(plan, "solver-1", "g")
    )
    assert outcome.is_valid
    assert any("Juge (non bloquant)" in w for w in outcome.warnings)


def test_refus_regle_reste_un_refus():
    from core.plan_models import RefusalBasis

    plan = Plan(goal="g", steps=[
        _step("step_1", args={"mode": "text", "text": "bonjour"}),
    ])
    tools = _SchemaTools({"clavier": KEYBOARD_SCHEMA})
    outcome = asyncio.run(
        _validator(
            _Judge(_decision(refusal_basis=RefusalBasis.RULE)), tools
        ).validate(plan, "solver-1", "g")
    )
    assert not outcome.is_valid


def test_refus_non_blocking_critique_reste_un_refus():
    from core.plan_models import RiskLevel

    plan = Plan(goal="g", steps=[
        _step("step_1", args={"mode": "text", "text": "bonjour"}),
    ])
    tools = _SchemaTools({"clavier": KEYBOARD_SCHEMA})
    outcome = asyncio.run(
        _validator(
            _Judge(_decision(risk_level=RiskLevel.CRITICAL)), tools
        ).validate(plan, "solver-1", "g")
    )
    assert not outcome.is_valid


# ---------------------------------------------------------------------------
# 3. `required` du schéma : refus avant dispatch
# ---------------------------------------------------------------------------


def test_argument_requis_absent_est_signale():
    plan = Plan(goal="g", steps=[
        _step("step_1", args={"text": "bonjour"}),
    ])
    hits = find_missing_required_args(plan, _SchemaTools({"clavier": KEYBOARD_SCHEMA}))
    assert hits and "mode" in hits[0]


def test_argument_requis_present_n_est_pas_signale():
    plan = Plan(goal="g", steps=[
        _step("step_1", args={"mode": "text", "text": "bonjour"}),
    ])
    assert find_missing_required_args(plan, _SchemaTools({"clavier": KEYBOARD_SCHEMA})) == []


def test_schema_sans_required_aucune_conclusion():
    plan = Plan(goal="g", steps=[
        _step("step_1", args={"text": "bonjour"}),
    ])
    assert find_missing_required_args(plan, _SchemaTools({"clavier": TEXT_ONLY_SCHEMA})) == []


# ---------------------------------------------------------------------------
# 4. Anti faux-succès : verdict par plan
# ---------------------------------------------------------------------------


def test_verdict_porte_sur_le_plan_courant():
    """Un plan sans action ne prouve rien et n'a rien à prouver.

    Avant : les cumuls des tentatives précédentes faisaient échouer une réponse
    honnête avec « Aucune action matérielle réussie » (mission 1, 08:17-08:27).
    """
    assert is_mission_success(False, 0) == (True, "")
    ok, why = is_mission_success(True, 0)
    assert not ok and "matérielle" in why
    assert is_mission_success(True, 3)[0]

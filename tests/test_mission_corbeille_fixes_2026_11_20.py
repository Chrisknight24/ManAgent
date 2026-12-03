"""Non-regression des correctifs d'analyse froide (mission corbeille, 20/11).

Ces bancs figent des invariants GENERIQUES, sans nom d'outil hote :
  - un binaire inline n'est jamais tronque dans un prompt ;
  - un succes materiel n'est compte que pour un outil `kind=action` ;
  - un echec de ciblage est adresse au resolutionnaire de cibles, pas au plan.
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.entity_manifest import get_entity_role
from core.execution_models import ExecutionNode, PlanAttempt
from core.executor import Executor
from core.learner import TARGET_LESSON_LABEL, lesson_entity
from core.plan_models import is_alignment_failure_code, is_target_failure
from core.target_invariants import drop_inline_binary
from core.targeting import _payload_summary
from tools.tools_manager import ToolsManager


# ---------------------------------------------------------------------------
# Binaire inline : marqueur borne, jamais une troncature illisible
# ---------------------------------------------------------------------------

def test_data_uri_is_replaced_by_marker():
    marker = drop_inline_binary("data:image/png;base64," + "A" * 400)
    assert marker == {"_type": "binary", "_chars": 422, "_omitted": True}


def test_long_base64_without_space_is_replaced_by_marker():
    marker = drop_inline_binary("A" * 600)
    assert marker["_omitted"] is True


def test_human_text_is_never_treated_as_binary():
    text = "la corbeille est vide depuis ce matin, verification faite " * 10
    assert drop_inline_binary(text) == text


def test_short_strings_are_untouched():
    assert drop_inline_binary("data:image/png;base64,AAAA") == "data:image/png;base64,AAAA"


def test_payload_summary_keeps_bytes_out_of_prompt():
    summary = _payload_summary({"crop": "data:image/png;base64," + "A" * 600, "label": "ok"})
    assert summary["crop"]["_omitted"] is True
    assert summary["label"] == "ok"


# ---------------------------------------------------------------------------
# `kind` declare : un succes materiel n'est pas un simple tool_call
# ---------------------------------------------------------------------------

class _FakeTools:
    def __init__(self, kinds):
        self._kinds = dict(kinds)

    def get_tool_kind(self, name):
        return self._kinds.get(name, "action")


def test_material_success_only_counts_action_kind():
    solver = SimpleNamespace(
        runtime_state=SimpleNamespace(tools_manager=_FakeTools({"my_read": "perception"})),
    )
    executor = Executor(solver)
    assert executor._is_material_action("my_click") is True
    assert executor._is_material_action("my_read") is False
    assert executor._is_material_action("my_utility") is True


def test_get_tool_kind_reads_manifest_then_internal_declarations():
    manager = SimpleNamespace(
        _tools={
            "host_reader": {"kind": "perception"},
            "undeclared_host_tool": {},
        },
        _internal_tools_metadata={
            "llm_analyze_data": {"kind": "perception"},
            "execute_skill": {"kind": "action"},
            "extract_json_value": {"kind": "utility"},
            "no_kind_internal": {},
        },
        _internal_tool_handlers={"no_kind_internal": object()},
    )
    assert ToolsManager.get_tool_kind(manager, "host_reader") == "perception"
    assert ToolsManager.get_tool_kind(manager, "undeclared_host_tool") == "action"
    assert ToolsManager.get_tool_kind(manager, "llm_analyze_data") == "perception"
    assert ToolsManager.get_tool_kind(manager, "execute_skill") == "action"
    assert ToolsManager.get_tool_kind(manager, "extract_json_value") == "utility"
    assert ToolsManager.get_tool_kind(manager, "no_kind_internal") == "utility"


# ---------------------------------------------------------------------------
# Taxonomie : un echec de ciblage n'est ni une panne ni une faute de plan
# ---------------------------------------------------------------------------

def test_any_prefixed_target_code_is_an_alignment_code():
    # Aucune liste de codes : trois dont deux que le cerveau ne connait pas.
    for code in (
        "TARGET_NOT_FOUND",
        "SURFACE_LOST",
        "TARGET_CAPABILITY_MISSING",
        "TARGET_IMPACT_ON_CHILD",
        "SURFACE_CE_QUE_L_HOTE_AJOUTE",
    ):
        assert is_alignment_failure_code(code) is True


def test_contract_codes_are_not_alignment_codes():
    for code in (
        "TARGET_REQUIRED",
        "TARGET_SCHEMA_INVALID",
        "TARGET_PRODUCER_UNSUPPORTED",
        "TARGET_PRODUCER_NOT_UTILITY",
    ):
        assert is_alignment_failure_code(code) is False


def test_is_target_failure_from_closed_code():
    assert is_target_failure(
        "alignment_failure", "", "TARGET_UNPROVEN"
    ) is True


def test_is_target_failure_from_prefixed_reason():
    assert is_target_failure(
        "execution_failure", "TARGET_NOT_FOUND: cible absente", ""
    ) is True


def test_user_cancel_and_infra_are_never_target_failures():
    assert is_target_failure("user_cancelled", "", "TARGET_NOT_FOUND") is False
    assert is_target_failure("infra_failure", "", "TARGET_NOT_FOUND") is False


def test_unrelated_failure_is_not_a_target_failure():
    assert is_target_failure("execution_failure", "division by zero", "") is False


def test_new_target_codes_are_recognised_without_naming_them():
    from core.plan_models import is_target_family_code

    for code in (
        "TARGET_COVERED",
        "TARGET_AMBIGUOUS_CELL",
        "TARGET_SURFACE_NOT_REFRESHABLE",
        "SURFACE_LOST",
    ):
        assert is_target_family_code(code) is True
    for code in ("TARGET_REQUIRED", "TARGET_SCHEMA_INVALID", "PROVIDER_UNAVAILABLE", ""):
        assert is_target_family_code(code) is False
    assert is_target_failure("execution_failure", "", "TARGET_COVERED") is True


def test_bare_codes_never_fabricate_a_targeting_lesson():
    # Le cerveau ne tient aucune liste de noms : un fait publie sans prefixe
    # reste un echec ordinaire, meme s'il parle de geometrie ou de focus.
    # Un hote qui veut un fait de ciblage le publie dans l'espace `TARGET_*`.
    from core.plan_models import is_alignment_failure_code

    for code in (
        "OFFSCREEN_RECT",
        "FOCUS_ON_SELF",
        "HOST_NOT_READY",
        "TECHNICAL_FAILURE",
        "PROVIDER_UNAVAILABLE",
    ):
        assert is_alignment_failure_code(code) is False
        assert is_target_failure("execution_failure", "", code) is False


def test_renamed_host_code_needs_no_declaration():
    # Famille par prefixe : le renommage hote est deja couvert.
    assert is_target_failure("alignment_failure", "", "TARGET_IMPACT_ON_CHILD") is True


def test_lesson_entity_routes_target_failures_to_the_resolver():
    attempt = SimpleNamespace(
        failure_class="alignment_failure",
        failure_reason="Cible non prouvee.",
        error_code="TARGET_UNPROVEN",
        target_entity="Executor",
    )
    assert lesson_entity(attempt) == "TargetResolver"


def test_lesson_entity_keeps_historical_blame_shifting_for_the_rest():
    validator = SimpleNamespace(
        failure_class="execution_failure",
        failure_reason="sortie inattendue",
        error_code="",
        target_entity="Validator",
    )
    executor = SimpleNamespace(
        failure_class="execution_failure",
        failure_reason="sortie inattendue",
        error_code="",
        target_entity="Executor",
    )
    assert lesson_entity(validator) == "Planner"
    assert lesson_entity(executor) == "Executor"


def test_target_resolver_is_documented_in_the_manifest():
    role = get_entity_role("TargetResolver")
    assert "cible" in role.lower()
    assert "documentée" not in role


def test_target_lesson_label_is_stable():
    assert TARGET_LESSON_LABEL == "target_definition_failure"


# ---------------------------------------------------------------------------
# Modele d'execution : le code ferme voyage avec la tentative
# ---------------------------------------------------------------------------

def test_plan_attempt_carries_the_error_code():
    attempt = PlanAttempt(attempt_number=1, error_code="TARGET_NOT_FOUND")
    assert attempt.error_code == "TARGET_NOT_FOUND"


def test_execution_node_accepts_a_target_error_code():
    node = ExecutionNode(
        step_id="step_1",
        description="ancrer une cible",
        step_type="tool_call",
        status="failed",
    )
    node.error_code = "TARGET_NOT_FOUND"
    assert node.error_code == "TARGET_NOT_FOUND"


def test_solver_result_separates_material_actions_from_proven_reads():
    from core.plan_models import ExecutionStatus, SolverResult

    result = SolverResult(
        status=ExecutionStatus.SUCCESS,
        final_context="",
        material_success_count=2,
        evidence_success_count=3,
    )
    assert result.material_success_count == 2
    assert result.evidence_success_count == 3

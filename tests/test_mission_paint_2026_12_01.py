"""Mission du 01/12/2026 — les deux maillons qui ont coupé le retry.

Aucune fixette sur un hôte : les règles testées ici ne parlent que de

- *refus de ciblage* : un code fermé de la famille `TARGET_*` / `SURFACE_*`
  (hors codes de contrat) dit que le producteur n'a rien produit ;
- *progrès matériel* : nombre d'actions réellement réussies.

Ce sont ces deux faits, et eux seuls, qui décident si `any` absorbe une
sortie et si le disjoncteur de contrat peut s'ouvrir dès le premier essai.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.executor import Executor
from core.plan_models import ExecutionStatus, StepType
from test_retry_dynamique import _solver

REFUSAL = (
    "[pre-dispatch] TARGET_NOT_FOUND: unresolved target reference "
    "'$@_item' for consumer 'target': no local target binding"
)


def _ex():
    return Executor.__new__(Executor)


# ---------------------------------------------------------------------------
# `any` juge une VALEUR, jamais un refus de ciblage
# ---------------------------------------------------------------------------

def test_any_does_not_absorb_a_targeting_refusal():
    ok, why = _ex()._verify_rigid_outcome(
        "any", "false", "", "false", error_code="TARGET_UNPROVEN"
    )
    assert ok is False
    assert "TARGET_UNPROVEN" in why


def test_any_does_not_absorb_either_target_or_surface_family():
    ex = _ex()
    for code in ("SURFACE_AMBIGUOUS", "TARGET_COVERED"):
        ok, _ = ex._verify_rigid_outcome("any", "false", "", "false", error_code=code)
        assert ok is False, code


def test_any_still_branches_on_a_non_targeting_failure():
    # Une panne d'infrastructure n'est pas un refus de ciblage : la valeur
    # négative reste branchable, les disjoncteurs dédiés s'en occupent.
    ok, _ = _ex()._verify_rigid_outcome(
        "any", "false", "", "false", error_code="PROVIDER_UNAVAILABLE"
    )
    assert ok is True


def test_any_accepts_a_negative_value_without_any_code():
    ok, _ = _ex()._verify_rigid_outcome("any", "false", "", "false")
    assert ok is True


def test_convergence_reads_the_code_on_the_same_node_as_the_flag():
    ex = _ex()
    step = SimpleNamespace(
        type=StepType.TOOL_CALL,
        expected_result="any",
        id="step_1",
        tool_name="perceive_understand",
    )
    node = SimpleNamespace(
        raw_success_flag="false",
        result={"error_code": "TARGET_UNPROVEN"},
    )
    dec = asyncio.run(ex._check_convergence_inner(step, "false", node=node))
    assert dec.is_convergent is False


# ---------------------------------------------------------------------------
# Disjoncteur de contrat : progresser OU récidiver, jamais le premier essai
# ---------------------------------------------------------------------------

def test_contract_refusal_without_material_progress_gets_its_alignment_try():
    s = _solver([REFUSAL], materials=[0, 0, 0])
    res = asyncio.run(s.run())
    assert res.status == ExecutionStatus.FAILED
    # 1er refus : tentative gratuite. 2e refus identique : récidive stricte.
    assert s.calls["executions"] == 2
    assert "Abandon" in s.context


def test_contract_refusal_still_aborts_at_once_after_material_progress():
    s = _solver([REFUSAL], materials=[3, 3, 3])
    res = asyncio.run(s.run())
    assert res.status == ExecutionStatus.FAILED
    assert s.calls["executions"] == 1
    assert "Abandon" in s.context


def test_a_new_binding_is_a_real_change_and_keeps_the_budget():
    reasons = [
        REFUSAL,
        REFUSAL.replace("'$@_item'", "'$@_other'"),
        REFUSAL.replace("'$@_item'", "'$@_third'"),
    ]
    s = _solver(reasons, materials=[0, 0, 0])
    res = asyncio.run(s.run())
    assert res.status == ExecutionStatus.FAILED
    assert s.calls["executions"] == 3

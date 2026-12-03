"""Cas Amazon : une absence ne doit plus valider une étape (rapide, sans LLM)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.executor import Executor


def _ex():
    return Executor.__new__(Executor)


def test_amazon_filter_absence_rejected():
    ex = _ex()
    ok, _why = ex._verify_rigid_outcome(
        expected="true",
        actual="Aucun filtre ou option de prix n'est visible sur l'écran actuel, l'élément recherché n'est donc pas présent.",
        supplemental_data="Aucun filtre ou option de prix n'est visible sur l'écran actuel",
        raw_success_flag="true",
    )
    assert ok is False


def test_amazon_sunglasses_absence_rejected():
    ex = _ex()
    ok, _why = ex._verify_rigid_outcome(
        expected="true",
        actual="Aucune lunette de soleil ni prix n'est visible sur l'écran actuel, car aucune recherche n'a encore été effectuée sur la page.",
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
    )
    assert ok is False


def test_true_find_still_accepted():
    ex = _ex()
    ok, _why = ex._verify_rigid_outcome(
        expected="true",
        actual="Found 3 sunglasses under 20 dollars, IDs e_1 e_2 e_3, ready to click.",
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
    )
    assert ok is True


def test_count_zero_still_accepted():
    ex = _ex()
    ok, _why = ex._verify_rigid_outcome(
        expected="true",
        actual="Analyse effectuée : 0 erreur critique trouvée, aucune défaillance détectée.",
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
    )
    assert ok is True


# ---------------------------------------------------------------------------
# P0 (mission 18f05528, 01/12/2026) : le garde d'absence ne doit viser que
# la perception d'éléments — pas une conclusion d'analyse, ni une donnée
# injectée, ni une phrase située loin dans un rapport.
# ---------------------------------------------------------------------------

def test_analysis_negative_conclusion_is_accepted():
    ok, _why = _ex()._verify_rigid_outcome(
        expected="true",
        actual=(
            "Après analyse, aucun élément ne permet de relier la capture "
            "au dossier d6632307."
        ),
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
        tool_name="llm_analyze_multi_data",
    )
    assert ok is True


def test_literal_data_injection_is_never_scanned():
    ok, _why = _ex()._verify_rigid_outcome(
        expected="true",
        actual="Rapport injecté : section 4-d, aucun élément précis n'a été trouvé.",
        supplemental_data="Rapport injecté.",
        raw_success_flag="true",
        tool_name="load_literal_data",
    )
    assert ok is True


def test_perception_absence_still_rejected_with_tool_name():
    ok, _why = _ex()._verify_rigid_outcome(
        expected="true",
        actual="Aucun filtre ou option de prix n'est visible sur l'écran actuel.",
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
        tool_name="perceive_understand",
    )
    assert ok is False


def test_absence_beyond_verdict_window_is_ignored():
    long_text = ("Observation détaillée sans incident. " * 60) + (
        "sans aucun élément (titre de console, commande batch…)"
    )
    assert len(long_text) > 1200
    ok, _why = _ex()._verify_rigid_outcome(
        expected="true",
        actual=long_text,
        supplemental_data="Analyse terminée.",
        raw_success_flag="true",
        tool_name="perceive_understand",
    )
    assert ok is True


def test_error_output_still_rejected():
    ok, _why = _ex()._verify_rigid_outcome(
        expected="true",
        actual="Erreur : commande refusée par l'hôte.",
        supplemental_data=None,
        raw_success_flag=None,
    )
    assert ok is False

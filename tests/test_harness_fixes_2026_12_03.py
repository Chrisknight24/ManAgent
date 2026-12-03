"""Correctifs harnais du 03/12/2026 (mission CondiFlow cfd29384).

Trois défauts observés dans les logs, indépendants du modèle :

1. Un méta-outil de perception (`perceive_understand`) avec
   `source_tool="vision"` et `source_args={}` était accepté puis refusé par
   l'hôte (« Paramètre requis 'mode' manquant »). Les `source_args` doivent
   être validés contre le schéma de l'outil source AVANT dispatch.
2. Un JSON de plan contenant un vrai saut de ligne dans une chaîne était
   déclaré « args illisibles ». Le document est récupérable : il faut échapper
   les caractères de contrôle bruts au lieu de brûler la tentative.
3. La langue des prompts `.md` doit suivre `runtime.configure.language`, puis
   le manifeste hôte (`language`/`langue`/`locale`), jamais retomber en
   silence sur `prompts/base` (français).
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.host_manifest import HostManifest
from core.language import (
    choose_language,
    explicit_language,
    language_from_manifest,
    normalize_language,
    pick_available_language,
)
from core.plan_models import (
    Plan,
    PlanStep,
    StepType,
    parse_tool_args_json,
)
from core.plan_validator import find_malformed_step_args, find_missing_required_args
from core.prompt_loader import PromptLoader
from utils.json_utils import loads_lenient


# ---------------------------------------------------------------------------
# 1. source_args des méta-outils validés contre le schéma de l'outil source
# ---------------------------------------------------------------------------

META_SCHEMA = {
    "parameters": {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "source_tool": {"type": "string"},
            "source_args": {"type": "object"},
        },
        "required": ["question"],
    }
}

VISION_SCHEMA = {
    "parameters": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["image", "find", "text"]},
        },
        "required": ["mode"],
    }
}


class _Tools:
    def __init__(self, tools):
        self._tools = tools


def _meta_step(args):
    return PlanStep(
        id="step_4",
        description="percevoir l'écran",
        type=StepType.TOOL_CALL,
        tool_name="perceive_understand",
        tool_args_json=json.dumps(args),
    )


def _tools():
    return _Tools(
        {"perceive_understand": META_SCHEMA, "vision": VISION_SCHEMA}
    )


def test_source_args_vides_signale_mode_avant_dispatch():
    plan = Plan(goal="g", steps=[
        _meta_step({"question": "voir", "source_tool": "vision", "source_args": {}})
    ])
    hits = find_missing_required_args(plan, _tools())
    assert len(hits) == 1
    assert "step_4" in hits[0]
    assert "source_args" in hits[0]
    assert "vision" in hits[0]
    assert "mode" in hits[0]


def test_source_args_absents_signale_aussi():
    plan = Plan(goal="g", steps=[
        _meta_step({"question": "voir", "source_tool": "vision"})
    ])
    hits = find_missing_required_args(plan, _tools())
    assert hits and "mode" in hits[0]


def test_source_args_complets_ne_signale_rien():
    plan = Plan(goal="g", steps=[
        _meta_step({
            "question": "voir",
            "source_tool": "vision",
            "source_args": {"mode": "image"},
        })
    ])
    assert find_missing_required_args(plan, _tools()) == []


def test_source_args_en_chaine_json_sont_parses():
    plan = Plan(goal="g", steps=[
        _meta_step({
            "question": "voir",
            "source_tool": "vision",
            "source_args": '{"mode": "image"}',
        })
    ])
    assert find_missing_required_args(plan, _tools()) == []


def test_source_tool_inconnu_aucune_conclusion():
    plan = Plan(goal="g", steps=[
        _meta_step({"question": "voir", "source_tool": "inconnu", "source_args": {}})
    ])
    assert find_missing_required_args(plan, _tools()) == []


# ---------------------------------------------------------------------------
# 2. Caractères de contrôle bruts dans une chaîne JSON
# ---------------------------------------------------------------------------

def test_parse_repare_un_vrai_saut_de_ligne_dans_une_chaine():
    # `\n` est ici un VRAI caractère de contrôle, pas la séquence JSON `\\n`.
    raw = '{"request": "ligne\nsuivante"}'
    assert parse_tool_args_json(raw) == {"request": "ligne\nsuivante"}


def test_parse_repare_une_vraie_tabulation_dans_une_chaine():
    raw = '{"text": "a\tb"}'
    assert parse_tool_args_json(raw) == {"text": "a\tb"}


def test_args_illisibles_ne_signale_plus_un_saut_de_ligne_brut():
    plan = Plan(goal="g", steps=[
        PlanStep(
            id="step_5",
            description="lire",
            type=StepType.TOOL_CALL,
            tool_name="vision",
            tool_args_json='{"mode": "text", "request": "ligne\nsuivante"}',
        )
    ])
    assert find_malformed_step_args(plan) == []


def test_loads_lenient_repare_aussi_les_controles_bruts():
    raw = '{"request": "ligne\nsuivante"}'
    assert loads_lenient(raw) == {"request": "ligne\nsuivante"}


# ---------------------------------------------------------------------------
# 3. Langue : priorité configure > manifeste > défaut, repli prompts
# ---------------------------------------------------------------------------

def test_normalize_language_accepte_noms_et_locales():
    assert normalize_language("French") == "fr"
    assert normalize_language("fr_FR") == "fr"
    assert normalize_language("en-US") == "en"
    assert normalize_language("English (United States)") == "en"
    assert normalize_language("Français") == "fr"
    assert normalize_language("") == ""
    assert normalize_language(None) == ""


def test_language_from_manifest_lit_racine_environment_metadata():
    assert language_from_manifest({"language": "French"}) == "fr"
    assert language_from_manifest({"environment": {"langue": "fr-FR"}}) == "fr"
    assert language_from_manifest({"metadata": {"locale": "en_US"}}) == "en"
    manifest = HostManifest.from_dict({"environment": {"langue": "en-GB"}})
    assert language_from_manifest(manifest) == "en"


def test_explicit_language_lit_configure_et_runtime_configuration():
    assert explicit_language({"language": "fr"}) == "fr"
    assert explicit_language({"runtime_configuration": {"language": "en"}}) == "en"
    # `environment` peut être une chaîne ("real") dans runtime.configure.
    assert explicit_language({"environment": "real"}) == ""


def test_priorite_configure_puis_manifeste_puis_defaut():
    manifest = {"environment": {"langue": "en-US"}}
    assert choose_language({"language": "French"}, manifest=manifest) == (
        "fr", "runtime.configure"
    )
    assert choose_language({}, manifest=manifest) == ("en", "host_manifest")
    assert choose_language({}, manifest={}) == ("en", "default")


def test_manifeste_n_ecrase_pas_une_langue_explicite():
    manifest = {"environment": {"langue": "fr-FR"}}
    assert choose_language(
        None,
        manifest=manifest,
        current="en",
        current_source="runtime.configure",
    ) == ("en", "runtime.configure")


def test_prompt_loader_suit_la_langue_demandee_et_replie_sur_en(tmp_path):
    for lang, marker in (("base", "BASE"), ("fr", "FR"), ("en", "EN")):
        folder = tmp_path / lang
        folder.mkdir()
        (folder / "probe.md").write_text(marker, encoding="utf-8")

    loader = PromptLoader(base_dir=str(tmp_path), default_lang="fr")
    assert loader.load("probe.md", lang="French").strip() == "FR"
    assert loader.load("probe.md", lang="fr_FR").strip() == "FR"
    assert loader.load("probe.md", lang="en-US").strip() == "EN"
    # Langue non supportée : repli `en`, jamais `base` (français).
    assert loader.load("probe.md", lang="de").strip() == "EN"
    # `base` explicite (bancs de test / rendu de référence) reste honoré.
    assert loader.load("probe.md", lang="base").strip() == "BASE"
    # Aucune langue : comportement historique = default_lang.
    assert loader.load("probe.md").strip() == "FR"


def test_prompt_loader_sans_en_replie_sur_le_defaut_pas_sur_base(tmp_path):
    for lang, marker in (("base", "BASE"), ("fr", "FR")):
        folder = tmp_path / lang
        folder.mkdir()
        (folder / "probe.md").write_text(marker, encoding="utf-8")

    loader = PromptLoader(base_dir=str(tmp_path), default_lang="fr")
    assert loader.load("probe.md", lang="de").strip() == "FR"


def test_pick_available_language_garde_les_dossiers_custom():
    assert pick_available_language("xx-YY", {"base", "en", "xx"}) == "xx"

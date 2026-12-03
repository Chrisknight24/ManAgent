"""Langue des prompts : le dossier ``en`` doit vraiment être anglais.

Défaut observé le 03/12/2026 : ``runtime.configure.language="en"`` choisissait
bien ``prompts/en/``, mais plusieurs fichiers de ce dossier étaient des copies
du français (dont ``orchestrator.md``). L'orchestrateur répondait donc en
français et terminait le ``refined_goal`` par « Réponds en français. ».

Ces tests verrouillent trois choses :

1. les prompts ``en`` ne contiennent plus d'instructions françaises ;
2. la règle de langue de l'orchestrateur utilise la langue résolue par l'hôte ;
3. un échec de rendu ne retombe jamais silencieusement sur ``fr``.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.language import language_directive, language_name
from core.prompt_loader import PromptLoader

PROMPTS_EN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "prompts", "en"
)

# Marqueurs d'instructions françaises qui ne doivent jamais réapparaître dans
# un prompt anglais. On ne teste pas les exemples de données utilisateur
# (noms de fichiers, etc.), seulement les consignes.
FRENCH_MARKERS = (
    "Tu es",
    "Vous êtes",
    "Votre rôle",
    "RÈGLES OBLIGATOIRES",
    "RÈGLES STRICTES",
    "Instructions :",
    "Réponds en français",
    "ORCHESTRATEUR",
)


def _orchestrator_kwargs(**overrides):
    kwargs = dict(
        user_message=".",
        history="",
        advice="",
        known_facts="",
        model_id="model",
        supported_modalities=[],
        unsupported_modalities=[],
    )
    kwargs.update(overrides)
    return kwargs


def _presentator_kwargs():
    return dict(
        goal="g",
        mission_status="success",
        final_context="c",
        accumulated_response="r",
        variable_registry="v",
        session_mood="m",
        detail_level="brief",
    )


def test_en_orchestrator_est_en_anglais_et_nomme_la_langue():
    out = PromptLoader().load(
        "orchestrator.md",
        lang="en",
        response_language="English",
        **_orchestrator_kwargs(),
    )
    assert "ORCHESTRATOR" in out
    assert "ORCHESTRATEUR" not in out
    assert "Réponds en français" not in out
    assert "Answer the user in English." in out
    assert "Say WHAT, not HOW" in out


def test_en_orchestrator_sans_variable_replie_sur_anglais():
    out = PromptLoader().load(
        "orchestrator.md", lang="en", **_orchestrator_kwargs()
    )
    assert "Answer the user in English." in out


def test_fr_orchestrator_utilise_la_langue_resolue():
    out = PromptLoader().load(
        "orchestrator.md",
        lang="fr",
        response_language="français",
        **_orchestrator_kwargs(),
    )
    assert "Réponds à l'utilisateur en français." in out


def test_en_presentator_garde_les_marqueurs_du_contrat():
    out = PromptLoader().load(
        "presentator_output.md", lang="en", **_presentator_kwargs()
    )
    assert "TRUTH HIERARCHY" in out
    assert "Accumulated" in out
    assert "accumul" in out  # test_fixes_experts cherche la forme minuscule
    assert "Progressive Disclosure" in out
    assert "NEVER" in out
    assert "Tu es" not in out


def test_aucun_prompt_en_ne_contient_de_consigne_francaise():
    offenders = []
    for name in sorted(os.listdir(PROMPTS_EN)):
        if not name.endswith(".md"):
            continue
        text = open(os.path.join(PROMPTS_EN, name), encoding="utf-8").read()
        for marker in FRENCH_MARKERS:
            if marker in text:
                offenders.append(f"{name}: {marker}")
    assert offenders == []


def test_language_name_et_directive():
    assert language_name("en") == "English"
    assert language_name("fr") == "French"
    assert language_name("fr", ui_lang="fr") == "français"
    assert language_name("English (United States)") == "English"
    assert language_name("") == "English"

    en = language_directive("en")
    fr = language_directive("fr")
    assert "LANGUAGE RULE" in en
    assert "English" in en
    assert "French" in fr


def test_prompt_loader_ne_retombe_pas_sur_le_francais_en_cas_d_erreur(tmp_path):
    for lang in ("en", "fr", "base"):
        (tmp_path / lang).mkdir()
    # Syntaxe Jinja volontairement cassée dans `en`.
    (tmp_path / "en" / "probe.md").write_text("{{ broken ", encoding="utf-8")
    (tmp_path / "fr" / "probe.md").write_text("FRENCH FALLBACK", encoding="utf-8")
    (tmp_path / "base" / "probe.md").write_text("BASE FRENCH", encoding="utf-8")

    loader = PromptLoader(base_dir=str(tmp_path), default_lang="fr")
    out = loader.load("probe.md", lang="en")
    assert "FRENCH FALLBACK" not in out
    assert "BASE FRENCH" not in out

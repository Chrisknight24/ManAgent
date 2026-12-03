"""Correctifs structurels issus de la mission bureau du 19/11.

Couvre : classification d'erreur par code structure (pas de sous-chaine
`enum`), signature sans nom d'outil devine, resume generique de sonde,
media joint au verificateur malgre une evidence incomplete, capacite
manquante terminale, et trace honnete de `await_change`.
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.plan_models import (
    FailureClass,
    classify_failure_origin,
    normalize_failure_signature,
)
from core.targeting import (
    MediaRef,
    ObservedWorld,
    TargetVerification,
    VerificationOutcome,
    _payload_summary,
    _verify_target,
)


def test_enum_n_est_plus_un_marqueur_d_args_invalides():
    # `enumerable` / `enumeration` sont des attributs d'hote valides : ils ne
    # doivent plus classer l'echec en ARGS_INVALID.
    origin = classify_failure_origin(
        FailureClass.EXECUTION_FAILURE,
        "cible non prouvee : enumeration={nodes: 179} enumerable=false",
    )
    assert origin != "ARGS_INVALID"


def test_target_unproven_est_un_desalignement():
    origin = classify_failure_origin(
        FailureClass.EXECUTION_FAILURE,
        "Cible non prouvee",
        error_code="TARGET_UNPROVEN",
    )
    assert origin == "ALIGNMENT"


def test_signature_ne_devine_pas_un_outil_dans_la_prose():
    signature = normalize_failure_signature(
        FailureClass.EXECUTION_FAILURE,
        "l'outil a renvoye le statut false",
    )
    # Ancien comportement : l'article « a » devenait le nom d'outil.
    assert signature.split("|")[1] == "?"


def test_signature_utilise_l_outil_structure():
    signature = normalize_failure_signature(
        FailureClass.EXECUTION_FAILURE,
        "echec",
        tool="mouse",
    )
    assert signature.split("|")[1] == "mouse"


def test_payload_summary_expose_les_scalaires_et_borne_les_structures():
    summary = _payload_summary(
        {
            "result": True,
            "window_title": "Bureau",
            "enumeration": {"nodes": 179},
            "items": [1, 2, 3],
        }
    )
    assert summary["window_title"] == "Bureau"
    assert summary["result"] is True
    assert summary["enumeration"] == {"type": "dict", "size": 1}
    assert summary["items"] == {"type": "list", "size": 3}


class _CaptureLlm:
    def __init__(self, verdict):
        self.verdict = verdict
        self.media_assets = None

    async def generate_structured(self, prompt, schema, tag=None, **kwargs):
        self.media_assets = kwargs.get("media_assets")
        return self.verdict


def _entry():
    return SimpleNamespace(
        scope="",
        local_name="cible-1",
        description="",
        attributes={},
    )


def _world(media):
    return ObservedWorld(media=media)


def test_le_verificateur_recoit_le_media_sans_declaration_image():
    asset = object()
    llm = _CaptureLlm(
        TargetVerification(verdict="match", confidence="high", reason="vide")
    )
    outcome = asyncio.run(
        _verify_target(
            llm=llm,
            question="une zone vide",
            entry=_entry(),
            language="fr",
            tag="t",
            disclosure=None,
            contract=None,
            world=_world([MediaRef(uri="cible-1", name="crop.png", asset=asset)]),
        )
    )
    assert outcome.verdict == "match"
    assert llm.media_assets == [asset]


def test_le_media_de_la_cible_est_prioritaire():
    cible = object()
    autre = object()
    llm = _CaptureLlm(
        TargetVerification(verdict="match", confidence="high", reason="vide")
    )
    asyncio.run(
        _verify_target(
            llm=llm,
            question="une zone vide",
            entry=_entry(),
            language="fr",
            tag="t",
            disclosure=None,
            contract=None,
            world=_world(
                [
                    MediaRef(uri="plein-ecran", name="screen.png", asset=autre),
                    MediaRef(uri="cible-1", name="crop.png", asset=cible),
                ]
            ),
        )
    )
    assert llm.media_assets == [cible]


def test_aucune_preuve_exploitable_est_une_capacite_manquante():
    outcome = asyncio.run(
        _verify_target(
            llm=_CaptureLlm(None),
            question="une zone vide",
            entry=_entry(),
            language="fr",
            tag="t",
            disclosure=None,
            contract=None,
            world=_world([]),
        )
    )
    assert isinstance(outcome, VerificationOutcome)
    assert outcome.capability_missing is True
    assert outcome.as_dict()["capability_missing"] is True


def test_await_change_trace_effect_unverified_puis_observed(monkeypatch):
    from core import executor as EX

    events = []
    monkeypatch.setattr(
        EX.Logger, "event", lambda name, **fields: events.append((name, fields))
    )
    ex = EX.Executor.__new__(EX.Executor)
    declared = ["focus_changed"]
    ex.solver = SimpleNamespace(
        runtime_state=SimpleNamespace(
            tools_manager=SimpleNamespace(
                get_tool_changing_effects=lambda name: list(declared)
            )
        )
    )
    step = SimpleNamespace(
        id="step_1",
        tool_name="mouse",
        get_parsed_args={"await_change": True},
    )
    asyncio.run(ex._trace_action_effect(step, '{"result": true}', None))
    assert events[-1][0] == "effect_unverified"
    asyncio.run(
        ex._trace_action_effect(step, '{"result": true, "signal": "focus_changed"}', None)
    )
    assert events[-1][0] == "effect_observed"


def test_un_timeout_de_lecon_n_ecrit_aucun_fallback(monkeypatch):
    from contextlib import contextmanager

    from core import learner as LE

    @contextmanager
    def _scope(**kwargs):
        yield

    stored = []
    analyzer = LE.Analyzer.__new__(LE.Analyzer)
    analyzer.lesson_store = SimpleNamespace(
        embedding_model=None,
        upsert_lesson=lambda **kwargs: stored.append(kwargs),
    )
    analyzer.llm = SimpleNamespace()
    analyzer.runtime_state = SimpleNamespace(
        language="fr",
        execution_context=SimpleNamespace(scope=_scope),
    )
    analyzer.loader = SimpleNamespace(load=lambda *a, **k: "prompt")

    async def _timeout(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(LE.asyncio, "wait_for", _timeout)

    attempt = SimpleNamespace(
        failure_class=FailureClass.CONVERGENCE_FAILURE,
        failure_reason="divergence",
        target_entity="Executor",
        nodes=[],
    )
    asyncio.run(analyzer._generate_avoid_lesson(attempt, "but", "real", "m1"))
    assert stored == []

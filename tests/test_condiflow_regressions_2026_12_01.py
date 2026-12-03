"""Régressions CondiFlow (missions du 2026-12-01).

Trois défauts observés côté cerveau :

1. Une valeur de donnée contenant `—`, des guillemets ou un `!` cassait la
   syntaxe Python de `execute_if` (`invalid character '—'`). Les valeurs
   interpolées doivent être des LITTÉRAUX sûrs, et la normalisation
   d'opérateurs ne doit jamais réécrire l'intérieur d'une chaîne.
2. Le provider DeepSeek remplaçait une image jointe par un placeholder
   texte : `deepseek-flash` recevait le prompt sans l'image. Il doit envoyer
   un part `image_url` en data URI, comme les providers OpenAI-compatibles.
3. `is_crucial` servait de verrou de convergence : toute étape cruciale
   sautée par une branche conditionnelle légitime tuait la mission. Il ne
   sert qu'au RUM ; seul un échec réel (condition cassée) doit bloquer.
"""
import asyncio
import base64
import os
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.executor import Executor, _ConditionError
from core.plan_models import ConvergenceDecision, ExecutionStatus, Plan, PlanStep, StepType
from core.solver import Solver
from core.discovery.asset_registry import AssetRegistry
from core.discovery.data_asset import BinaryDataAsset
from core.discovery.input_ingestor import InputIngestor
from providers.base_provider import BaseProvider
from providers.deepseek_provider import DeepSeekProvider
from providers.media_utils import (
    SUPPORTED_IMAGE_MIMES,
    normalize_media_asset,
    validate_image_asset,
)


# ---------------------------------------------------------------------------
# 1. Conditions : interpolation littérale et normalisation hors chaînes
# ---------------------------------------------------------------------------

def _executor(value, key="data_step_5", attempt_no=4):
    ex = Executor.__new__(Executor)
    ex.solver = SimpleNamespace(
        variable_registry={f"{key}-00099": {"value": value, "attempt_no": attempt_no}},
        current_attempt=SimpleNamespace(attempt_number=attempt_no),
    )
    return ex


def test_condition_valeur_avec_tiret_em_ne_casse_pas():
    # Erreur réelle : "Condition inexploitable ... invalid character '—'"
    value = "BLOQUE — page de dépôt non chargée"
    ex = _executor(value)
    assert ex._evaluate_condition('$@_data_step_5 == "BLOQUE"') is False
    assert ex._evaluate_condition('$@_data_step_5 != "BLOQUE"') is True


def test_condition_valeur_avec_guillemets_et_saut_de_ligne():
    value = 'Il a dit "oui"\npuis — fin'
    ex = _executor(value)
    # Aucune exception : la valeur est un littéral Python échappé.
    assert ex._evaluate_condition('$@_data_step_5 == "oui"') is False
    assert ex._evaluate_condition('$@_data_step_5 != "oui"') is True


def test_condition_valeur_avec_point_exclamation_garde_le_texte():
    # `!` était normalisé en ` not ` PARTOUT, y compris dans la chaîne.
    ex = _executor("yes!")
    assert ex._evaluate_condition('$@_data_step_5 == "yes!"') is True
    assert ex._evaluate_condition('$@_data_step_5 == "yes"') is False


def test_condition_bool_channel_reste_un_booleen():
    # La chaîne "false" ne doit jamais être truthy pour un booléen.
    assert _executor("true", key="bool_step_5")._evaluate_condition("$@_bool_step_5") is True
    assert _executor("false", key="bool_step_5")._evaluate_condition("$@_bool_step_5") is False
    assert _executor("false", key="bool_step_5")._evaluate_condition(
        "$@_bool_step_5 == False") is True
    # Même sémantique historique pour un canal data_ nu.
    assert _executor("false", key="data_step_5")._evaluate_condition("$@_data_step_5") is False


def test_condition_texte_multi_mots_compare_normalise():
    ex = _executor("OUI.")
    assert ex._evaluate_condition('$@_data_step_5 == "oui"') is True


def test_condition_non_scalaire_rend_false_sans_exception():
    ex = _executor({"key": "val"})
    assert ex._evaluate_condition('$@_data_step_5 == "yes"') is False
    ex2 = _executor(["a", "b"])
    assert ex2._evaluate_condition("$@_data_step_5") is False


def test_condition_cassee_leve_toujours():
    with pytest.raises(_ConditionError):
        _executor("yes")._evaluate_condition("== 5")


# ---------------------------------------------------------------------------
# 2. DeepSeek : l'image part réellement dans le payload
# ---------------------------------------------------------------------------

class _Out(BaseModel):
    ok: bool


def test_deepseek_envoie_image_en_data_uri():
    provider = DeepSeekProvider(["fake-key"], "deepseek-flash", "system")
    provider.STREAMS_STRUCTURED = False

    captured = {}

    async def fake_http(payload, endpoint="https://api.deepseek.com/chat/completions"):
        captured["payload"] = payload
        return {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    provider._execute_http_request = fake_http  # type: ignore[assignment]

    raw = b"\x89PNG\r\n\x1a\nfake-png-bytes"
    asset = SimpleNamespace(
        filename="capture.png",
        raw_bytes=raw,
        asset_meta=SimpleNamespace(mime_type="image/png"),
    )

    out = asyncio.run(
        provider.generate_structured_output(
            prompt="Décris cette capture.",
            response_schema=_Out,
            media_assets=[asset],
        )
    )
    assert out.ok is True

    content = captured["payload"]["messages"][-1]["content"]
    assert isinstance(content, list)
    types = [part.get("type") for part in content]
    assert "image_url" in types
    image_part = next(p for p in content if p.get("type") == "image_url")
    expected_b64 = base64.b64encode(raw).decode("utf-8")
    assert image_part["image_url"]["url"] == f"data:image/png;base64,{expected_b64}"
    # Plus aucun placeholder texte à la place de l'image.
    assert all(
        "[Fichier/Document joint" not in str(p.get("text", "")) for p in content
    )


# ---------------------------------------------------------------------------
# 3. is_crucial : saut légitime = pas d'échec de convergence
# ---------------------------------------------------------------------------

class _Ctx:
    def scope(self, **k):
        @contextmanager
        def _cm():
            yield
        return _cm()

    def get(self, k, d=None):
        return "m1"


def _executor_harness(outputs, converges):
    async def _noop(*a, **k):
        return None

    rs = SimpleNamespace(
        cancel_requested=False, mission_rum={}, execution_context=_Ctx(),
        language="en")
    solver = SimpleNamespace(
        id="m", variable_registry={}, runtime_state=rs,
        current_attempt=SimpleNamespace(attempt_number=1),
        _get_registry_metadata_view=lambda: {}, propagate_event=_noop)

    ex = Executor.__new__(Executor)
    ex.solver = solver
    ex._applied_waits = []
    ex._perception_trail = []
    ex._step_event_meta = lambda node: {}
    ex._propagate_crucial_variable = lambda name: None

    async def _credit(child, ok):
        return None

    async def _wait(step, when):
        return 0

    async def _exec_step(step, ctx, node=None):
        return outputs[step.id]

    async def _conv(step, out, sup=None, node=None, action_success=True):
        return ConvergenceDecision(is_convergent=converges[step.id], reason="x")

    ex._credit_abstract_child = _credit
    ex._apply_step_wait = _wait
    ex._execute_step_action = _exec_step
    ex._check_convergence = _conv
    return ex


def test_etape_cruciale_sautee_ne_fait_pas_echouer_l_execution():
    plan = Plan(goal="g", steps=[
        PlanStep(id="step_1", description="dire", type=StepType.DIRECT_ANSWER,
                 response_text="ouverture confirmée", expected_result="any"),
        PlanStep(id="step_2", description="branche non prise", type=StepType.DIRECT_ANSWER,
                 response_text="fermée", expected_result="any",
                 output_variable_name="branche_fermee",
                 execute_if="$@_bool_step_1 == False", is_crucial=True),
    ])
    ex = _executor_harness(
        outputs={"step_1": (True, "ouverture confirmée", None)},
        converges={"step_1": True},
    )
    propagated = []
    ex._propagate_crucial_variable = lambda name: propagated.append(name)
    attempt = SimpleNamespace(add_node=lambda n: None, plan_id="plan-test")

    res = asyncio.run(ex.execute_plan(plan, "INPUT-CTX", attempt))

    assert res.status == ExecutionStatus.SUCCESS
    assert res.skipped_crucial_ids == ["step_2"]
    assert "ÉTAPES SAUTÉES" in res.final_context
    # Une branche NON PRISE ne doit pas polluer le RUM (mis en avant).
    assert propagated == []


def _solver_with_skipped_crucial(skipped_ids):
    """Pilote `Solver.run()` avec un Executor qui rend un succès + sauts."""
    rs = SimpleNamespace(
        cancel_requested=False,
        solver_registry={},
        cache_manager=None,
        skill_registry=None,
        discovery_engine=None,
        execution_context=SimpleNamespace(scope=lambda **kw: nullcontext()),
        update_marker=lambda k, v: None,
        generation_epoch=0,
    )
    s = Solver.__new__(Solver)
    s.id = "root-test"
    s.goal = "but générique"
    s.depth = 0
    s.context = ""
    s.parent = SimpleNamespace(id="parent")
    s.parent_step_id = None
    s.runtime_state = rs
    s.signatures = []
    s._similar_missions = None
    s.variable_registry = {}
    s.current_attempt = None
    s._preexecution_failures = 0
    s.last_failure_bundle = None
    s.last_breakout_report = None
    s._candidate_skills = []

    async def fake_feasibility(*a, **k):
        return SimpleNamespace(is_possible=True, reason="", refined_strategy="strat")

    async def fake_plan(*a, **k):
        return SimpleNamespace(steps=[], model_dump=lambda mode="json": {})

    async def fake_execute(*a, **k):
        return SimpleNamespace(
            status=ExecutionStatus.SUCCESS,
            final_context="tour fini",
            error_reason=None,
            failure_class=None,
            target_entity=None,
            failure_bundle=None,
            breakout_report=None,
            material_success_count=0,
            evidence_success_count=0,
            tool_call_count=0,
            response="ok",
            execution_tree=None,
            skipped_crucial_ids=list(skipped_ids),
        )

    async def fake_verify(final_result, strict=False):
        return True, ""

    async def fake_validate(*a, **k):
        return True

    async def fake_propagate(*a, **k):
        return None

    async def fake_skill(*a, **k):
        return None

    s._check_feasibility = fake_feasibility
    s.planner = SimpleNamespace(propose_plan=fake_plan, _cached_advice=None)
    s.executor = SimpleNamespace(execute_plan=fake_execute)
    s._verify_mission_convergence = fake_verify
    s.validate_plan = fake_validate
    s.propagate_event = fake_propagate
    s._handle_skill_lifecycle_post_execution = fake_skill
    s._get_registry_metadata_view = lambda: {}
    s._format_registry_view = lambda meta: ""
    return s


def test_solver_ne_bloque_plus_sur_une_etape_cruciale_sautee():
    # Ancien comportement : attempt FAILED + relance, uniquement à cause du saut.
    s = _solver_with_skipped_crucial(["step_2"])
    res = asyncio.run(s.run())
    assert res.status == ExecutionStatus.SUCCESS


# ---------------------------------------------------------------------------
# 4. Guidance planner : un oui/non se branche sur le booléen
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["base", "fr", "en"])
def test_planner_branche_un_oui_non_sur_le_booleen(lang):
    root = Path(__file__).resolve().parent.parent / "prompts" / lang
    planner = (root / "planner.md").read_text(encoding="utf-8")
    grammar = (root / "plan_grammar.md").read_text(encoding="utf-8")

    assert '$@_bool_step_1 == True' in planner
    assert '$@_bool_step_1 == False' in planner
    assert '$@_data_step_1 == "yes"' not in planner
    assert '$@_data_step_1 == "no"' not in planner
    assert "VERDICT" in grammar or "verdict" in grammar


# ---------------------------------------------------------------------------
# 5. Médias : le contenu fait foi, jamais un faux data URI
#
# Mission 1d2ec8d2 (2026-12-01) : `lll.png` (~30 Ko) était rejeté par
# DeepSeek (« You have uploaded an unsupported image »). Le fichier source
# n'était plus lisible au moment de l'appel ; le cerveau retombait sur le
# `content` texte de l'hôte, qui est une décodification UTF-8 destructrice
# d'un binaire (U+FFFD), puis l'envoyait comme `data:image/png;base64,...`.
# DeepSeek détecte le format par le CONTENU : ces octets ne sont pas un PNG.
# ---------------------------------------------------------------------------

def _valid_png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _corrupted_png_text() -> str:
    # Ce que devient un binaire passé par QString::fromUtf8 côté hôte.
    return "\ufffdPNG\n\x1a\n\x00\x00\x00IHDR" + "\ufffd" * 32


def _asset(**kwargs):
    defaults = {
        "target_id": "lll.png",
        "filename": "lll.png",
        "asset_meta": SimpleNamespace(mime_type="image/png"),
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_png_corrompu_n_est_jamais_transmis_comme_image():
    asset = _asset(raw_content=_corrupted_png_text())

    norm = normalize_media_asset(asset)
    assert norm["is_image"] is False
    assert norm["base64_data"] == ""
    assert norm["invalid_reason"]

    wrapped = BaseProvider.extract_normalized_media_assets([asset])
    assert len(wrapped) == 1
    assert wrapped[0]["is_image"] is False
    assert wrapped[0]["invalid_reason"]


def test_mime_declare_ne_prime_pas_sur_le_contenu():
    # Un PNG déclaré JPEG reste un PNG : on renvoie le MIME réel.
    asset = _asset(
        filename="photo.jpg",
        asset_meta=SimpleNamespace(mime_type="image/jpeg"),
        raw_bytes=_valid_png_bytes(),
    )
    norm = normalize_media_asset(asset)
    assert norm["is_image"] is True
    assert norm["mime_type"] == "image/png"


def test_data_uri_dans_raw_content_est_decodee():
    raw = _valid_png_bytes()
    asset = _asset(
        raw_content="data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    )
    norm = normalize_media_asset(asset)
    assert norm["is_image"] is True
    assert norm["data_bytes"] == raw
    assert norm["mime_type"] == "image/png"


def test_palette_minimale_refuse_bmp():
    assert "image/bmp" not in SUPPORTED_IMAGE_MIMES
    asset = _asset(
        filename="capture.bmp",
        asset_meta=SimpleNamespace(mime_type="image/bmp"),
        raw_bytes=b"BM" + b"0" * 32,
    )
    norm = normalize_media_asset(asset)
    assert norm["is_image"] is False
    assert "non supporté" in norm["invalid_reason"]


def test_ingestion_lit_les_octets_reels_avant_que_le_fichier_disparaisse(tmp_path):
    png = _valid_png_bytes()
    path = tmp_path / "lll.png"
    path.write_bytes(png)

    registry = AssetRegistry(session_id="s1")
    ingestor = InputIngestor()
    ingestor.ingest(
        user_text="analyse cette image",
        turn_index=1,
        session_id="s1",
        registry=registry,
        attachments=[{
            "name": "lll.png",
            "path": str(path),
            "mime_type": "image/png",
            # L'hôte envoie aussi un `content` texte corrompu : il ne doit
            # jamais primer sur les octets réels du fichier.
            "content": _corrupted_png_text(),
        }],
    )

    asset = registry.resolve_asset("files://lll.png")
    assert isinstance(asset, BinaryDataAsset)
    assert asset.raw_bytes == png
    assert asset.asset_meta.mime_type == "image/png"
    assert asset.asset_meta.encoding == "base64"
    assert asset.asset_meta.char_count == 0
    assert asset.asset_meta.custom_attributes["media_source"] == "filepath"

    norm = BaseProvider.extract_normalized_media_assets([asset])
    assert norm[0]["is_image"] is True
    assert norm[0]["data_bytes"] == png
    assert norm[0]["mime_type"] == "image/png"


def test_ingestion_media_illisible_est_marque_sans_inventer():
    registry = AssetRegistry(session_id="s1")
    ingestor = InputIngestor()
    ingestor.ingest(
        user_text="analyse cette image",
        turn_index=1,
        session_id="s1",
        registry=registry,
        attachments=[{
            "name": "lll.png",
            "mime_type": "image/png",
            "content": _corrupted_png_text(),
            # Pas de `path` : le fichier source est inaccessible.
        }],
    )

    asset = registry.resolve_asset("files://lll.png")
    assert isinstance(asset, BinaryDataAsset)
    assert asset.raw_bytes == b""
    assert asset.asset_meta.custom_attributes.get("media_unreadable") is True
    assert validate_image_asset(asset)


def test_llm_analyze_data_refuse_une_image_illisible_avec_un_motif_clair():
    from tools.internal_tools import llm_analyze_data

    asset = _asset(raw_content=_corrupted_png_text())
    asset.get_uri = lambda: "files://lll.png"  # type: ignore[attr-defined]

    class _Runtime:
        _solver_registry_for_tools = {
            "data_image_lll": {"type": "asset", "asset": asset},
        }
        current_asset_registry = None
        asset_registry = None
        discovery_engine = None
        language = "fr"

    res = asyncio.run(llm_analyze_data(
        {"source": "data_image_lll", "query": "Décris cette image."},
        _Runtime(),
    ))
    assert res["result"] is False
    assert "non analysable" in res["message"]
    assert "image" in res["message"].lower()


def test_deepseek_ne_construit_pas_de_data_uri_pour_un_png_corrompu():
    provider = DeepSeekProvider(["fake-key"], "deepseek-flash", "system")
    provider.STREAMS_STRUCTURED = False

    captured = {}

    async def fake_http(payload, endpoint="https://api.deepseek.com/chat/completions"):
        captured["payload"] = payload
        return {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    provider._execute_http_request = fake_http  # type: ignore[assignment]
    asset = _asset(raw_content=_corrupted_png_text())

    asyncio.run(provider.generate_structured_output(
        prompt="Décris cette image.",
        response_schema=_Out,
        media_assets=[asset],
    ))

    content = captured["payload"]["messages"][-1]["content"]
    assert isinstance(content, list)
    assert all(part.get("type") != "image_url" for part in content)
    assert any(
        "IMAGE NON DÉCODABLE" in str(part.get("text", ""))
        for part in content
    )


# ---------------------------------------------------------------------------
# 6. Convergence : `any` accepte une VALEUR, jamais un ÉCHEC de production
#
# Mission 1d2ec8d2 (2026-12-01) : step_1 (`tool_manager` -> `llm_analyze_data`)
# a échoué sur l'image mais `expected_result="any"` l'a absorbé. step_3 a
# ensuite référencé `data_desc_lll`, jamais produit, et son échec
# « Variable(s) introuvable(s) » a lui aussi été absorbé : la réponse finale
# contenait `$@_data_desc_lll` non résolu.
# ---------------------------------------------------------------------------

def _ex():
    return Executor.__new__(Executor)


def test_any_refuse_un_echec_de_production_sans_valeur():
    # Aucune donnée produite + sortie d'erreur = échec, pas une valeur.
    ok, why = _ex()._verify_rigid_outcome(
        "any",
        "Erreur : Variable(s) introuvable(s) : data_desc_lll",
        "Variable(s) introuvable(s) : data_desc_lll",
        "false",
    )
    assert ok is False
    assert "échec" in why.lower() or "valeur" in why.lower()


def test_any_accepte_encore_une_valeur_negative_portee_par_la_donnee():
    # Perception négative : l'observation EST la donnée, elle reste branchable.
    ok, _ = _ex()._verify_rigid_outcome(
        "any",
        "non. On voit actuellement Qt Creator.",
        "Paint absent",
        "false",
    )
    assert ok is True


def test_any_accepte_une_valeur_negative_sans_donnee_ni_erreur():
    # Statut false brut, sans sortie d'erreur : valeur négative légitime.
    ok, _ = _ex()._verify_rigid_outcome("any", "false", "", "false")
    assert ok is True

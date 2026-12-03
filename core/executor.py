from __future__ import annotations

import asyncio
import json
import os
import base64
import mimetypes
from typing import List, Optional, Tuple, Any, Dict
from .plan_models import Plan, PlanStep, SolverResult, ExecutionStatus, StepType, ConvergenceDecision, classify_failure_origin, is_alignment_failure_code
from core.constants import Events, ASSET_INLINE_LIMIT
from utils.logger import Logger
import re
from datetime import datetime
from core.i18n import _
from core.prompt_loader import get_prompt_loader
from core.prompt_sanitizer import redact_binary_payloads
from core.execution_models import (
    ExecutionNode,
    PlanAttempt,
    FailureClass,
    INFRA_FAILURE_CODES,
)
from core.discovery.data_asset import ToolOutputDataAsset
import time


class _ConditionError(Exception):
    """Condition `execute_if` inexploitable (syntaxe/typage) : l'étape échoue,
    elle n'est jamais sautée silencieusement."""


def _error_code_of(value: Any) -> str:
    """Code d'erreur fermé porté par un objet hôte/outil, dict ou objet.

    Formes connues : `{"error": {"code": ...}}`, `{"error_code": ...}`, un
    objet avec `.error.code` ou `.error_code`. On lit, on ne devine pas :
    absence de code = chaîne vide (jamais un code inventé).
    """
    if value is None:
        return ""
    try:
        if isinstance(value, dict):
            error = value.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or "").strip()
                if code:
                    return code
            return str(value.get("error_code") or value.get("code") or "").strip()
        error = getattr(value, "error", None)
        if isinstance(error, dict):
            code = str(error.get("code") or "").strip()
            if code:
                return code
        if error is not None and not isinstance(error, dict):
            code = str(getattr(error, "code", "") or "").strip()
            if code:
                return code
        return str(getattr(value, "error_code", "") or "").strip()
    except Exception:
        return ""


def _failure_error_code(node: Any) -> str:
    """Code d'erreur porté par un nœud d'exécution, quel que soit son canal.

    Trois canaux coexistent : `failure_bundle` (skills), `result` (enveloppe
    brute de l'outil) et `error_code` (routage interne). La branche outil et la
    branche convergence doivent lire le MÊME code : sans ça, une panne
    d'infrastructure détectée sur le résultat est perdue au moment de la
    convergence, et l'échec est imputé au plan (mission 2 : `PROVIDER_UNAVAILABLE`
    classé `CONVERGENCE_FAILURE`).
    """
    for attr in ("failure_bundle", "result"):
        try:
            code = _error_code_of(getattr(node, attr, None))
        except Exception:
            code = ""
        if code:
            return code
    try:
        return str(getattr(node, "error_code", "") or "").strip()
    except Exception:
        return ""



# Sentinelle BUG-2 : opérande NON scalaire (dict/liste) issu de l'interpolation
# d'une variable. Une condition qui compare un non-scalaire est « insuffisante »
# par nature -> évaluée à False + avertissement (principe A4b), JAMAIS un crash
# qui tuerait une étape cruciale. Reste distinct d'une vraie erreur de syntaxe,
# laquelle continue de lever `_ConditionError`.
_NONSCALAR = object()


# Champs-références : NOMS de variables à résoudre par l'outil lui-même,
# jamais interpolés par l'executor (sinon l'outil reçoit la valeur et la
# cherche comme un nom -> "Variable ... introuvable"). Noms de nos
# méta-outils internes, aucun hôte cité.
_REFERENCE_FIELDS = frozenset({"source_data", "source", "sources"})

# Etapes d'alignement/perception : un `false` y est une DONNEE (le monde ne
# correspond pas), pas une panne d'outil.
_ALIGNMENT_STEP_TOOLS = frozenset({"perceive_understand", "perceive_action"})
# Le code d'échec suffit : `is_alignment_failure_code` classe par préfixe
# (`TARGET_*` / `SURFACE_*`, moins les codes de contrat). Aucune liste de noms
# de codes n'est tenue ici : un hôte peut en ajouter sans mise à jour.


def resolve_wait_ms(planner_ms: Any, host_ms: Any, default_ms: Any) -> Tuple[int, str]:
    """Attente effective D3 : planner explicite (même 0) > hôte déclaré >
    défaut ManAgent. Retourne (ms >= 0 plafonné 30 s, source parmi
    plan/hote/defaut/aucune). Fonction pure, testée vite."""
    try:
        if planner_ms is not None:
            return max(0, min(int(planner_ms), 30000)), "plan"
        if host_ms is not None:
            _h = int(host_ms)
            if _h > 0:
                return max(0, min(_h, 30000)), "hote"
            return 0, "aucune"
        if default_ms is not None:
            _d = int(default_ms)
            if _d > 0:
                return max(0, min(_d, 30000)), "defaut"
    except Exception:
        pass
    return 0, "aucune"


class Executor:
    def __init__(self, solver_node):
        self.solver = solver_node

    def _step_event_meta(self, node: 'ExecutionNode') -> dict:
        """
        Métadonnées communes à injecter dans chaque événement STEP_STATUS_CHANGED
        pour que le frontend puisse afficher les arguments d'outil et les
        horodatages dans le panneau de détails d'une étape. Ces informations
        existent déjà intégralement sur `node` (ExecutionNode) mais n'étaient
        jusqu'ici jamais transmises au-delà du backend.
        """
        meta = {
            "started_at": datetime.fromtimestamp(node.started_at).isoformat() if node.started_at else None,
            "ended_at": datetime.fromtimestamp(node.ended_at).isoformat() if getattr(node, "ended_at", None) else None,
        }
        _plan_id = getattr(self, "_current_plan_id", None)
        if _plan_id:
            meta["plan_id"] = _plan_id
        if node.tool_name:
            meta["tool_name"] = node.tool_name
        if node.tool_args:
            meta["tool_args"] = node.tool_args
        return meta

    async def execute_plan(self, plan: Plan, current_context: str, current_attempt: PlanAttempt) -> SolverResult:
        Logger.info(f"[Executor] 🚀 Initialisation de l'exécution du plan : '{plan.goal}'")
        # Écho de l'identité de plan dans chaque step.status_changed (observabilité hôte).
        self._current_plan_id = getattr(current_attempt, "plan_id", None)

        user_responses: List[str] = []
        executed_steps_trace: List[str] = []
        accumulated_context = current_context
        # Anti faux-succès (Alerte 1) : seules les actions matérielles comptent.
        tool_call_count = 0
        material_success_count = 0
        evidence_success_count = 0
        # Étapes cruciales sautées : signal RUM/observabilité UNIQUEMENT. Une
        # branche conditionnelle exclusive en saute toujours une : ce n'est pas
        # un échec de convergence.
        skipped_crucial_ids: List[str] = []
        # Toutes les étapes sautées par branchement (cruciales ou non) : sert
        # au log final honnête, jamais à bloquer la convergence.
        skipped_step_ids: List[str] = []
        # Micro-réessais locaux : 1 seul par étape et par tentative (cas H4 :
        # chargement en cours). Jamais sur args invalides (attendre ne répare
        # pas une mauvaise commande).
        micro_retried_ids: set = set()
        self._applied_waits: List[Dict[str, Any]] = []
        self._perception_trail: List[str] = []
        _NO_RETRY_MARKERS = (
            "unknown", "inconnu", "invalid", "invalide", "missing", "manquant",
            "required", "requis", "schema", "illegal", "interdit", "parse",
            "syntax", "syntaxe",
        )
        # Outils d'alignement : un `false` n'est pas une panne du monde.
        # (constante module `_ALIGNMENT_STEP_TOOLS`)

        if not hasattr(self.solver.runtime_state, 'mission_rum'):
            self.solver.runtime_state.mission_rum = {}

        try:
            for step in plan.steps:
                if self.solver.runtime_state.cancel_requested:
                    Logger.warning(f"[Executor] 🛑 Interruption demandée à l'étape [{step.id}].")
                    return SolverResult(
                        status=ExecutionStatus.FAILED,
                        final_context=accumulated_context,
                        error_reason=_("Exécution interrompue"),
                        failure_class=FailureClass.USER_CANCELLED,
                        material_success_count=material_success_count,
                        evidence_success_count=evidence_success_count,
                        tool_call_count=tool_call_count,
                        skipped_crucial_ids=list(skipped_crucial_ids),
                    )

                with self.solver.runtime_state.execution_context.scope(step_id=step.id):
                    node = ExecutionNode(
                        step_id=step.id,
                        description=step.description,
                        step_type=step.type.value,
                        tool_name=step.tool_name if step.type == StepType.TOOL_CALL else None,
                        tool_args=step.get_parsed_args if step.type == StepType.TOOL_CALL else None,
                        expected_result=step.expected_result,
                        status=ExecutionStatus.PENDING,
                        started_at=time.time()
                    )
                    current_attempt.add_node(node)

                    if step.execute_if:
                        try:
                            condition_evaluation = self._evaluate_condition(step.execute_if)
                        except _ConditionError as cond_err:
                            Logger.error(f"[Executor] ⛔ Condition cassée à l'étape [{step.id}] : {cond_err}")
                            step.status = ExecutionStatus.FAILED
                            node.status = ExecutionStatus.FAILED
                            node.error_reason = str(cond_err)
                            node.failure_origin = "ARGS_INVALID"
                            node.ended_at = time.time()
                            await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                                "step_id": step.id,
                                "status": ExecutionStatus.FAILED,
                                "reason": str(cond_err),
                                **self._step_event_meta(node)
                            })
                            step.result_context = str(cond_err)
                            if step.is_crucial:
                                skipped_crucial_ids.append(step.id)
                            continue
                        if not condition_evaluation:
                            Logger.info(f"[Executor] ⏭️ Étape [{step.id}] SAUTÉE.")
                            step.status = ExecutionStatus.SKIPPED
                            node.status = ExecutionStatus.SKIPPED
                            skipped_step_ids.append(step.id)
                            node.actual_result = _("Étape ignorée par branchement conditionnel : {}").format(step.execute_if)
                            node.ended_at = time.time()

                            await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                                "step_id": step.id,
                                "status": ExecutionStatus.SKIPPED,
                                "reason": _("Condition ({}) non remplie").format(step.execute_if),
                                **self._step_event_meta(node)
                            })

                            step.result_context = _("Étape ignorée par branchement conditionnel : {}").format(step.execute_if)

                            # --- TRACE SAUTÉE (ENRICHIE, SANS TRONCATURE) ---
                            tool_info = f" [{step.tool_name}]" if step.type == StepType.TOOL_CALL and step.tool_name else ""
                            executed_steps_trace.append(
                                _("- [{}] {} {} : Sautée (Condition non remplie)").format(
                                    step.id,
                                    step.description,
                                    step.type.value + tool_info
                                )
                            )

                            # Définir une variable de contrôle pour l'étape sautée (si output_variable_name est défini)
                            if step.output_variable_name:
                                self.solver.variable_registry[step.output_variable_name] = {
                                    "value": "false",
                                    "description": step.output_variable_desc or _("Statut de l'étape sautée {}").format(step.id),
                                    "source": self.solver.id,
                                    "timestamp": datetime.now().isoformat()
                                }
                                # Pas de propagation RUM : une branche NON PRISE
                                # ne doit pas mettre en avant un faux « false »
                                # comme si c'était la donnée qui répond.

                            if step.is_crucial:
                                skipped_crucial_ids.append(step.id)
                            continue

                    if step.type == StepType.TOOL_CALL:
                        tool_call_count += 1
                    Logger.info(f"[Executor] ⚙️ Traitement de l'étape [{step.id}] -> {step.description}")
                    await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                        "step_id": step.id,
                        "status": ExecutionStatus.RUNNING,
                        "description": step.description,
                        **self._step_event_meta(node)
                    })

                    child_solver = None
                    if step.type == StepType.ABSTRACT_TASK:
                        success, execution_output, supplemental_data, child_result, child_solver = await self._handle_abstract_task(step, accumulated_context)
                        if child_result and child_result.execution_tree:
                            node.child_execution_tree = child_result.execution_tree
                    else:
                        if step.type == StepType.TOOL_CALL and step.tool_name:
                            await self._apply_step_wait(step, "before")
                        success, execution_output, supplemental_data = await self._execute_step_action(step, accumulated_context, node=node)

                    if step.type == StepType.TOOL_CALL and success and execution_output is not None:
                        if getattr(node, "raw_tool_success", None) is None:
                            node.raw_tool_success = str(execution_output).strip().lower() == "true"

                    if step.type == StepType.DIRECT_ANSWER and success:
                        step_bool_id = f"bool_{step.id}"
                        step_data_id = f"data_{step.id}"

                        bool_entry = {
                            "value": "true",
                            "description": step.output_variable_desc or _("Statut de l'étape {}").format(step.id),
                            "source": self.solver.id,
                            "timestamp": datetime.now().isoformat()
                        }
                        data_entry = {
                            "value": execution_output,
                            "description": step.output_variable_desc or _("Résultat de l'étape {}").format(step.id),
                            "source": self.solver.id,
                            "timestamp": datetime.now().isoformat()
                        }
                        self._tag_attempt(bool_entry)
                        self._tag_attempt(data_entry)

                        self.solver.variable_registry[step_bool_id] = bool_entry
                        self.solver.variable_registry[step_data_id] = data_entry

                        if step.output_variable_name:
                            raw_out_name = step.output_variable_name
                            clean_out_name = re.sub(r'^(bool_|data_)+', '', raw_out_name)
                            out_bool_name = f"bool_{clean_out_name}"
                            out_data_name = f"data_{clean_out_name}"

                            self.solver.variable_registry[out_bool_name] = bool_entry
                            self.solver.variable_registry[out_data_name] = data_entry
                            if raw_out_name != out_bool_name and raw_out_name != out_data_name:
                                self.solver.variable_registry[raw_out_name] = bool_entry
                            if step.is_crucial:
                                self._propagate_crucial_variable(raw_out_name)

                    if self.solver.runtime_state.cancel_requested:
                        Logger.warning(f"[Executor] 🛑 Interruption après action de l'étape [{step.id}].")
                        node.status = ExecutionStatus.FAILED
                        node.error_reason = _("Arrêté par l'utilisateur.")
                        node.ended_at = time.time()
                        await self._credit_abstract_child(child_solver, False)
                        return SolverResult(status=ExecutionStatus.FAILED, final_context=accumulated_context,
                                            error_reason=_("Arrêté par l'utilisateur."),
                                            failure_class=FailureClass.USER_CANCELLED,
                                            material_success_count=material_success_count,
                                            evidence_success_count=evidence_success_count,
                                            tool_call_count=tool_call_count,
                                            skipped_crucial_ids=list(skipped_crucial_ids))

                    if not success:
                        _err_text = str(supplemental_data or "")
                        _bad_args = any(m in _err_text.lower() for m in _NO_RETRY_MARKERS)
                        if (step.type == StepType.TOOL_CALL and not _bad_args
                                and step.id not in micro_retried_ids):
                            micro_retried_ids.add(step.id)
                            Logger.info(f"[Executor] 🔁 Micro-réessai local de [{step.id}] après pause (1 tentative).")
                            await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                                "step_id": step.id,
                                "status": ExecutionStatus.RUNNING,
                                "reason": _("Micro-réessai local après pause."),
                                **self._step_event_meta(node)
                            })
                            try:
                                await asyncio.sleep(1.5)
                            except Exception:
                                pass
                            success, execution_output, supplemental_data = await self._execute_step_action(step, accumulated_context, node=node)
                        if not success:
                            Logger.error(f"[Executor] ❌ Échec à l'étape [{step.id}].")
                        step.status = ExecutionStatus.FAILED
                        step.result_context = supplemental_data or _("Échec d'exécution de l'action.")
                        node.status = ExecutionStatus.FAILED
                        node.actual_result = supplemental_data
                        node.error_reason = step.result_context
                        _err_code = _failure_error_code(node)
                        _is_infra = _err_code in INFRA_FAILURE_CODES
                        # Une cible non prouvee / un desalignement n'est pas une
                        # panne d'outil : la taxonomie doit le lire (code
                        # structure, pas une sous-chaine de prose).
                        _is_alignment = (
                            str(getattr(step, "tool_name", "") or "")
                            in _ALIGNMENT_STEP_TOOLS
                            or is_alignment_failure_code(_err_code)
                        )
                        _failure_cls = (
                            FailureClass.INFRA_FAILURE
                            if _is_infra
                            else (
                                FailureClass.ALIGNMENT_FAILURE
                                if _is_alignment
                                else FailureClass.EXECUTION_FAILURE
                            )
                        )
                        node.failure_origin = classify_failure_origin(
                            _failure_cls,
                            step.result_context,
                            tool_name=str(getattr(step, "tool_name", "") or ""),
                            error_code=_err_code,
                        )
                        node.ended_at = time.time()
                        # Une panne d'infrastructure ne condamne pas la cible :
                        # l'alias reste valide pour la tentative suivante.
                        if not _is_infra:
                            self._drop_failed_target_alias(step)

                        await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                            "step_id": step.id,
                            "status": ExecutionStatus.FAILED,
                            "reason": step.result_context,
                            **self._step_event_meta(node)
                        })

                        failure_trace = self._build_failure_trace(
                            executed_steps_trace, step, _("Échec d'exécution de l'action"), step.result_context,
                            observation=getattr(node, "result", None),
                        )
                        registry_meta = self.solver._get_registry_metadata_view()
                        # F-blk6 : failure_trace re-liste déjà les étapes réussies ->
                        # ne pas ré-ajouter accumulated_context (doublon) ; garder l'input.
                        final_context = current_context + f"\n{failure_trace}\n\n--- Registre (métadonnées) ---\n{self._format_registry_view(registry_meta)}"
                        await self._credit_abstract_child(child_solver, False)
                        return SolverResult(
                            status=ExecutionStatus.FAILED,
                            final_context=final_context,
                            error_reason=_("Échec à l'étape {} : {}").format(step.id, step.result_context),
                            failure_class=_failure_cls,
                            target_entity="Executor",
                            error_code=_err_code or None,
                            failure_bundle=getattr(node, "failure_bundle", None),
                            breakout_report=getattr(node, "breakout_report", None),
                            failed_tool=str(getattr(step, "tool_name", "") or "") or None,
                            material_success_count=material_success_count,
                            evidence_success_count=evidence_success_count,
                            tool_call_count=tool_call_count,
                            skipped_crucial_ids=list(skipped_crucial_ids),
                        )

                    convergence = await self._check_convergence(step, execution_output, supplemental_data, node=node, action_success=success)

                    if self.solver.runtime_state.cancel_requested:
                        Logger.warning(f"[Executor] 🛑 Interruption après convergence de l'étape [{step.id}].")
                        node.status = ExecutionStatus.FAILED
                        node.error_reason = _("Generation stoppee.")
                        node.ended_at = time.time()
                        await self._credit_abstract_child(child_solver, False)
                        return SolverResult(status=ExecutionStatus.FAILED, final_context=accumulated_context,
                                            error_reason=_("Generation stoppee."),
                                            failure_class=FailureClass.USER_CANCELLED,
                                            material_success_count=material_success_count,
                                            evidence_success_count=evidence_success_count,
                                            tool_call_count=tool_call_count,
                                            skipped_crucial_ids=list(skipped_crucial_ids))

                    if convergence.is_convergent:
                        Logger.info(f"[Executor] ✅ Étape [{step.id}] validée.")
                        await self._credit_abstract_child(child_solver, True)
                        step.status = ExecutionStatus.SUCCESS
                        if step.type == StepType.TOOL_CALL:
                            if self._is_material_action(step.tool_name):
                                material_success_count += 1
                            else:
                                # Lecture prouvée : un résultat réel, mais pas
                                # une action physique (budget/rallonge).
                                evidence_success_count += 1
                        # Ne pas tronquer l'output pour le contexte final, seule l'affichage dans la trace est modifié
                        step.result_context = execution_output
                        node.status = ExecutionStatus.SUCCESS
                        node.actual_result = execution_output
                        node.ended_at = time.time()

                        await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                            "step_id": step.id,
                            "status": ExecutionStatus.SUCCESS,
                            "result": execution_output,
                            **self._step_event_meta(node)
                        })

                        # --- TRACE VALIDÉE (ENRICHIE, SANS TRONCATURE) ---
                        tool_info = f" [{step.tool_name}]" if step.type == StepType.TOOL_CALL and step.tool_name else ""
                        executed_steps_trace.append(
                            _("- [{}] {} {} : {}").format(
                                step.id,
                                step.description,
                                step.type.value + tool_info,
                                execution_output if execution_output else "succès"
                            )
                        )

                        accumulated_context += f"\n[Succès {step.id}] : {execution_output}"

                        # --- D3 waiting_ms : APRÈS si action (laisse retomber).
                        # L'AVANT-lecture est appliqué avant exécution (voir plus haut).
                        if step.type == StepType.TOOL_CALL and step.tool_name:
                            await self._apply_step_wait(step, "after")
                            await self._trace_action_effect(
                                step, execution_output, supplemental_data
                            )

                        if step.type in [StepType.DIRECT_ANSWER, StepType.ABSTRACT_TASK]:
                            if execution_output:
                                user_responses.append(execution_output)

                        if step.is_crucial and step.output_variable_name:
                            self._propagate_crucial_variable(step.output_variable_name)

                    else:
                        Logger.error(f"[Executor] ❌ Échec de convergence à l'étape [{step.id}].")
                        step.status = ExecutionStatus.FAILED
                        step.result_context = _("Divergence constatée : {}").format(convergence.reason)
                        node.status = ExecutionStatus.FAILED
                        node.actual_result = execution_output
                        node.error_reason = convergence.reason
                        # Un échec de convergence peut n'être qu'un emballage :
                        # le résultat de l'action portait déjà un code fermé
                        # (fournisseur muet, quota). Sans cette lecture, la
                        # panne d'infra devenait un échec de plan et consommait
                        # le budget de tentatives (mission 2 : 08:57-08:58).
                        _conv_err_code = _failure_error_code(node)
                        _conv_is_infra = _conv_err_code in INFRA_FAILURE_CODES
                        _conv_is_alignment = (
                            str(getattr(step, "tool_name", "") or "")
                            in _ALIGNMENT_STEP_TOOLS
                            or is_alignment_failure_code(_conv_err_code)
                        )
                        node.error_code = _conv_err_code or getattr(node, "error_code", None)
                        node.failure_origin = classify_failure_origin(
                            FailureClass.INFRA_FAILURE if _conv_is_infra
                            else (
                                FailureClass.ALIGNMENT_FAILURE
                                if _conv_is_alignment
                                else FailureClass.CONVERGENCE_FAILURE
                            ),
                            convergence.reason,
                            tool_name=str(getattr(step, "tool_name", "") or ""),
                            error_code=_conv_err_code,
                        )
                        node.ended_at = time.time()
                        # Une panne d'infrastructure ne condamne pas la cible :
                        # l'alias reste valide pour la tentative suivante.
                        if not _conv_is_infra:
                            self._drop_failed_target_alias(step)

                        # Tag wait-timeout : les attentes appliquées cette tentative
                        # distinguent "trop court ?" d'un vrai problème d'action.
                        try:
                            _waits = getattr(self, "_applied_waits", None) or []
                            if _waits:
                                _wdesc = ", ".join(
                                    f"{w.get('step_id')}:{w.get('ms')}ms({w.get('source')})" for w in _waits)
                                _tag = _(" [attentes appliquées cette tentative : {}]").format(_wdesc)
                                step.result_context += _tag
                                node.error_reason = f"{convergence.reason}{_tag}"
                        except Exception:
                            pass

                        await self.solver.propagate_event(Events.STEP_STATUS_CHANGED, {
                            "step_id": step.id,
                            "status": ExecutionStatus.FAILED,
                            "reason": convergence.reason,
                            **self._step_event_meta(node)
                        })

                        failure_trace = self._build_failure_trace(
                            executed_steps_trace, step, _("Divergence de résultat (Non-convergence)"), convergence.reason,
                            observation=getattr(node, "result", None),
                        )
                        registry_meta = self.solver._get_registry_metadata_view()
                        # F-blk6 : failure_trace re-liste déjà les étapes réussies ->
                        # ne pas ré-ajouter accumulated_context (doublon) ; garder l'input.
                        final_context = current_context + f"\n{failure_trace}\n\n--- Registre (métadonnées) ---\n{self._format_registry_view(registry_meta)}"
                        await self._credit_abstract_child(child_solver, False)
                        return SolverResult(
                            status=ExecutionStatus.FAILED,
                            final_context=final_context,
                            error_reason=_("Divergence détectée à l'étape {} : {}. Piste à évaluer : faire évoluer l'approche de cette étape, ou ajuster l'attente si le délai est plausible. Vérifie aussi une cause en amont si l'indice est ambigu.").format(step.id, convergence.reason),
                            failure_class=(
                                FailureClass.INFRA_FAILURE if _conv_is_infra
                                else (
                                    FailureClass.ALIGNMENT_FAILURE
                                    if _conv_is_alignment
                                    else FailureClass.CONVERGENCE_FAILURE
                                )
                            ),
                            error_code=_conv_err_code or None,
                            target_entity="Executor",
                            failure_bundle=getattr(node, "failure_bundle", None),
                            breakout_report=getattr(node, "breakout_report", None),
                            failed_tool=str(getattr(step, "tool_name", "") or "") or None,
                            material_success_count=material_success_count,
                            evidence_success_count=evidence_success_count,
                            tool_call_count=tool_call_count,
                            skipped_crucial_ids=list(skipped_crucial_ids),
                        )

            final_user_text = "\n\n".join([r for r in user_responses if r])
            final_user_text = self._interpolate_text(final_user_text, for_json=False)

            # Log honnête : une branche conditionnelle laisse toujours des
            # étapes sautées. Dire « toutes les étapes ont convergé » était
            # faux (et masquait les sauts de branche).
            if skipped_step_ids:
                Logger.info(
                    f"[Executor] 🎉 Fin de traitement : étapes exécutées convergées "
                    f"({len(skipped_step_ids)} sautée(s) par branchement : "
                    f"{', '.join(skipped_step_ids[:5])})."
                )
            else:
                Logger.info("[Executor] 🎉 Fin de traitement : toutes les étapes ont convergé.")

            steps_summary = "\n".join(executed_steps_trace) if executed_steps_trace else _("Aucune étape exécutée.")
            registry_meta = self.solver._get_registry_metadata_view()
            registry_text = self._format_registry_view(registry_meta)
            skipped_summary = ""
            if skipped_step_ids:
                skipped_summary = _("\n\n--- ÉTAPES SAUTÉES (BRANCHEMENT) ---\n")
                skipped_summary += ", ".join(skipped_step_ids)

            final_context = (
                _("=== RÉSUMÉ DE L'EXÉCUTION ===\n")
                + steps_summary
                + skipped_summary
                + _("\n\n--- REGISTRE (MÉTADONNÉES) ---\n")
                + registry_text
            )

            return SolverResult(
                status=ExecutionStatus.SUCCESS,
                final_context=final_context,
                response=final_user_text or _("Mission [{}] accomplie.").format(self.solver.id),
                resolved_data=self.solver.variable_registry,
                failure_class=None,
                material_success_count=material_success_count,
                evidence_success_count=evidence_success_count,
                tool_call_count=tool_call_count,
                skipped_crucial_ids=list(skipped_crucial_ids),
            )

        except Exception as e:
            Logger.error(f"[Executor] 🔥 Exception critique : {str(e)}")
            raise e

    # =====================================================
    # PROPAGATION DES VARIABLES CRUCIALES
    # =====================================================

    def _tag_attempt(self, entry: Any) -> Any:
        """Taggue une entrée registre/RUM du n° de tentative (versioning
        léger, zéro purge : l'historique reste, le plus récent prime)."""
        try:
            att = getattr(getattr(self.solver, "current_attempt", None), "attempt_number", None)
            if isinstance(entry, dict) and att is not None:
                entry["attempt_no"] = int(att)
        except Exception:
            pass
        return entry

    def _drop_failed_target_alias(self, step: Any) -> None:
        """Retire du registre l'alias de cible d'une étape en échec (P1-6).

        `perceive_understand` lie l'alias avant l'analyse : si l'analyse
        échoue, l'alias resterait publié avec une cible dont la sémantique
        n'a pas été vérifiée. Ne pas publier est plus sûr que publier faux :
        le nom local reste dans `TargetRegistry` (la cible peut être
        re-sélectionnée), seul l'alias de plan est retiré.
        """
        alias = getattr(step, "output_target_name", None)
        if not isinstance(alias, str) or not alias.strip():
            return
        alias = alias.strip()
        registry = getattr(self.solver, "variable_registry", None)
        if not isinstance(registry, dict):
            return
        entry = registry.get(alias)
        if isinstance(entry, dict) and entry.get("type") == "target":
            registry.pop(alias, None)

    def _note_perception_output(self, step: Any, var_names: Any) -> None:
        """Mémorise les sorties des steps de perception (kind hôte ou
        méta-outils `perceive_*`) pour la preuve finale : les plus
        récentes d'abord, budget capé côté solver. Jamais bloquant."""
        try:
            tname = str(getattr(step, "tool_name", "") or "")
            tm = getattr(self.solver.runtime_state, "tools_manager", None)
            perc = set(tm.perception_tool_names()) if tm is not None and hasattr(tm, "perception_tool_names") else set()
            if tname not in perc and tname not in ("perceive_understand", "perceive_action"):
                return
            trail = getattr(self, "_perception_trail", None)
            if not isinstance(trail, list):
                trail = []
                self._perception_trail = trail
            for vname in list(var_names or []):
                if vname and vname not in trail:
                    trail.append(str(vname))
        except Exception:
            pass

    def _is_material_action(self, tool_name: Any) -> bool:
        """Vrai si l'outil transforme le monde selon son `kind` déclaré.

        Source unique : `get_tool_kind` (manifeste hôte ou déclaration interne).
        Aucun nom d'outil en dur ici : un hôte qui ajoute un outil `action`
        est compté sans que ManAgent le connaisse.
        """
        try:
            tm = getattr(self.solver.runtime_state, "tools_manager", None)
            if tm is None or not hasattr(tm, "get_tool_kind"):
                return True
            return str(tm.get_tool_kind(str(tool_name or ""))).strip() == "action"
        except Exception:
            # Lecture impossible : on ne fabrique pas un succès matériel.
            return False

    def _wait_placement(self, tool_name: Any) -> str:
        """Où l'attente D3 s'applique : AVANT si lecture (laisser arriver),
        APRÈS si action (laisser retomber). Pur (hors lecture manifeste)."""
        try:
            tm = getattr(self.solver.runtime_state, "tools_manager", None)
            perc = set(tm.perception_tool_names()) if tm is not None and hasattr(tm, "perception_tool_names") else set()
        except Exception:
            perc = set()
        name = str(tool_name or "")
        if name in perc or name == "perceive_understand":
            return "before"
        return "after"

    async def _apply_step_wait(self, step: Any, when: str) -> int:
        """Applique l'attente D3 si c'est son tour (before/after).
        Ordre : planner explicite (même 0) > hôte > défaut. Log + paquets
        + compteur. Retourne les ms appliquées."""
        try:
            if self._wait_placement(getattr(step, "tool_name", None)) != when:
                return 0
            try:
                tm = getattr(self.solver.runtime_state, "tools_manager", None)
                host_ms = (tm.get_tool_timeout_ms(step.tool_name)
                           if tm is not None and hasattr(tm, "get_tool_timeout_ms") else None)
            except Exception:
                host_ms = None
            try:
                from core.constants import DEFAULT_WAITING_MS as _DEFAULT_WAIT
            except Exception:
                _DEFAULT_WAIT = 3000
            wait_ms, wait_src = resolve_wait_ms(
                getattr(step, "waiting_ms", None), host_ms, _DEFAULT_WAIT)
            if wait_ms <= 0:
                return 0
            moment = _("avant") if when == "before" else _("après")
            Logger.info(
                f"[Executor] Attente {wait_ms} ms (source {wait_src}) {moment} '{step.tool_name}' [{step.id}].")
            try:
                att_no = getattr(getattr(self.solver, "current_attempt", None), "attempt_number", None)
            except Exception:
                att_no = None
            fields = {
                "step_id": step.id, "ms": wait_ms, "source": wait_src, "moment": when,
                "solver_id": getattr(self.solver, "id", None),
                "attempt_number": att_no,
            }
            Logger.event("pause.started", **fields)
            try:
                await self.solver.propagate_event("pause.started", dict(fields))
            except Exception:
                pass
            import asyncio as _asyncio
            left = wait_ms / 1000.0
            while left > 0:
                if getattr(self.solver.runtime_state, "cancel_requested", False):
                    break
                sl = min(0.25, left)
                await _asyncio.sleep(sl)
                left -= sl
            Logger.event("pause.finished", **fields)
            try:
                await self.solver.propagate_event("pause.finished", dict(fields))
            except Exception:
                pass
            try:
                ws = getattr(self.solver.runtime_state, "waiting_stats", None)
                if not isinstance(ws, dict):
                    ws = {}
                    self.solver.runtime_state.waiting_stats = ws
                ws[wait_src] = int(ws.get(wait_src) or 0) + 1
                applied = getattr(self, "_applied_waits", None)
                if isinstance(applied, list):
                    applied.append({"step_id": step.id, "ms": wait_ms, "source": wait_src})
            except Exception:
                pass
            return wait_ms
        except Exception:
            return 0

    def _propagate_crucial_variable(self, base_name: str) -> None:
        rum = self.solver.runtime_state.mission_rum
        clean_root = re.sub(r'^(bool_|data_)+', '', base_name)
        candidates = [base_name, f"bool_{clean_root}", f"data_{clean_root}"]
        for cand in candidates:
            if cand in self.solver.variable_registry:
                rum[cand] = self._tag_attempt(self.solver.variable_registry[cand])
                Logger.debug(f"[Executor] Variable cruciale '{cand}' propagée vers le RUM.")

    # =====================================================
    # FORMATAGE REGISTRE
    # =====================================================

    def _format_registry_view(self, registry_view: dict) -> str:
        """Résumé borné du registre pour le contexte final.

        Le détail complet (description + source + value_hint par variable)
        dupliquait la section registre compacte des prompts (planner,
        presentator, feasibility) et croissait à chaque tentative : sur le run
        Paint du 28/10, ce bloc représentait 8,7 Ko des 12,5 Ko du contexte du
        5e plan et 14,5 Ko des 26,9 Ko du prompt Presentator. On ne garde donc
        qu'un résumé : nombre d'entrées, répartition par type, aperçu borné des
        noms, et renvoi vers la section registre du prompt.
        """
        if not registry_view:
            return _("(registre vide)")
        counts: dict = {}
        for meta in registry_view.values():
            typ = str(meta.get("type") or "?") if isinstance(meta, dict) else "?"
            counts[typ] = counts.get(typ, 0) + 1
        types_txt = ", ".join(f"{typ}: {n}" for typ, n in sorted(counts.items()))
        names = [str(key) for key in registry_view.keys()]
        preview = ", ".join(names[:12])
        if len(names) > 12:
            preview += ", …"
        return _(
            "{total} entrées ({types}). Détail dans la section registre du prompt. Aperçu : {preview}"
        ).format(total=len(names), types=types_txt, preview=preview)

    # =====================================================
    # INTERPOLATION (MÉTHODE CENTRALE AMÉLIORÉE)
    # =====================================================

    def _resolve_and_hydrate_asset(self, var_name: str, entry: dict) -> Tuple[str, Any]:
        """
        Résout un asset virtuel à partir de son entrée dans variable_registry.
        Retourne (payload_type, payload) où:
        - payload_type = "text" ou "binary"
        - payload = str (pour text) ou {"mime_type": str, "base64": str} (pour binary)
        """
        value = entry.get("value")
        uri = str(value) if value is not None else entry.get("source_uri", "")

        # 1. Chercher dans l'AssetRegistry de la session
        asset_registry = getattr(self.solver.runtime_state, "current_asset_registry", None)
        if not asset_registry and hasattr(self.solver, "parent") and hasattr(self.solver.parent, "asset_registries"):
            session_id = self.solver.runtime_state.execution_context.get("session_id")
            if session_id and session_id in self.solver.parent.asset_registries:
                asset_registry = self.solver.parent.asset_registries[session_id]

        asset = asset_registry.resolve_asset(uri) if asset_registry else None

        # 2. Si trouvé dans l'AssetRegistry
        if asset:
            mime_type = asset.asset_meta.mime_type if asset.asset_meta else "text/plain"

            raw_data = asset.dump_data()
            is_text_type = (
                mime_type.startswith("text/") or
                mime_type in ("application/json", "application/xml", "application/x-yaml", "text/csv", "generic")
            )
            if is_text_type:
                return "text", raw_data
            else:
                b64 = base64.b64encode(raw_data.encode("utf-8", errors="ignore")).decode("utf-8")
                return "binary", {"mime_type": mime_type, "base64": b64}

        # 3. Fallback ultime
        return "text", str(value)

    def _find_var_in_registry(self, var_name: str) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
        if not var_name or not hasattr(self.solver, "variable_registry"):
            return None, None
        reg = self.solver.variable_registry
        if var_name in reg:
            return var_name, reg[var_name]

        # Nettoyage des suffixes d'instance (-00063 etc.)
        base_var = re.sub(r'-\d+$', '', var_name)
        if base_var in reg:
            return base_var, reg[base_var]

        # Normalisation idempotente des préfixes multiples (bool_bool_ -> bool_, data_data_ -> data_)
        is_bool = var_name.startswith("bool_")
        is_data = var_name.startswith("data_")
        clean_root = re.sub(r'^(bool_|data_)+', '', var_name)
        clean_base = re.sub(r'-\d+$', '', clean_root)

        candidates = []
        if is_bool:
            candidates.extend([f"bool_{clean_root}", f"bool_{clean_base}"])
        elif is_data:
            candidates.extend([f"data_{clean_root}", f"data_{clean_base}"])
        else:
            candidates.extend([clean_root, clean_base, f"bool_{clean_root}", f"data_{clean_root}"])

        for cand in candidates:
            if cand in reg:
                return cand, reg[cand]

        # Repli flou (BUG-1) : le suffixe d'instance GLOBAL (`-00036`) n'encode
        # PAS la tentative, or chaque tentative régénère les mêmes noms locaux
        # (`step_5`). Ne JAMAIS renvoyer le premier venu : privilégier la
        # tentative COURANTE, sinon l'entrée la plus récente (suffixe le plus
        # grand). Empêche qu'une variable d'une tentative passée soit lue par la
        # tentative en cours (collision de registre inter-tentatives).
        current_att = None
        try:
            current_att = getattr(
                getattr(self.solver, "current_attempt", None), "attempt_number", None)
        except Exception:
            current_att = None

        best = None  # (rank, clé, valeur)
        for k, v in reg.items():
            k_base = re.sub(r'-\d+$', '', k)
            k_clean = re.sub(r'^(bool_|data_)+', '', k_base)
            if not (k_base == var_name or k_base == base_var or k_clean == clean_base):
                continue
            # Même saveur exigée : une demande bool_ ne rend jamais une
            # donnée data_ (ni l'inverse) — sinon "true" pour "hello".
            k_is_bool = k_base.startswith("bool_")
            k_is_data = k_base.startswith("data_")
            if (is_bool or is_data) and (k_is_bool or k_is_data):
                if is_bool != k_is_bool:
                    continue
            _m = re.search(r'-(\d+)$', k)
            suffix = int(_m.group(1)) if _m else -1
            try:
                entry_att = v.get("attempt_no") if isinstance(v, dict) else None
            except Exception:
                entry_att = None
            att_rank = 1 if (current_att is not None and entry_att == current_att) else 0
            rank = (att_rank, suffix)
            if best is None or rank > best[0]:
                best = (rank, k, v)
        if best is not None:
            return best[1], best[2]
        return None, None

    def _interpolate_text(self, text: str, for_json: bool = False, for_condition: bool = False) -> str:
        """
        Remplace les références $@_nom et @$_nom dans le texte par la valeur de la variable.
        Pour les virtual_assets, hydrate l'asset en texte brut ou JSON base64 agnostique.

        `for_condition` produit un LITTÉRAL Python sûr (chaîne échappée via
        `repr`, booléens nus, sentinelle non scalaire). Une valeur de donnée
        peut contenir `—`, des guillemets ou un saut de ligne : interpolée
        telle quelle dans `execute_if`, elle cassait la syntaxe
        (« invalid character '—' ») au lieu d'être simplement comparée.
        """
        if not text:
            return text
        def replace_var(match):
            var_name = match.group(2)
            matched_key, entry = self._find_var_in_registry(var_name)
            if entry is not None:
                if for_condition:
                    return self._condition_literal(matched_key or var_name, entry)
                value = entry.get("value")
                var_type = entry.get("type")

                # Si la valeur est None, ne JAMAIS injecter la chaîne littérale "None"
                if value is None:
                    if for_json:
                        return "null"
                    Logger.warning(f"[Executor] Variable '{var_name}' présente dans le registre avec valeur None. Référence brute conservée.")
                    return match.group(0)

                # Virtual Asset (URI, input, file, output, etc.)
                if var_type == "virtual_asset" or (isinstance(value, str) and ("://" in value or value.startswith("turn_"))):
                    payload_type, payload = self._resolve_and_hydrate_asset(matched_key or var_name, entry)
                    if payload_type == "text":
                        if for_json:
                            return json.dumps(payload, ensure_ascii=False)
                        return str(payload)
                    else: # binary
                        if for_json:
                            return json.dumps(payload, ensure_ascii=False)
                        return f"[Binary Data ({payload.get('mime_type')}): Base64 length {len(payload.get('base64', ''))}]"

                # Cas où la variable est encapsulée dans un DataAsset
                if isinstance(value, ToolOutputDataAsset) or (isinstance(entry, dict) and entry.get("type") == "asset"):
                    asset = value if isinstance(value, ToolOutputDataAsset) else entry.get("asset")
                    uri = asset.get_uri() if asset else f"outputs://{matched_key or var_name}"
                    if for_json:
                        return json.dumps(uri, ensure_ascii=False)
                    return f"[DataAsset URI: {uri}]"

                if for_json:
                    try:
                        return json.dumps(value, ensure_ascii=False)
                    except TypeError:
                        Logger.warning(f"[Executor] Impossible de sérialiser '{var_name}' en JSON. Utilisation de str().")
                        return str(value)
                else:
                    if isinstance(value, (dict, list)):
                        return json.dumps(value, ensure_ascii=False)
                    else:
                        return str(value)

            if not for_json and not for_condition:
                # Dans un contexte textuel / prompt / goal, conserver la référence intacte
                return match.group(0)
            return f"__UNKNOWN_VAR_{var_name}__"

        return re.sub(r'(\$@_|@\$_)([a-zA-Z0-9_-]+)', replace_var, text)

    @staticmethod
    def _condition_literal(var_key: str, entry: Any) -> str:
        """Rend une variable de registre sous forme de littéral Python sûr.

        - booléen / canal `bool_` → `True` / `False` (jamais la chaîne, sinon
          `bool("false")` vaudrait vrai) ;
        - nombre → littéral numérique ;
        - dict/liste/asset → sentinelle `__NONSCALAR__` (traduite en `False`
          par l'évaluateur, jamais une exception) ;
        - texte libre → `repr()` : guillemets, `—`, sauts de ligne et
          antislashs sont échappés et ne cassent plus la condition.
        """
        value = entry.get("value") if isinstance(entry, dict) else entry
        var_type = entry.get("type") if isinstance(entry, dict) else None

        if value is None:
            return "None"
        if var_type == "asset" or isinstance(value, ToolOutputDataAsset):
            return "__NONSCALAR__"
        if isinstance(value, (dict, list, tuple, set)):
            return "__NONSCALAR__"
        if isinstance(value, bool):
            return "True" if value else "False"
        if isinstance(value, (int, float)):
            return repr(value)

        text = str(value)
        # Un texte exactement "true"/"false" (quelle que soit la casse) est un
        # booléen : conserve la sémantique historique d'un `$@_data_...` nu,
        # sans qu'un "false" devienne truthy parce qu'il est non vide.
        low = text.strip().lower()
        if low in ("true", "false"):
            return "True" if low == "true" else "False"
        return repr(text)

    def _target_consumer_keys(self, tool_name: str) -> set:
        """Parametres consommateurs declares par le contrat de l'outil."""
        try:
            runtime_state = getattr(self.solver, "runtime_state", None)
            tools_mgr = getattr(runtime_state, "tools_manager", None)
            if tools_mgr is None:
                return set()
            contract = tools_mgr.get_target_contract(tool_name)
            return contract.consumer_param_names() if contract else set()
        except Exception:
            return set()

    def _value_source(self, value: Any) -> str:
        """Origine d'une valeur d'argument (pure, jamais bloquante)."""
        if not isinstance(value, str):
            return "non_string"
        match = re.fullmatch(r'(\$@_|@\$_)([a-zA-Z0-9_-]+)', value.strip())
        if not match:
            return "literal"
        _matched_key, entry = self._find_var_in_registry(match.group(2))
        if isinstance(entry, dict):
            return f"alias:{match.group(2)}"
        return f"unresolved:{match.group(2)}"

    def _describe_consumer_values(self, tool_name: str, args: Any) -> Dict[str, str]:
        """Origine de chaque argument consommateur de cible, pour la trace.

        `alias:<nom>` = reference locale resolue, `unresolved:<nom>` = alias
        declare mais absent du registre, `literal` = valeur brute (aucun
        ancrage), `missing` = argument absent, `non_string` = type inattendu.
        Les arguments **non declares** par le contrat sont traces aussi
        (`undeclared:<origine>`) : un parametre exotique qui change le
        comportement de l'outil ne doit jamais etre invisible au rejeu.
        Pur (lecture registre), jamais bloquant.
        """
        keys = self._target_consumer_keys(tool_name)
        if not keys or not isinstance(args, dict):
            return {}
        sources: Dict[str, str] = {}
        for key in sorted(keys):
            if key not in args:
                sources[key] = "missing"
                continue
            sources[key] = self._value_source(args.get(key))
        for key in sorted(str(k) for k in args.keys()):
            if key in keys or key.startswith("_"):
                continue
            sources[key] = f"undeclared:{self._value_source(args.get(key))}"
        return sources

    def _target_arg_sources(self, step: Any, args: Any) -> List[str]:
        """Trace lisible de l'origine des args de cible d'une etape."""
        if not isinstance(args, dict):
            return []
        out: List[str] = []
        tool_name = str(getattr(step, "tool_name", "") or "")
        if tool_name in ("perceive_understand", "perceive_action"):
            for args_key, tool_key in (("source_args", "source_tool"),
                                       ("target_args", "target_producer"),
                                       ("action_args", "action_tool")):
                sub_args = args.get(args_key)
                sub_tool = args.get(tool_key)
                if not isinstance(sub_args, dict) or not isinstance(sub_tool, str):
                    continue
                for key, source in self._describe_consumer_values(sub_tool, sub_args).items():
                    out.append(f"{args_key}.{key}={source}")
        else:
            for key, source in self._describe_consumer_values(tool_name, args).items():
                out.append(f"{key}={source}")
        return out

    def _substitute_consumer_values(self, args: Any, keys: set) -> Any:
        """Substitution brute des noms locaux, sans quoting JSON.

        Seul un jeton exact `$@_nom` / `@$_nom` est remplace. Un texte mixte
        (texte + cible) reste intact : la membrane egress le refusera.
        """
        if not isinstance(args, dict) or not keys:
            return args
        result = dict(args)
        for key in keys:
            if key not in result:
                continue
            value = result[key]
            if not isinstance(value, str):
                continue
            match = re.fullmatch(r'(\$@_|@\$_)([a-zA-Z0-9_-]+)', value.strip())
            if not match:
                continue
            _matched_key, entry = self._find_var_in_registry(match.group(2))
            if not isinstance(entry, dict):
                Logger.warning(
                    f"[Executor] Référence cible non liée '{value.strip()}' "
                    f"pour l'argument '{key}' — la membrane egress va refuser."
                )
                continue
            raw_value = entry.get("value")
            if isinstance(raw_value, str) and raw_value:
                result[key] = raw_value
            else:
                Logger.warning(
                    f"[Executor] Référence cible '{value.strip()}' liée à une "
                    f"valeur inexploitable pour l'argument '{key}'."
                )
        return result

    def _substitute_meta_targets(self, args: Any) -> Any:
        """Applique la substitution cible aux `source_args`/`action_args`."""
        if not isinstance(args, dict):
            return args
        for args_key, tool_key in (
            ("source_args", "source_tool"),
            ("action_args", "action_tool"),
        ):
            sub_args = args.get(args_key)
            sub_tool = args.get(tool_key)
            if not isinstance(sub_args, dict):
                continue
            if not isinstance(sub_tool, str) or not sub_tool.strip():
                continue
            keys = self._target_consumer_keys(sub_tool.strip())
            if keys:
                args[args_key] = self._substitute_consumer_values(sub_args, keys)
        return args

    def _interpolate_dict(self, obj, for_json: bool = True, skip_keys=None):
        """
        Parcourt récursivement un objet et interpole les chaînes.
        `skip_keys` : clés de premier niveau conservées brutes (champs-références).
        Si une valeur correspond exactement à $@_var_name ou @$_var_name et pointe sur un virtual_asset,
        retourne directement la structure hydratée (brute textuelle ou dictionnaire binaire avec base64).
        """
        skip = set(skip_keys or ())
        if isinstance(obj, dict):
            return {
                k: (v if k in skip else self._interpolate_dict(v, for_json, skip_keys))
                for k, v in obj.items()
            }
        elif isinstance(obj, list):
            return [self._interpolate_dict(item, for_json) for item in obj]
        elif isinstance(obj, str):
            match_exact = re.fullmatch(r'(\$@_|@\$_)([a-zA-Z0-9_-]+)', obj.strip())
            if match_exact:
                var_name = match_exact.group(2)
                matched_key, entry = self._find_var_in_registry(var_name)
                if entry is not None:
                    var_type = entry.get("type")
                    val = entry.get("value")

                    if var_type == "virtual_asset" or (isinstance(val, str) and ("://" in val or val.startswith("turn_"))):
                        payload_type, payload = self._resolve_and_hydrate_asset(matched_key or var_name, entry)
                        return payload

            return self._interpolate_text(obj, for_json)
        else:
            return obj

    # =====================================================
    # EXÉCUTION DES ÉTAPES
    # =====================================================

    async def _execute_step_action(self, step: PlanStep, runtime_context: str, node: Optional[ExecutionNode] = None) -> Tuple[bool, str, Optional[str]]:
        if step.type == StepType.DIRECT_ANSWER:
            final_text = step.response_text or _("Réponse formulée.")
            if final_text:
                final_text = self._interpolate_text(final_text, for_json=False)
            return True, final_text, None
        elif step.type == StepType.TOOL_CALL:
            return await self._handle_tool_call(step, node=node)
        else:
            Logger.error(f"[Executor] 🛑 Type de step non pris en charge dans _execute_step_action : '{step.type}'")
            return False, "", _("Erreur de spécification : Le type d'étape '{}' est introuvable.").format(step.type)

    async def _handle_abstract_task(self, step: PlanStep, runtime_context: str) -> Tuple[bool, str, Optional[str], Optional[SolverResult], Optional[Any]]:
        from .solver import Solver, MAX_DEPTH

        is_leaf_mode = False
        if self.solver.depth >= MAX_DEPTH:
            ancestor_chain = self.solver._build_ancestor_chain()

            try:
                extended = await self.solver.request_depth_extension(ancestor_chain, step.id)
            except Exception as e:
                Logger.error(f"[Executor] Échec de la demande d'extension de profondeur : {e}")
                extended = False

            if not extended:
                Logger.warning(
                    f"[Executor] ⚠️ Profondeur maximale atteinte pour [{step.id}] (extension non accordée). "
                    f"Basculement en mode 'Résolution Directe Feuille' : interdiction de sous-délégation récursive "
                    f"et obligation de résoudre par tool_call direct."
                )
                is_leaf_mode = True
            else:
                Logger.info(
                    f"[Executor] 🔓 Profondeur étendue pour [{step.id}] : le juge n'a pas détecté de "
                    f"récursion dégénérée dans la chaîne de sous-tâches actuelle."
                )

        Logger.info(f"[Executor] 🌀 Déploiement d'un sous-agent pour l'identifiant [{step.id}]")

        interpolated_step_context = self._interpolate_text(step.step_context, for_json=False) if step.step_context else ""
        interpolated_goal = self._interpolate_text(step.description, for_json=False)

        if interpolated_step_context != (step.step_context or "") or interpolated_goal != step.description:
            Logger.debug(
                f"[Executor] Variables interpolées pour la sous-tâche [{step.id}] "
                f"avant délégation au Solver enfant (évite la perte de données entre niveaux)."
            )

        dynamic_context = (
            _("--- DIRECTIVE LOCALE SPÉCIFIQUE À CETTE TÂCHE ---\n") +
            _("{}").format(interpolated_step_context or _('Pas de donnees supplementaires'))
        )
        if is_leaf_mode:
            dynamic_context += (
                _("\n\n⚠️ DIRECTIVE OBLIGATOIRE DE NIVEAU TERMINAL (FEUILLE) : "
                  "Tu as atteint la limite de profondeur de décomposition. "
                  "Tu as l'INTERDICTION FORMELLE d'utiliser le type d'étape 'abstract_task'. "
                  "Tu DOIS résoudre cette sous-tâche UNIQUEMENT avec des appels d'outils concrets ('tool_call') "
                  "ou une réponse directe ('direct_answer').")
            )

        child_solver = Solver(
            solver_id=step.id,
            goal=interpolated_goal,
            parent=self.solver,
            provider_manager=self.solver.provider_manager,
            runtime_state=self.solver.runtime_state,
            llm=self.solver.llm,
            depth=self.solver.depth + 1,
            context=dynamic_context,
            parent_step_id=step.id,
            mission_store=getattr(self.solver, "mission_store", None)
        )

        child_result = await child_solver.run()

        if step.output_variable_name:
            base_name = step.output_variable_name
            status_value = "true" if child_result.status == ExecutionStatus.SUCCESS else "false"

        # --- 1. Enregistrement par ID d'étape (step_X) : une clé statut + une clé données.
        # Les alias (base_*, racine) ne sont plus écrits : `_find_var_in_registry`
        # résout toutes les variantes (préfixes/suffixes) depuis la clé canonique.
        step_bool_id = f"bool_{step.id}"
        step_data_id = f"data_{step.id}"
        status_value = "true" if child_result.status == ExecutionStatus.SUCCESS else "false"

        bool_entry = {
            "value": status_value,
            "description": _("Statut de l'étape abstraite {}").format(step.id),
            "source": child_solver.id,
            "timestamp": datetime.now().isoformat()
        }
        self.solver.variable_registry[step_bool_id] = bool_entry

        # --- 2. Détermination de la valeur et de la description de données ---
        if child_result.status == ExecutionStatus.SUCCESS:
            data_value = child_result.response or _("Succès de l'étape abstraite {}").format(step.id)
            data_description = (
                step.output_variable_desc or _("Réponse de l'étape abstraite {}").format(step.id)
            ) + _(" (statut: {})").format(status_value)
        else:
            data_value = child_result.error_reason or _("Échec de l'étape abstraite {}").format(step.id)
            data_description = (
                step.output_variable_desc or _("Erreur de l'étape abstraite {}").format(step.id)
            ) + _(" (statut: {})").format(status_value)

        target_data_var_names = [step_data_id]

        if step.output_variable_name:
            clean_out_name = re.sub(r'^(bool_|data_)+', '', step.output_variable_name).strip() or f"out_{step.id}"
            out_bool_name = f"bool_{clean_out_name}"
            out_data_name = f"data_{clean_out_name}"

            # 1. Enregistrer le statut d'exécution booléen sous bool_
            self.solver.variable_registry[out_bool_name] = {
                "value": status_value,
                "description": step.output_variable_desc or _("Statut de l'étape abstraite {}").format(step.id),
                "source": child_solver.id,
                "timestamp": datetime.now().isoformat()
            }

            # 2. Les données seront injectées sous data_ normalisé
            if out_data_name not in target_data_var_names:
                target_data_var_names.append(out_data_name)

        INLINE_LIMIT = ASSET_INLINE_LIMIT
        data_val_str = str(data_value) if data_value is not None else ""

        if data_value is not None and len(data_val_str) > INLINE_LIMIT:
            session_id = getattr(self.solver.runtime_state, "session_id", "default_session")
            
            if isinstance(data_value, (dict, list)):
                asset_raw_output = json.dumps(data_value, ensure_ascii=False)
            else:
                asset_raw_output = data_val_str

            subtask_asset = ToolOutputDataAsset.create(
                step_id=step.id,
                tool_name="abstract_subtask",
                raw_output=asset_raw_output,
                session_id=session_id,
                custom_attrs={
                    "child_solver_id": child_solver.id,
                    "variable_name": step_data_id,
                    "status": status_value
                }
            )
            if hasattr(self.solver.runtime_state, "discovery_engine") and self.solver.runtime_state.discovery_engine:
                explorer = self.solver.runtime_state.discovery_engine.get_explorer("files")
                if explorer and hasattr(explorer, "registry") and explorer.registry:
                    explorer.registry.register_asset(subtask_asset, scheme="outputs")

            asset_entry = {
                "value": subtask_asset.get_uri(),
                "asset": subtask_asset,
                "type": "asset",
                "description": data_description + _(" [Encapsulé en DataAsset : {} caractères]").format(len(data_val_str)),
                "source": child_solver.id,
                "timestamp": datetime.now().isoformat()
            }
            for vname in target_data_var_names:
                self.solver.variable_registry[vname] = asset_entry
            Logger.info(f"[Executor] 📦 Réponse sous-tâche '{step.id}' ({len(data_val_str)} car.) encapsulée dans '{subtask_asset.get_uri()}'.")
        else:
            data_entry = {
                "value": data_value,
                "description": data_description,
                "source": child_solver.id,
                "timestamp": datetime.now().isoformat()
            }
            self._tag_attempt(data_entry)
            for vname in target_data_var_names:
                self.solver.variable_registry[vname] = data_entry

        if step.is_crucial:
            crucial_target = step.output_variable_name or step_bool_id
            self._propagate_crucial_variable(crucial_target)

        if child_result.status == ExecutionStatus.SUCCESS:
            final_response = child_result.response or _("Objectif de la sous-tâche [{}] atteint.").format(step.id)
            enriched_response = f"[TOOLS OK] {final_response}"
            return True, enriched_response, child_result.final_context, child_result, child_solver
        else:
            error_msg = child_result.error_reason or "Échec de la sous-tâche"
            enriched_error = f"[TOOLS FAILED] {error_msg}"
            return False, "", enriched_error, child_result, child_solver

    def _validate_tool_args(self, tool_name: str, args: dict) -> Tuple[bool, Optional[str]]:
        """
        Validation générique pré-exécution des arguments d'outil pour s'assurer que
        la charge utile est un dictionnaire JSON valide et ne contient pas de pseudo-code
        non résolu ou d'expressions littérales de code résiduelles.
        """
        if not isinstance(args, dict):
            return False, _("Les arguments d'outil doivent être un dictionnaire JSON valide.")

        for key, val in args.items():
            if isinstance(val, str):
                # Détection générique de fuite de pseudo-code (ex: ' "texte".propriété[index] ')
                if re.search(r'["\'].*?["\']\.[a-zA-Z_]\w*\s*\[', val):
                    return False, _(
                        "L'argument '{}' de l'outil '{}' contient une expression de pseudo-code non résolue : '{}'. "
                        "Les valeurs passées aux outils doivent être des données scalaires ou structurées résolues."
                    ).format(key, tool_name, val)

        return True, None

    async def _handle_tool_call(self, step: PlanStep, node: Optional[ExecutionNode] = None) -> Tuple[bool, str, Optional[str]]:
        try:
            tool_args = self._safe_json_loads(step.tool_args_json)
        except json.JSONDecodeError as e:
            error_detail = f"{e.msg} at line {e.lineno} column {e.colno} (pos {e.pos})"
            return False, "", _("Échec de désérialisation JSON initial : {}").format(error_detail)

        # Origine des arguments de cible (alias resolu / litteral / absent) :
        # sans cette trace, un clic sur une cible non ancree est indiscernable
        # d'un clic ancre dans le rapport.
        try:
            _target_sources = self._target_arg_sources(step, tool_args)
            if _target_sources:
                if node is not None:
                    node.metadata["target_args_source"] = list(_target_sources)
                Logger.event(
                    "target_args_source",
                    solver_id=getattr(self.solver, "id", None),
                    step_id=getattr(step, "id", None),
                    tool=step.tool_name,
                    sources=_target_sources,
                )
        except Exception:
            pass

        # --- SI tool_manager, on garde les arguments bruts (avec $@_) ---
        if step.tool_name == "tool_manager":
            tool_args_raw = tool_args.copy()
            tool_args_raw = self._substitute_meta_targets(tool_args_raw)
            Logger.debug(f"[Executor] tool_manager appelé avec arguments bruts : {tool_args_raw}")
            self.solver.runtime_state._solver_registry_for_tools = self.solver.variable_registry
        else:
            consumer_keys = self._target_consumer_keys(step.tool_name)
            if consumer_keys:
                tool_args = self._substitute_consumer_values(tool_args, consumer_keys)
            tool_args_raw = self._interpolate_dict(
                tool_args, for_json=True,
                skip_keys=set(_REFERENCE_FIELDS) | consumer_keys,
            )

        if step.tool_name in ("perceive_understand", "perceive_action"):
            self.solver.runtime_state._solver_registry_for_tools = self.solver.variable_registry
            if getattr(step, "output_target_name", None) and isinstance(tool_args_raw, dict):
                tool_args_raw = dict(tool_args_raw)
                tool_args_raw["_output_target_name"] = step.output_target_name

        # P5 : le routeur de scope doit voir les DataProviders de l'entité
        # courante (solver/planner), pas ceux d'un autre niveau.
        if step.tool_name == "investigate":
            self.solver.runtime_state._scope_router_entity = self.solver

        # Validation déterministe pré-exécution des arguments d'outil
        is_valid_args, validation_err = self._validate_tool_args(step.tool_name, tool_args_raw)
        if not is_valid_args:
            Logger.error(f"[Executor] 🛑 Arguments invalides pour l'outil '{step.tool_name}' à l'étape [{step.id}] : {validation_err}")
            return False, "", validation_err

        hardware_result_str = await self.solver.execute_tool(step.tool_name, tool_args_raw)

        if step.tool_name == "tool_manager":
            self.solver.runtime_state._solver_registry_for_tools = None
        if step.tool_name == "investigate":
            self.solver.runtime_state._scope_router_entity = None

        if hardware_result_str:
            hardware_result_str = hardware_result_str.replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')

        try:
            parsed_result = json.loads(hardware_result_str)
            is_success_flag = str(parsed_result.get("result", "")).strip().lower()
            actual_data = parsed_result.get("data", None)
            tool_error_reason = parsed_result.get("error_reason", None)

            # Les refus pre-dispatch de l'orchestrateur exposent
            # `error: {code, message}` / `message`, mais pas `error_reason`
            # (core/orchestrator.py:2579-2594). Sans ce repli, le planner ne
            # voit qu'un echec generique et replanifie a l'identique.
            if not tool_error_reason and str(is_success_flag).strip().lower() == "false":
                _err = parsed_result.get("error")
                if isinstance(_err, dict):
                    _code = _err.get("code")
                    _msg = _err.get("message")
                elif isinstance(_err, str):
                    _code, _msg = None, _err
                else:
                    _code, _msg = None, None
                if not isinstance(_msg, str) or not _msg.strip():
                    _raw_message = parsed_result.get("message")
                    _msg = _raw_message if isinstance(_raw_message, str) else None
                if _code and _msg:
                    tool_error_reason = f"{_code}: {_msg}"
                elif _msg:
                    tool_error_reason = _msg

            if tool_error_reason is not None and not isinstance(tool_error_reason, str):
                tool_error_reason = str(tool_error_reason)
            # Le code ferme publie par l'outil est conserve sur le noeud : sans
            # lui, un refus de cible redevient une « panne d'outil » au moment
            # de la taxonomie, et la leçon est adressee a la mauvaise entite.
            if node is not None and str(is_success_flag).strip().lower() == "false":
                try:
                    _payload_code = _error_code_of(parsed_result)
                except Exception:
                    _payload_code = ""
                if _payload_code:
                    node.error_code = _payload_code
            if (
                tool_error_reason
                and parsed_result.get("dispatched") is False
                and not tool_error_reason.startswith("[pre-dispatch]")
            ):
                tool_error_reason = f"[pre-dispatch] {tool_error_reason}"
            if tool_error_reason and str(is_success_flag).strip().lower() == "false":
                Logger.warning(
                    f"[Executor] Outil '{step.tool_name}' en echec a l'etape "
                    f"[{step.id}] : {tool_error_reason}"
                )

            error_reason_msg = None
            if tool_error_reason:
                if len(tool_error_reason) >= 800:
                    session_id = getattr(self.solver.runtime_state, "session_id", "default_session")
                    error_asset = ToolOutputDataAsset.create(
                        step_id=step.id,
                        tool_name=step.tool_name,
                        raw_output=tool_error_reason,
                        session_id=session_id,
                        custom_attrs={
                            "mission_id": self.solver.id,
                            "type": "error_log"
                        }
                    )
                    if hasattr(self.solver.runtime_state, "discovery_engine") and self.solver.runtime_state.discovery_engine:
                        explorer = self.solver.runtime_state.discovery_engine.get_explorer("files")
                        if explorer and hasattr(explorer, "registry") and explorer.registry:
                            explorer.registry.register_asset(error_asset, scheme="outputs")
                    error_reason_msg = tool_error_reason[:150] + f"... (Erreur complète tronquée et sauvegardée dans l'asset '{error_asset.get_uri()}'. Utilisez 'read_asset_slice' si besoin)."
                else:
                    error_reason_msg = tool_error_reason

            # --- 1. Enregistrement par ID d'étape (step_X) : une clé statut + une clé données.
            # Les alias (base_*, racine, brut) ne sont plus écrits :
            # `_find_var_in_registry` résout toutes les variantes depuis la clé canonique.
            step_bool_id = f"bool_{step.id}"
            step_data_id = f"data_{step.id}"

            bool_entry = {
                # Statut PROVISOIRE : tant que les gates de cible n'ont pas
                # statue, l'etape n'est pas validee. Une etape refusee par la
                # preuve ne doit jamais laisser un `bool_<step>` a true (vecu :
                # bool_step_3-00031 valait true sur une etape echouee).
                "value": "false",
                "description": _("Statut d'exécution de l'étape {} ({})").format(step.id, step.tool_name),
                "source": self.solver.id,
                "timestamp": datetime.now().isoformat()
            }
            self.solver.variable_registry[step_bool_id] = bool_entry

            # --- 1b. Normalisation des charges typées déclarées (contrat `returns`) ---
            # L'hôte étiquette (MIME imposés), nous convertissons en assets typés.
            # Sans déclaration : rien ne change (repli texte). Fail-open total.
            try:
                _tools_mgr = getattr(self.solver.runtime_state, "tools_manager", None)
                _returns = _tools_mgr.get_tool_returns(step.tool_name) if _tools_mgr and hasattr(_tools_mgr, "get_tool_returns") else []
            except Exception:
                _tools_mgr, _returns = None, []
            if _returns and isinstance(actual_data, dict):
                try:
                    from core.discovery.data_asset import extract_typed_payloads
                    _mission_short = re.sub(r'[^a-zA-Z0-9]', '', str(getattr(self.solver, "id", "") or ""))[:8]
                    _clean_tool = re.sub(r'[^a-zA-Z0-9_\-]', '_', step.tool_name)
                    _payloads = extract_typed_payloads(
                        actual_data, _returns,
                        target_prefix=f"m_{_mission_short}_step_{step.id}_{_clean_tool}",
                    )
                    if _payloads and _tools_mgr is not None and hasattr(_tools_mgr, "register_typed_assets"):
                        _session = getattr(self.solver.runtime_state, "session_id", "default_session")
                        _uris = _tools_mgr.register_typed_assets(_payloads, session_id=_session)
                        for _asset in _payloads:
                            _uri = _uris.get(_asset.target_id)
                            if not _uri:
                                continue
                            _declared = ""
                            try:
                                _declared = (_asset.asset_meta.custom_attributes or {}).get("declared_field", "")
                            except Exception:
                                _declared = ""
                            _leaf = re.sub(r'[^a-zA-Z0-9_\-]+', '_', _declared.split(".")[-1]).strip("_") or "media"
                            _var = f"data_{step.id}_{_leaf}"
                            self.solver.variable_registry[_var] = {
                                "value": _uri,
                                "asset": _asset,
                                "type": "asset",
                                "description": _("Image/donnée typée '{}' ({}). Passez '$@_{}' à llm_analyze_data pour analyse visuelle.").format(_leaf, _uri, _var),
                                "source": self.solver.id,
                                "timestamp": datetime.now().isoformat()
                            }
                            Logger.info(f"[Executor] Charge typée '{_leaf}' ({_uri}) exposée en '$@_{_var}'.")
                except Exception as e:
                    Logger.warning(f"[Executor] Normalisation des charges typées impossible ({e}) — repli texte.")

            # --- 1c. Membrane ingress cibles : refs -> noms locaux, updates.
            # Sans contrat `target_contract` : rien n'est appele (inertie).
            _target_contract = None
            _target_registry = None
            try:
                _target_contract = (
                    _tools_mgr.get_target_contract(step.tool_name)
                    if _tools_mgr is not None and hasattr(_tools_mgr, "get_target_contract")
                    else None
                )
                _target_registry = getattr(self.solver.runtime_state, "target_registry", None)
                if _target_contract is not None and _target_registry is not None:
                    from core.target_ingress import (
                        apply_target_updates,
                        project_target_payload,
                    )
                    parsed_result, _target_count = project_target_payload(
                        _target_registry, _target_contract, parsed_result, register=True
                    )
                    parsed_result, _updates_applied = apply_target_updates(
                        _target_registry, parsed_result
                    )
                    actual_data = parsed_result.get("data", None)
            except Exception as e:
                Logger.warning(f"[Executor] Projection des cibles impossible ({e}) - donnees brutes conservees.")

            # Producteur direct (ex: `target`) : publie l'alias de plan dans
            # le registre de variables, comme le font deja les meta-outils
            # `perceive_*`. Sans cette liaison, `$@_alias` reste brut et la
            # membrane egress le refuse. Un echec est fatal pour l'etape :
            # continuer laisserait un alias fantome que `mouse` ne peut pas
            # resoudre.
            _alias = getattr(step, "output_target_name", None)
            _is_meta = step.tool_name in ("perceive_understand", "perceive_action")
            if (
                _alias
                and not _is_meta
                and str(is_success_flag).strip().lower() == "true"
            ):
                _alias = str(_alias).strip()
                if _target_contract is None or _target_registry is None:
                    return False, "", _(
                        "Cible non liée : contrat ou registre de cibles "
                        "indisponible pour '{}'."
                    ).format(_alias)
                try:
                    from core.target_ingress import (
                        bind_target_alias,
                        collect_projected_targets,
                    )
                    from core.target_contract import declared_target_kind
                    _projected_entries = collect_projected_targets(
                        _target_registry, _target_contract, parsed_result
                    )
                    if len(_projected_entries) != 1:
                        return False, "", _(
                            "Cible non liée : le producteur '{}' devait retourner "
                            "exactement une cible exploitable pour '{}' (reçu: {})."
                        ).format(
                            step.tool_name, _alias, len(_projected_entries)
                        )
                    # Gate de preuve : un producteur direct ne rend pas une
                    # cible prouvee par sa seule identite. Quand le runtime
                    # l'active, l'alias n'est lie qu'apres un verdict `match`.
                    if bool(
                        getattr(
                            self.solver.runtime_state,
                            "target_gate_enabled",
                            False,
                        )
                    ):
                        from tools import internal_tools as _IT

                        _gate_question = ""
                        if isinstance(tool_args, dict):
                            _gate_question = str(
                                tool_args.get("target_description")
                                or tool_args.get("question")
                                or ""
                            )
                        _gate_question = _gate_question or str(
                            getattr(step, "description", "") or ""
                        )
                        _gate_entry, _gate_err = await _IT._gate_produced_target(
                            self.solver.runtime_state,
                            entry=_projected_entries[0],
                            question=_gate_question,
                            contract=_target_contract,
                            payload=parsed_result,
                            media_assets=None,
                            disclosure=getattr(_target_contract, "disclosure", None),
                            source=str(step.tool_name or ""),
                        )
                        if _gate_err:
                            if node is not None:
                                try:
                                    _gate_code = _error_code_of(_gate_err)
                                except Exception:
                                    _gate_code = ""
                                if _gate_code:
                                    node.error_code = _gate_code
                            return False, "", str(
                                _gate_err.get("message")
                                or _gate_err.get("error_reason")
                                or ""
                            )
                    _bind_err = bind_target_alias(
                        _target_registry,
                        self.solver.variable_registry,
                        _alias,
                        _projected_entries[0],
                        target_kind=declared_target_kind(_target_contract, tool_args),
                        attempt_no=getattr(
                            getattr(self.solver, "current_attempt", None),
                            "attempt_number",
                            None,
                        ),
                    )
                except Exception as e:
                    return False, "", _(
                        "Cible non liée : liaison de '{}' impossible ({})."
                    ).format(_alias, e)
                if _bind_err:
                    return False, "", _bind_err

            # --- 1e. Le statut n'est publie qu'APRES tous les gates.
            # Tout retour d'echec ci-dessus laisse donc `bool_<step>` a false :
            # un refus de preuve ne peut plus se lire comme un succes.
            bool_entry["value"] = is_success_flag
            self.solver.variable_registry[step_bool_id] = bool_entry

            # --- 2. Description de données : dire ce qu'EST la donnée (pas d'où elle vient).
            if actual_data is not None:
                data_description = (
                    step.output_variable_desc or _("Résultat de '{desc}' via {tool}").format(
                        desc=step.description, tool=step.tool_name)
                ) + _(" (statut: {})").format(is_success_flag)
            else:
                data_description = _("Aucune donnée retournée par {} (statut: {})").format(
                    step.tool_name, is_success_flag
                )

            target_data_var_names = [step_data_id]

            if step.output_variable_name:
                clean_out_name = re.sub(r'^(bool_|data_)+', '', step.output_variable_name).strip() or f"out_{step.id}"
                out_bool_name = f"bool_{clean_out_name}"
                out_data_name = f"data_{clean_out_name}"

                # 1. Enregistrer le statut d'exécution booléen sous bool_
                self.solver.variable_registry[out_bool_name] = {
                    "value": is_success_flag,
                    "description": step.output_variable_desc or _("Statut de '{desc}' ({tool})").format(
                        desc=step.description, tool=step.tool_name),
                    "source": self.solver.id,
                    "timestamp": datetime.now().isoformat()
                }

                # 2. Les données seront injectées sous data_ normalisé
                if out_data_name not in target_data_var_names:
                    target_data_var_names.append(out_data_name)

            # Seuil de volumétrie pour encapsulation en DataAsset (~3000 chars)
            INLINE_LIMIT = ASSET_INLINE_LIMIT
            data_str_len = len(str(actual_data)) if actual_data is not None else 0

            if actual_data is not None and data_str_len > INLINE_LIMIT:
                session_id = getattr(self.solver.runtime_state, "session_id", "default_session")
                
                if isinstance(actual_data, (dict, list)):
                    asset_raw_output = json.dumps(actual_data, ensure_ascii=False)
                else:
                    asset_raw_output = str(actual_data)

                tool_asset = ToolOutputDataAsset.create(
                    step_id=step.id,
                    tool_name=step.tool_name,
                    raw_output=asset_raw_output,
                    session_id=session_id,
                    custom_attrs={
                        "mission_id": self.solver.id,
                        "variable_name": step_data_id,
                        "status": is_success_flag
                    }
                )
                # Enregistrer dans l'AssetRegistry de session si disponible
                if hasattr(self.solver.runtime_state, "discovery_engine") and self.solver.runtime_state.discovery_engine:
                    explorer = self.solver.runtime_state.discovery_engine.get_explorer("files")
                    if explorer and hasattr(explorer, "registry") and explorer.registry:
                        explorer.registry.register_asset(tool_asset, scheme="outputs")

                asset_entry = {
                    "value": tool_asset.get_uri(),
                    "asset": tool_asset,
                    "type": "asset",
                    "description": data_description + _(" [Encapsulé en DataAsset : {} caractères]").format(data_str_len),
                    "source": self.solver.id,
                    "timestamp": datetime.now().isoformat()
                }
                self._tag_attempt(asset_entry)
                for vname in target_data_var_names:
                    self.solver.variable_registry[vname] = asset_entry
                self._note_perception_output(step, target_data_var_names)
                Logger.info(f"[Executor] 📦 Donnée de l'outil '{step.tool_name}' ({data_str_len} car.) encapsulée dans '{tool_asset.get_uri()}' (variables: {target_data_var_names}).")
            else:
                data_entry = {
                    "value": actual_data,
                    "description": data_description,
                    "source": self.solver.id,
                    "timestamp": datetime.now().isoformat()
                }
                self._tag_attempt(data_entry)
                for vname in target_data_var_names:
                    self.solver.variable_registry[vname] = data_entry
                self._note_perception_output(step, target_data_var_names)

            if step.is_crucial:
                crucial_target = step.output_variable_name or step_bool_id
                self._propagate_crucial_variable(crucial_target)

            if node:
                node.raw_success_flag = is_success_flag
                node.raw_tool_success = (is_success_flag == "true")
                node.result = parsed_result
                if "failure_bundle" in parsed_result:
                    node.failure_bundle = parsed_result.get("failure_bundle")
                if "breakout_report" in parsed_result:
                    node.breakout_report = parsed_result.get("breakout_report")
                if "executed_steps" in parsed_result:
                    node.executed_steps = parsed_result.get("executed_steps")
                    node.metadata["executed_steps"] = parsed_result.get("executed_steps")

            # Sauvegarde des données de diagnostic Skill dans le variable_registry
            if parsed_result.get("breakout_report"):
                bo_rep = parsed_result.get("breakout_report")
                self.solver.variable_registry[f"breakout_{step.id}"] = {
                    "value": bo_rep if isinstance(bo_rep, (dict, list, str, int, float, bool)) else (bo_rep.to_dict() if hasattr(bo_rep, "to_dict") else str(bo_rep)),
                    "description": _("Rapport de rupture (Breakout) du skill {}").format(step.tool_name),
                    "source": self.solver.id,
                    "timestamp": datetime.now().isoformat()
                }
            if parsed_result.get("passed_checkpoints"):
                self.solver.variable_registry[f"checkpoints_{step.id}"] = {
                    "value": parsed_result.get("passed_checkpoints"),
                    "description": _("Checkpoints validés par {}").format(step.tool_name),
                    "source": self.solver.id,
                    "timestamp": datetime.now().isoformat()
                }

            # --- Arbitrage changement-monde (P2) : l'hôte dit "rien changé".
            # Borné à 1 arbitrage par step. L'arbitre tranche, la convergence
            # voit les DEUX faits ordonnés (hôte puis arbitre).
            if (is_success_flag != "true"
                    and getattr(step, "should_world_state_change_after_action", None) is True
                    and "no_world_change_detected" in str(tool_error_reason or error_reason_msg or "").lower()):
                _arb = await self._arbitrate_no_change(step)
                if _arb is not None:
                    _arbi_yes, _arbi_text = _arb
                    if _arbi_yes:
                        if node:
                            node.raw_success_flag = "true"
                            node.raw_tool_success = True
                        return True, (
                            _("Faux négatif hôte : aucun changement signalé mais arbitre OK ({})").format(_arbi_text[:300])
                        ), error_reason_msg
                    error_reason_msg = (
                        f"{error_reason_msg or tool_error_reason} "
                        + _("Arbitre : {}").format(_arbi_text[:300])
                    ).strip()

            formatted_output = self._format_tool_output(
                is_success_flag, actual_data, tool_error_reason or error_reason_msg
            )

            return True, formatted_output, error_reason_msg

        except json.JSONDecodeError:
            Logger.warning(
                f"[Executor] Échec de parsing JSON pour l'outil {step.tool_name}. "
                f"Longueur reçue : {len(hardware_result_str or '')} caractères."
            )
            return False, "", "Le retour de l'outil C++ ne respecte pas le format JSON strict."

    # =====================================================
    # ARBITRAGE CHANGEMENT-MONDE (P2, borné : 1 par step)
    # =====================================================

    async def _trace_action_effect(
        self, step, execution_output: Any, supplemental_data: Any = None
    ) -> None:
        """Trace honnete de l'effet quand `await_change` a ete demande.

        Aucun validateur semantique par etape : on lit les `changing_effects`
        DECLARES par le contrat. L'effet n'est `effect_observed` que si TOUS
        les effets declares sont presents dans la sortie ; sinon
        `effect_unverified` avec la liste `missing`. Jamais bloquant : le futur
        system1 suivra la convergence en continu.
        """
        try:
            args = getattr(step, "get_parsed_args", None) or {}
            if not isinstance(args, dict) or "await_change" not in args:
                return
            if args.get("await_change") in (False, None):
                return
            tool_name = str(getattr(step, "tool_name", "") or "")
            tm = getattr(self.solver.runtime_state, "tools_manager", None)
            effects: List[str] = []
            if tm is not None and hasattr(tm, "get_tool_changing_effects"):
                effects = list(tm.get_tool_changing_effects(tool_name) or [])
            # Recherche textuelle bornee : on n'encode pas deux fois un gros
            # output (image base64) juste pour y chercher un signal declare.
            chunks = []
            for value in (execution_output, supplemental_data):
                if value is None:
                    continue
                chunks.append(
                    value if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, default=str)
                )
            payload = " ".join(chunks).lower()
            observed = [e for e in effects if str(e).lower() in payload]
            missing = [e for e in effects if e not in observed]
            # Strict : un effet partiellement observe n'est pas un effet
            # observe. On publie ce qui manque au lieu de le taire.
            state = (
                "effect_observed"
                if effects and not missing
                else "effect_unverified"
            )
            Logger.event(
                state,
                step_id=getattr(step, "id", None),
                tool=tool_name,
                declared=effects[:12],
                observed=observed[:12],
                missing=missing[:12],
            )
        except Exception:
            return

    async def _arbitrate_no_change(self, step) -> Optional[Tuple[bool, str]]:
        """Arbitre orienté après `no_world_change_detected`.

        Source : `verify_with` du step > convention `get_world_state` >
        rien (None = pas d'arbitrage, échec honnête). Retourne
        (verdict_bool, texte) ou None. Jamais d'exception.
        """
        try:
            from core.alignment import WORLD_STATE_TOOL
            from tools.internal_tools import perceive_understand
            source = (getattr(step, "verify_with", None) or "").strip()
            if not source:
                tm = getattr(self.solver.runtime_state, "tools_manager", None)
                known = set(tm.known_tool_names()) if tm is not None and hasattr(tm, "known_tool_names") else set()
                if WORLD_STATE_TOOL in known:
                    source = WORLD_STATE_TOOL
            if not source:
                return None
            question = (
                f"On vient d'exécuter '{step.description}'. "
                f"Rien ne semble s'être produit. Est-ce que tout va bien ? Réponds yes or no."
            )
            out = await perceive_understand(
                {"question": question, "source_tool": source,
                 "source_args": {}, "format_response": "yes or no"},
                self.solver.runtime_state,
            )
            if not isinstance(out, dict):
                return None
            if not out.get("result", False):
                return None
            answer = str(out.get("data") or "").strip().lower()
            if answer.startswith("yes") or answer in ("oui", "ok", "true"):
                return True, str(out.get("data") or "")
            if answer.startswith("no") or answer in ("non", "false"):
                return False, str(out.get("data") or "")
            return None
        except Exception as e:
            Logger.debug(f"[Executor] Arbitrage impossible ({e}).")
            return None

    # =====================================================
    # CONVERGENCE ET VALIDATION
    # =====================================================

    async def _check_convergence(self, step: PlanStep, actual_result: str, supplemental_data: Optional[str] = None, node: Optional[ExecutionNode] = None, action_success: Optional[bool] = None) -> ConvergenceDecision:
        decision = await self._check_convergence_inner(step, actual_result, supplemental_data, node=node, action_success=action_success)
        if not decision.is_convergent:
            await self._emit_convergence_check("fail", decision.reason, step_id=getattr(step, "id", None))
        return decision

    async def _credit_abstract_child(self, child_solver, is_success: bool) -> None:
        """A4a : le crédit skill d'une sous-tâche revient au PARENT, après SA
        ConvergenceDecision sur l'abstract_task — jamais au sous-solver lui-même
        (qui pouvait se déclarer succès localement). Best-effort, jamais bloquant.
        `child_solver` est None pour les étapes non-abstract_task."""
        if child_solver is None:
            return
        try:
            await child_solver._handle_skill_lifecycle_post_execution(is_success=is_success)
        except Exception as e:
            Logger.warning(f"[Executor] Crédit skill sous-tâche impossible : {e}")

    async def _check_convergence_inner(self, step: PlanStep, actual_result: str, supplemental_data: Optional[str] = None, node: Optional[ExecutionNode] = None, action_success: Optional[bool] = None) -> ConvergenceDecision:
        # `expected_result` absent/null vaut "true" pour un tool_call (rigide).
        # Aucun bypass « vide = accepté » : un outil qui échoue sans critère
        # explicite reste un échec. L'abstract_task garde son critère sémantique.
        if step.type == StepType.DIRECT_ANSWER:
            return ConvergenceDecision(is_convergent=True, reason=_("Les réponses directes sont toujours acceptées."))

        if step.type == StepType.TOOL_CALL:
            Logger.info(f"[Executor] [Analyse Rigide] Évaluation déterministe pour l'outil '{step.tool_name}'...")
            raw_flag = getattr(node, "raw_success_flag", None) if node else None
            expected = (step.expected_result or "true")
            # Le code fermé de l'échec est lu sur le MÊME nœud que le drapeau :
            # un refus de ciblage porte sa preuve dans le code, pas dans le texte.
            error_code = _failure_error_code(node) if node else ""
            is_valid, rigid_reason = self._verify_rigid_outcome(
                expected,
                actual_result,
                supplemental_data,
                raw_success_flag=raw_flag,
                error_code=error_code,
                tool_name=getattr(step, "tool_name", "") or "",
            )
            return ConvergenceDecision(is_convergent=is_valid, reason=rigid_reason)

        # Tâche abstraite dont l'action a échoué : refus déterministe, pas
        # d'appel LLM (le statut structuré fait foi, pas le texte).
        if action_success is False:
            Logger.info(f"[Executor] [Convergence] Sous-tâche [{step.id}] en échec : refus sans appel LLM.")
            return ConvergenceDecision(
                is_convergent=False,
                reason=_("Sous-tâche en échec (statut d'exécution) : convergence refusée sans analyse."),
            )
        Logger.info(f"[Executor] [Analyse Sémantique] Invocation du LLM pour l'étape abstraite [{step.id}]...")
        structured_status = "OK" if action_success is True else None
        return await self._evaluate_semantic_convergence(step, actual_result, tool_status=structured_status)

    # Outils dont la sortie est une DONNÉE ou une ANALYSE libre : une
    # conclusion négative y est un résultat valide, jamais un « élément
    # absent ». Le contrôle d'absence ne doit pas s'y appliquer.
    _ABSENCE_EXEMPT_TOOLS = frozenset({
        "llm_analyze_data",
        "llm_analyze_multi_data",
        "tool_manager",
        "analyze_data",
        "load_literal_data",
        "extract_json_value",
        "execute_skill",
        "direct_answer",
    })

    # On ne scanne pas un rapport entier : un constat d'absence pertinent
    # est en tête de sortie (« Aucun filtre visible »). Au-delà de cette
    # fenêtre, un « aucun élément » peut être une phrase de conclusion.
    _ABSENCE_VERDICT_WINDOW = 1200

    _ABSENCE_MARKERS = (
        "aucun filtre",
        "aucune lunette",
        "aucun élément",
        "aucun element",
        "n'est visible",
        "ne sont visibles",
        "pas visible",
        "pas visibles",
        "introuvable",
        "non présent",
        "non present",
        "n'est donc pas présent",
        "aucune recherche",
        "not visible",
        "not present",
        "not found",
        "no filter",
        "no sunglasses",
        "no products",
        "no results",
        "no element",
        "nothing visible",
        "nothing found",
    )

    def _absence_marker(self, text: Optional[str]) -> Optional[Tuple[str, int, str]]:
        """Retourne (marqueur, offset, extrait) du premier constat d'absence.

        Cas Amazon 0101 : l'outil rendait result=true avec
        "Aucun filtre visible" ou "Aucune lunette visible".
        Le rigide validait à tort. On refuse si le texte dit
        clairement que l'élément cherché est absent.
        Volontairement strict : on ne vise que la perception /
        recherche d'éléments, pas les comptages (0 erreur = succès).
        La recherche est bornée au début de la sortie : une conclusion
        négative en fin de rapport ne doit pas passer pour un élément
        manquant (mission 18f05528, 01/12/2026).
        """
        if not text:
            return None
        snippet = text.strip()
        window = snippet[: self._ABSENCE_VERDICT_WINDOW]
        low = window.lower()
        for marker in self._ABSENCE_MARKERS:
            idx = low.find(marker)
            if idx >= 0:
                start = max(0, idx - 40)
                end = min(len(window), idx + len(marker) + 40)
                excerpt = window[start:end].replace("\n", " ").strip()
                return marker, idx, excerpt
        return None

    def _text_reports_absence(self, text: Optional[str]) -> bool:
        """Vrai si le texte porte un constat d'absence explicite.

        Attention : ce n'est PAS un verdict métier. L'appelant doit d'abord
        vérifier `_absence_scope_allows(tool_name)` ; sinon une conclusion
        négative d'analyse (« aucun élément ne permet de relier A à B ») est
        lue à tort comme un échec.
        """
        return self._absence_marker(text) is not None

    def _absence_scope_allows(self, tool_name: Any) -> bool:
        """Le contrôle d'absence s'applique-t-il à la sortie de cet outil ?

        Il vise les outils de perception / recherche d'éléments. Les outils
        d'analyse, d'injection littérale et d'action produisent une donnée
        ou un effet, pas un verdict de présence : on ne les scanne jamais.
        """
        name = str(tool_name or "").strip()
        if not name:
            return True
        if name in self._ABSENCE_EXEMPT_TOOLS:
            return False
        try:
            tm = getattr(self.solver.runtime_state, "tools_manager", None)
            if tm is not None and hasattr(tm, "get_tool_kind"):
                kind = str(tm.get_tool_kind(name)).strip().lower()
                if kind == "action":
                    return False
        except Exception:
            pass
        return True

    @staticmethod
    def _format_tool_output(is_success_flag: str, actual_data: Any, error_reason: Optional[str]) -> str:
        """Sortie textuelle d'un outil, y compris en échec.

        Un résultat négatif qui porte une DONNÉE (ex : perception « non. On
        voit… ») garde cette donnée : c'est elle que le plan peut brancher et
        que la trace doit montrer. « Erreur : … » est réservé aux échecs sans
        donnée (vrai échec d'infrastructure).
        """
        if actual_data is not None and str(actual_data).strip():
            safe_data = redact_binary_payloads(actual_data)
            if isinstance(safe_data, (dict, list)):
                return json.dumps(safe_data, ensure_ascii=False, indent=2)
            return str(safe_data)
        if is_success_flag == "true":
            return "true"
        return _("Erreur : {}").format(
            error_reason or _("Échec de l'outil ({})").format(is_success_flag)
        )

    def _verify_rigid_outcome(
        self,
        expected: str,
        actual: str,
        supplemental_data: Optional[str] = None,
        raw_success_flag: Optional[str] = None,
        error_code: str = "",
        tool_name: str = "",
    ) -> Tuple[bool, str]:
        expected_clean = (expected or "").strip().lower()

        if expected_clean == "any":
            # "any" = le plan ne juge pas la VALEUR, il branche dessus.
            # Un result=false est une valeur négative légitime (ex : perception
            # qui répond « non »), pas un échec de plan. Les vrais échecs
            # d'infrastructure (args invalides, JSON, exception) avortent AVANT
            # la convergence et ne passent donc jamais par ici.
            #
            # Exception : un refus de CIBLAGE (code de la famille fermée) n'est
            # pas une valeur à brancher. Le producteur n'a rien produit, donc
            # la donnée que l'étape suivante attend n'existe pas : accepter
            # reviendrait à compter un succès matériel vide et à laisser le
            # consommateur casser plus loin (mission Paint 01/12/2026).
            if (
                is_alignment_failure_code(error_code)
                and raw_success_flag is not None
                and str(raw_success_flag).strip().lower() == "false"
            ):
                return False, _(
                    "Rejet matériel : l'outil a refusé le ciblage ({}). "
                    "'any' accepte une valeur, jamais l'absence de valeur produite."
                ).format(str(error_code).strip().upper())
            actual_clean = (actual or "").strip().lower()
            # Un `any` accepte une VALEUR (même négative), jamais un ÉCHEC de
            # production. Un outil qui renvoie result=false SANS donnée produit
            # une sortie d'erreur ("Erreur : ...") : il n'y a rien à brancher.
            # Sans ce garde-fou, un producteur en échec restait « validé » et
            # l'étape aval consommait une variable jamais produite (mission
            # CondiFlow 01/12/2026 : `llm_analyze_multi_data` ->
            # « Variable(s) introuvable(s) : data_desc_lll » absorbé par `any`,
            # puis `$@_data_desc_lll` non résolu dans la réponse finale).
            if (
                str(raw_success_flag or "").strip().lower() == "false"
                and (actual_clean.startswith("erreur") or actual_clean.startswith("error"))
            ):
                return False, _(
                    "Rejet matériel : l'outil a échoué sans produire de valeur "
                    "(sortie d'erreur). 'any' accepte une valeur, jamais un "
                    "échec de production."
                )
            if raw_success_flag is not None and str(raw_success_flag).strip():
                return True, _("Convergence acceptée : 'any' accepte la valeur retournée (statut outil : {}).").format(
                    str(raw_success_flag).strip().lower()
                )
            if actual_clean.startswith("erreur") or actual_clean.startswith("error"):
                return False, _("Rejet matériel : L'outil a renvoyé une erreur non structurée, même si le plan acceptait toute valeur ('any').")
            return True, _("Convergence acceptée : Le plan accepte toute valeur de retour pour traitement conditionnel ultérieur.")

        if expected_clean not in ["true", "false"]:
            return False, _("Défaut de planification : expected_result doit valoir 'true', 'false' ou 'any', mais vaut '{}'.").format(expected)

        if raw_success_flag:
            flag_clean = raw_success_flag.strip().lower()
            if flag_clean in ["true", "false"]:
                if expected_clean == flag_clean:
                    if expected_clean == "true" and self._absence_scope_allows(tool_name):
                        probe = actual if (actual or "").strip() else (supplemental_data or "")
                        match = self._absence_marker(probe)
                        if match:
                            marker, offset, excerpt = match
                            reason = _(
                                "Absence détectée : l'outil dit 'true' mais le texte dit que "
                                "l'élément est absent (marqueur '{}', offset {}, extrait : « {} »)."
                            ).format(marker, offset, excerpt)
                            return False, reason
                    return True, _("Validation stricte réussie.")
                else:
                    reason = _("Rejet matériel : L'outil a renvoyé le statut '{}', mais le plan exigeait expressément '{}'.").format(flag_clean, expected_clean)
                    if supplemental_data:
                        reason += f" Raison de l'outil : {supplemental_data}"
                    return False, reason

        actual_clean = actual.strip().lower()
        if expected_clean == "true" and self._absence_scope_allows(tool_name):
            probe = actual if (actual or "").strip() else (supplemental_data or "")
            match = self._absence_marker(probe)
            if match:
                marker, offset, excerpt = match
                reason = _(
                    "Absence détectée : le texte dit que l'élément est absent "
                    "(marqueur '{}', offset {}, extrait : « {} »)."
                ).format(marker, offset, excerpt)
                return False, reason
        if expected_clean == actual_clean or (expected_clean == "true" and not actual_clean.startswith("erreur") and not actual_clean.startswith("error")):
            return True, _("Validation stricte réussie.")

        reason = _("Rejet matériel : L'outil a renvoyé '{}', mais le plan exigeait expressément '{}'.").format(actual_clean, expected_clean)
        if supplemental_data:
            reason += f" Raison de l'outil : {supplemental_data}"

        return False, reason

    async def _emit_convergence_check(self, verdict: str, detail: str, step_id: Optional[str] = None) -> None:
        """Event `convergence.check` pour le front hôte (basse fréquence :
        échecs en cours ici, verdict mission côté solver). Journal + paquet
        transport (EventBus) : le front ne lit que les paquets. Jamais bloquant."""
        try:
            rs = getattr(self.solver, "runtime_state", None)
            mission_id = rs.execution_context.get("mission_id") if rs is not None else None
            fields: Dict[str, Any] = {
                "verdict": verdict,
                "detail": str(detail or "")[:300],
                "full": str(detail or ""),
            }
            if mission_id:
                fields["mission_id"] = mission_id
            if step_id:
                fields["step_id"] = step_id
            Logger.event("convergence.check", **fields)
            try:
                await self.solver.propagate_event("convergence.check", dict(fields))
            except Exception:
                pass
        except Exception:
            pass

    @staticmethod
    def _strip_tool_prefix(text: str) -> str:
        """Retire les préfixes `[TOOLS OK]` / `[TOOLS FAILED]` empilés en tête
        du texte soumis au juge (le statut reste fourni séparément,
        traçabilité gardée)."""
        stripped = str(text or "")
        changed = True
        while changed:
            changed = False
            for prefix in ("[TOOLS FAILED]", "[TOOLS OK]"):
                if stripped.startswith(prefix):
                    stripped = stripped[len(prefix):].lstrip()
                    changed = True
                    break
        return stripped

    async def _evaluate_semantic_convergence(self, step: PlanStep, actual_result: str, tool_status: Optional[str] = None) -> ConvergenceDecision:
        mission_id = None
        if hasattr(self.solver, 'runtime_state') and self.solver.runtime_state:
            mission_id = self.solver.runtime_state.execution_context.get("mission_id")

        loader = get_prompt_loader()
        text = str(actual_result or "")
        if tool_status is None:
            # Repli historique : statut deviné du préfixe (appelants sans
            # statut structuré). Le prompt reçoit quand même le texte dépouillé.
            if "[TOOLS FAILED]" in text:
                tool_status = "FAILED"
            elif "[TOOLS OK]" in text:
                tool_status = "OK"
            else:
                tool_status = "UNKNOWN"
        clean_text = self._strip_tool_prefix(text)
        try:
            from core.alignment import fetch_world_state_snapshot
            _conv_snapshot = await fetch_world_state_snapshot(
                self.solver.runtime_state)
        except Exception:
            _conv_snapshot = ""
        # Avertissements non bloquants : perception + doutes de ciblage.
        # Avant, l'etape ne les recevait pas du tout (seule la convergence
        # finale les lisait) : un doute de cible restait invisible ici.
        _world_warns = []
        try:
            _runtime = self.solver.runtime_state
            _solver_id = getattr(self.solver, "id", None)
            for _attr in (
                "perception_warnings_by_solver",
                "target_warnings_by_solver",
            ):
                _store = getattr(_runtime, _attr, None)
                if isinstance(_store, dict):
                    for _w in (_store.get(_solver_id, None) or []):
                        _text = str(_w).strip()
                        if _text and _text not in _world_warns:
                            _world_warns.append(_text)
        except Exception:
            _world_warns = []
        world_warnings = "\n".join(
            f"[AVERTISSEMENT] {w}" for w in _world_warns[:5]
        )
        expected_warnings = ""
        try:
            _exp_store = getattr(
                self.solver.runtime_state, "expected_warnings_by_solver", None
            )
            if isinstance(_exp_store, dict):
                _exp = [
                    str(w).strip()
                    for w in (
                        _exp_store.get(
                            getattr(self.solver, "id", None), None
                        ) or []
                    )
                    if str(w).strip()
                ]
            else:
                _exp = []
            expected_warnings = "\n".join(f"- {w}" for w in _exp[:5])
        except Exception:
            expected_warnings = ""
        prompt = loader.load(
            "convergence.md",
            lang=self.solver.runtime_state.language,
            step_description=step.description,
            expected_result=step.expected_result,
            actual_result=clean_text,
            tool_status=tool_status,
            world_snapshot=_conv_snapshot,
            world_warnings=world_warnings,
            expected_warnings=expected_warnings,
        )
        # Juge isolé : clone dédié, PD restreinte (registre + monde). Le juge
        # peut re-percevoir en cas de doute, sans le bruit des autres axes.
        conv_llm = self.solver.llm
        try:
            conv_llm = self.solver.llm.clone(role_name="convergence")
            engine = getattr(self.solver.runtime_state, "discovery_engine", None)
            if engine is not None:
                conv_llm.enable_discovery(engine, self.solver, allowed_data_types={"world", "registry"})
                conv_llm.set_data_context(getattr(self.solver, "variable_registry", None))
        except Exception as e:
            Logger.warning(f"[Executor] Clone convergence impossible ({e}) — LLM du solver.")
            conv_llm = self.solver.llm
        try:
            return await conv_llm.generate_structured(
                prompt=prompt,
                schema=ConvergenceDecision,
                tag="ConvergenceDecision",
                mission_id=mission_id,
                with_discovery=True
            )
        except Exception as e:
            Logger.error(f"[Executor] 🔥 Panne de l'infrastructure de validation sémantique à l'étape [{step.id}] : {str(e)}")
            raise e

    # =====================================================
    # UTILITAIRES (JSON, conditions, etc.)
    # =====================================================

    def _safe_json_loads(self, json_str: str) -> dict:
        """Parse des args d'étape, désormais délégué au parseur tolérant
        partagé (P-B, GO 03/11 : fences, traîne bénigne, échappements
        invalides — ex-portage local conservé via `parse_tool_args_json`)."""
        try:
            from core.plan_models import parse_tool_args_json
            parsed = parse_tool_args_json(json_str)
        except Exception:
            parsed = None
        if parsed is None:
            raise json.JSONDecodeError(
                _("Arguments d'étape illisibles même après parseur tolérant"),
                json_str if isinstance(json_str, str) else str(json_str),
                0,
            )
        return parsed

    @staticmethod
    def _split_quoted_segments(expr: str) -> List[Tuple[bool, str]]:
        """Découpe `expr` en segments (est_dans_guillemets, texte).

        Nécessaire pour ne normaliser que le CODE de la condition : un `!`,
        un `&&` ou le mot `true` à l'intérieur d'une chaîne de données ne
        doivent jamais être réécrits. Les échappements (`\\'`, `\\"`) sont
        respectés.
        """
        segments: List[Tuple[bool, str]] = []
        buf: List[str] = []
        i = 0
        n = len(expr)
        while i < n:
            char = expr[i]
            if char in ("'", '"'):
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                quote = char
                quoted = [char]
                i += 1
                while i < n:
                    ch = expr[i]
                    quoted.append(ch)
                    if ch == "\\" and i + 1 < n:
                        quoted.append(expr[i + 1])
                        i += 2
                        continue
                    i += 1
                    if ch == quote:
                        break
                segments.append((True, "".join(quoted)))
                continue
            buf.append(char)
            i += 1
        if buf:
            segments.append((False, "".join(buf)))
        return segments

    @staticmethod
    def _normalize_unquoted_condition(code: str) -> str:
        import re
        code = code.replace('!=', '___NEQ___')
        code = code.replace('&&', ' and ')
        code = code.replace('||', ' or ')
        code = code.replace('!', ' not ')
        code = re.sub(r'\bAND\b', ' and ', code, flags=re.IGNORECASE)
        code = re.sub(r'\bOR\b', ' or ', code, flags=re.IGNORECASE)
        code = re.sub(r'\bNOT\b', ' not ', code, flags=re.IGNORECASE)
        code = re.sub(r'\btrue\b', 'True', code, flags=re.IGNORECASE)
        code = re.sub(r'\bfalse\b', 'False', code, flags=re.IGNORECASE)
        code = code.replace('___NEQ___', '!=')
        return code

    def _normalize_condition(self, expr: str) -> str:
        """Normalise les opérateurs de condition SANS toucher aux littéraux.

        Les valeurs interpolées sont désormais des chaînes Python (voir
        `_condition_literal`) : réécrire `!`, `AND` ou `true` à l'intérieur
        d'un guillemet corromprait la donnée comparée.
        """
        return "".join(
            text if is_quoted else self._normalize_unquoted_condition(text)
            for is_quoted, text in self._split_quoted_segments(expr)
        )

    def _build_failure_trace(self, executed_steps_trace: List[str], current_step: PlanStep, failure_type: str, details: str, observation: Any = None) -> str:
        trace_lines = []
        trace_lines.append("=== RAPPORT D’ÉCHEC POUR RE-PLANIFICATION ===")

        if executed_steps_trace:
            trace_lines.append("✅ ÉTAPES RÉUSSIES AVANT L’ÉCHEC :")
            trace_lines.extend(executed_steps_trace)
        else:
            trace_lines.append("❌ Aucune étape n’a été validée avant l’échec.")

        trace_lines.append("")
        trace_lines.append("💥 ÉTAPE DE RUPTURE :")
        trace_lines.append(f"- ID : {current_step.id}")
        trace_lines.append(f"- Action : {current_step.description}")
        if current_step.type == StepType.TOOL_CALL:
            trace_lines.append(f"- Outil : {current_step.tool_name}")
            trace_lines.append(f"- Arguments : {current_step.tool_args_json}")
        trace_lines.append(f"- Résultat attendu : {current_step.expected_result}")
        trace_lines.append(f"- Nature de l’échec : {failure_type}")
        trace_lines.append(f"- Détail technique : {details}")

        perception = self._format_failure_observation(observation)
        if perception:
            trace_lines.append("")
            trace_lines.append("👁️ CE QUE LA PERCEPTION A RÉELLEMENT VU :")
            trace_lines.extend(perception)

        trace_lines.append("")
        trace_lines.append("============================================")
        return "\n".join(trace_lines)

    @staticmethod
    def _bounded_text(value: Any, limit: int = 400) -> str:
        try:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        except Exception:
            text = str(value)
        text = " ".join(str(text).split())
        if len(text) > limit:
            text = text[: limit - 1] + "…"
        return text

    def _format_failure_observation(self, observation: Any) -> List[str]:
        """Rend exploitable ce que la perception a vu, sans noyer le prompt.

        Le payload complet existe déjà (`observed`/`gap`/`suggested_targets`
        sont retournés par `perceive_understand`), mais l'ancien rapport
        d'échec ne transmettait que `details` (une phrase courte). Le planner
        devait alors reconstituer l'état du monde — mission YouTube, où la
        description « résultats non encore chargés » n'a jamais atteint le
        prompt de replan.
        """
        if observation is None:
            return []
        if isinstance(observation, str):
            text = self._bounded_text(observation)
            return [f"- Observation : {text}"] if text else []
        if not isinstance(observation, dict):
            return []
        lines: List[str] = []
        seen: set = set()
        for key, label in (
            ("data", "Vu"),
            ("observed", "Observé"),
            ("gap", "Écart"),
            ("suggested_targets", "Candidats suggérés"),
        ):
            value = observation.get(key)
            if value in (None, "", [], {}):
                continue
            text = self._bounded_text(value)
            if not text or text in seen:
                continue
            seen.add(text)
            lines.append(f"- {label} : {text}")
        return lines

    def _evaluate_condition(self, condition_raw: str) -> bool:
        import ast
        import operator
        import re

        interpolated = self._interpolate_text(condition_raw, for_json=False, for_condition=True)

        if "__UNKNOWN_VAR_" in interpolated:
            Logger.debug(f"[Executor] Condition contient une variable inconnue, évaluée à False : {condition_raw}")
            return False

        interpolated = interpolated.replace(_("[Action ignorée]"), "False")
        interpolated = self._normalize_condition(interpolated)

        Logger.debug(f"[Executor] Évaluation de la condition normalisée : '{interpolated}'")

        operators = {
            ast.Eq: operator.eq, ast.NotEq: operator.ne,
            ast.Lt: operator.lt, ast.LtE: operator.le,
            ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.And: lambda a, b: a and b,
            ast.Or: lambda a, b: a or b,
        }
        try:
            tree = ast.parse(interpolated, mode='eval')

            def eval_node(node):
                if isinstance(node, ast.Constant):
                    return node.value
                elif isinstance(node, ast.Name):
                    if node.id == "__NONSCALAR__":
                        return _NONSCALAR
                    return node.id
                elif isinstance(node, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
                    # Variable non scalaire interpolée (dict/ligne JSON) :
                    # marqueur dédié, pour ne PAS confondre avec une erreur de
                    # syntaxe (BUG-2).
                    return _NONSCALAR
                elif isinstance(node, ast.Compare):
                    left = eval_node(node.left)
                    op_type = type(node.ops[0])
                    right = eval_node(node.comparators[0])
                    if left is _NONSCALAR or right is _NONSCALAR:
                        Logger.warning(
                            f"[Executor] Condition évaluée à False : opérande non "
                            f"scalaire (variable dict/liste) dans '{condition_raw}'."
                        )
                        return False
                    if op_type in operators:
                        if isinstance(left, bool) and isinstance(right, str) and right.lower() in ["true", "false"]:
                            right = right.lower() == "true"
                        elif isinstance(right, bool) and isinstance(left, str) and left.lower() in ["true", "false"]:
                            left = left.lower() == "true"
                        elif (isinstance(left, str) and isinstance(right, str)
                                and op_type in (ast.Eq, ast.NotEq)):
                            # Normalisation texte : un LLM répond "Yes", "yes.", " OUI " —
                            # exiger la casse/ponctuation exacte tuerait les branches
                            # oui/non (et les noms de fenêtres). Comparaison insensible.
                            left = left.strip().casefold().rstrip(".")
                            right = right.strip().casefold().rstrip(".")
                        return operators[op_type](left, right)
                    raise ValueError(_("Opérateur de comparaison non supporté : {}").format(op_type))
                elif isinstance(node, ast.BoolOp):
                    values = [eval_node(v) for v in node.values]
                    # Non scalaire = « insuffisant » = False dans un contexte
                    # booléen (A4b) : une branche non scalaire ne rend jamais
                    # vraie une condition par accident.
                    values = [False if v is _NONSCALAR else v for v in values]
                    op_type = type(node.op)
                    if op_type == ast.And:
                        return all(values)
                    elif op_type == ast.Or:
                        return any(values)
                raise ValueError(_("Expression non autorisée : {}").format(type(node)))

            result = eval_node(tree.body)
            if result is _NONSCALAR:
                Logger.warning(
                    f"[Executor] Condition évaluée à False : résultat non scalaire "
                    f"(variable dict/liste) pour '{condition_raw}'."
                )
                return False
            return bool(result)

        except _ConditionError:
            raise
        except Exception as e:
            # Erreur de syntaxe/typage : la condition elle-même est cassée.
            # Ce n'est PAS un "faux" légitime : l'étape échoue au lieu d'être
            # sautée silencieusement (sinon la mission peut se déclarer
            # convergée sur une erreur de typage).
            raise _ConditionError(
                _("Condition inexploitable '{}' : {}").format(condition_raw, e)
            ) from e

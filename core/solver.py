"""
core/solver.py
==============
Solver – exécute une mission en orchestrant Planner et Executor.
Version avec enregistrement d'un DataProvider pour le registre,
activation explicite de la Progressive Disclosure,
vue normalisée du registre utilisant les types stockés (bool/data),
et intégration du Skill Engine (Auto-Discovery, Auto-Healing).
"""

from typing import Optional, Any, Dict, List, Tuple
import asyncio
import time
import json
import re
from pydantic import ValidationError

from utils.logger import Logger
from core.entity import Entity
from core.constants import (
    Events,
    RETRIEVAL_TOP_K,
    RETRIEVAL_THRESHOLD,
    RETRIEVAL_MAX_RESULTS_INJECTED,
    SOLVER_MAX_DEPTH,
    SOLVER_MAX_EXECUTION_TRIES,
    SOLVER_MAX_PREEXECUTION_FAILURES,
    MAX_DEPTH_EXTENSIONS,
    MAX_INSIGHTS_PER_TARGET,
)
from .supervisor import Supervisor
from .plan_models import FeasibilityDecision, Plan, SolverResult, ExecutionStatus, MissionSignature, CompactedAdvice, normalize_failure_signature, failure_signature_class, is_sterile_streak, is_quota_streak, is_infra_streak, is_nonretryable_contract_failure, is_host_target_contract_refusal, host_refusal_budget_exhausted
from .planner import Planner
from .executor import Executor
from core.llm import Llm
from core.prompt_loader import get_prompt_loader
from core.i18n import _
from core.id_generator import make_step_id, make_plan_id
from core.execution_models import ExecutionTree, PlanAttempt, FailureClass
from providers.base_provider import (
    ProviderQuotaExhaustedError,
    ProviderServiceUnavailableError,
)
from core.retriever import Retriever
from core.signature_extractor import SignatureExtractor
from core.mission_compactor import MissionCompactor
from core.runtime_state import RuntimeState
from memory.mission_profile_store import MissionProfileStore
from memory.mission_store import MissionStore
from core.discovery.providers.registry_provider import SolverRegistryProvider
from core.targets import target_is_live

MAX_DEPTH = SOLVER_MAX_DEPTH
MAX_EXECUTION_TRIES = SOLVER_MAX_EXECUTION_TRIES
MAX_PREEXECUTION_FAILURES = SOLVER_MAX_PREEXECUTION_FAILURES
# Un echec d'alignement/perception sans action materielle ne consomme pas le
# budget d'ACTION. Cette borne separee evite la boucle sterile tout en
# laissant au plan le temps de changer d'ancre ou d'approche.
MAX_ALIGNMENT_FREE_TRIES = 2


def build_mission_convergence_payload(verdict: str, detail: str, full_report: str, mission_id: str) -> Dict[str, Any]:
    """Payload `convergence.check` de fin de mission (pur, testé vite).

    `detail` = 1 phrase (capée 300, jamais de dump) ; `full` = rapport
    réel VERBATIM (présentateur en succès, motif en échec), sans plafond :
    la sortie LLM est déjà bornée en amont (8k tokens), et l'hôte affiche
    en connaissance de cause. Jamais de placeholder ici : un `full` vide
    est un bug d'appelant, pas un défaut toléré.
    """
    return {
        "verdict": verdict,
        "detail": str(detail or "")[:300],
        "full": str(full_report or detail or ""),
        "mission_id": mission_id,
    }


def gap_convergence_refusal(
    gaps: Any,
    perception_proofs: Any,
    perception_tools_available: bool = True,
) -> Optional[str]:
    """Refus déterministe quand des lacunes acceptées ne sont pas prouvées.

    Un plan partiel est accepté sous conditions (`plan_validator`), à charge
    pour la convergence finale de prouver que les lacunes sont couvertes. Le
    juge LLM ne le fait pas de façon fiable (mission `ee848a24` : deux
    lacunes, zéro perception, verdict « Mission accomplie »). Cette porte
    pure tranche avant l'appel LLM :

    - aucune lacune -> None (comportement historique) ;
    - hôte sans outil de perception -> None (porte impossible à satisfaire) ;
    - au moins une preuve de perception NON VIDE -> None (le juge tranche) ;
    - sinon -> raison de refus explicite.

    Retourne la raison du refus, ou None si le juge doit être consulté.
    """
    try:
        clean_gaps = [str(g).strip() for g in (gaps or []) if str(g).strip()]
    except Exception:
        clean_gaps = []
    if not clean_gaps:
        return None
    if not perception_tools_available:
        return None
    try:
        proofs = [str(p).strip() for p in (perception_proofs or []) if str(p).strip()]
    except Exception:
        proofs = []
    if proofs:
        return None
    _shown = "; ".join(clean_gaps[:3])
    return _(
        "Refus déterministe : le plan a été accepté avec des lacunes non "
        "prouvées ({gaps}) et aucune perception n'a été exécutée depuis. "
        "Aucune preuve que le but est atteint."
    ).format(gaps=_shown)


def _update_tool_health(streak: Dict[str, int], attempts: List[Any]) -> List[str]:
    """Santé outils : même outil en échec 3 tentatives DE SUITE = malades.

    Pur (sans LLM) : ne regarde que la DERNIÈRE tentative (vrai consécutif),
    remet à zéro les outils qui n'y ont pas échoué. Retourne la liste triée
    des outils malades (>= 3). Testé vite.

    Les outils d'ALIGNEMENT (`perceive_*`) sont exclus : un `false` de
    perception ne dit rien de la santé de l'outil, il dit que la cible/le
    plan ne correspond pas encore au monde.
    """
    failed_now = set()
    last = attempts[-1] if attempts else None
    if last is not None and getattr(last, "outcome", None) == "failed":
        for node in getattr(last, "nodes", None) or []:
            if getattr(node, "status", None) == "failed" and getattr(node, "tool_name", None):
                tool_name = str(getattr(node, "tool_name"))
                if tool_name in ("perceive_understand", "perceive_action"):
                    continue
                # Seule une panne RÉELLE de l'outil compte. Un refus de
                # contrat, des args invalides, un désalignement ou une
                # divergence ne disent rien de la santé de l'outil.
                origin = str(getattr(node, "failure_origin", "") or "").upper()
                if origin and origin not in ("TOOL_ERROR", "UNKNOWN"):
                    continue
                failed_now.add(tool_name)
    for tool in list(streak.keys()):
        if tool not in failed_now:
            streak[tool] = 0
    for tool in failed_now:
        streak[tool] = streak.get(tool, 0) + 1
    return sorted([t for t, n in streak.items() if n >= 3])


def _perception_stall(fail_history, threshold: int = 3) -> bool:
    """3 échecs d'ALIGNEMENT consécutifs = on relit sans jamais s'aligner.

    Un `false` de perception n'est pas une panne : c'est un désalignement.
    Relire à l'identique ne peut pas le réparer ; il faut changer d'ancre ou
    d'approche. Fonction pure, testable vite.
    """
    try:
        tail = list(fail_history)[-threshold:]
        if len(tail) < threshold:
            return False
        return all(
            failure_signature_class(sig) == "alignment_failure"
            for sig, _material in tail
        )
    except Exception:
        return False


def plan_convergence_warnings(runtime_state: Any, solver_id: Any) -> Tuple[List[str], str]:
    """Sépare lacunes bloquantes et avertissements non bloquants.

    Retourne `(gaps, plan_gaps_text)` :
    - `gaps` ne contient QUE les lacunes partielles acceptées, seules à
      alimenter la porte déterministe `gap_convergence_refusal` ;
    - `plan_gaps_text` joint lacunes + avertissements soft pour le juge
      final (contexte), jamais pour refuser.

    Un avertissement d'ancrage ne doit jamais devenir une lacune : c'est
    exactement la confusion qui faisait refuser des convergences saines.
    """
    def _read(attr: str) -> List[str]:
        try:
            store = getattr(runtime_state, attr, None)
            if isinstance(store, dict):
                return [
                    str(v).strip()
                    for v in (store.get(solver_id, None) or [])
                    if str(v).strip()
                ]
        except Exception:
            pass
        return []

    gaps = _read("plan_warnings_by_solver")
    soft = _read("plan_soft_warnings_by_solver")
    lines = [f"- {g}" for g in gaps[:5]]
    lines += [f"- (avertissement) {w}" for w in soft[:5]]
    return gaps, "\n".join(lines)


def _is_pure_direct_answer_plan(plan) -> bool:
    """Plan 100% reponse directe : RIEN a valider (ni gates, ni juge).

    Que du texte, aucune action : valider reviendrait a punir
    l'honnetete (refus polis rejetes en boucle). Fonction pure.
    """
    steps = list(getattr(plan, "steps", []) or [])
    if not steps:
        return False
    return all(
        getattr(getattr(s, "type", None), "value", getattr(s, "type", None)) == "direct_answer"
        for s in steps
    )



_GENERIC_EXPECTED = {"", "true", "false", "any", "yes", "no", "ok", "success", "succès"}


def _last_real_node(nodes: List[Any]) -> Any:
    """Dernière étape RÉELLE exécutée (action/vérification), hors `direct_answer`.

    Un `direct_answer` ne fait que reformuler la réponse : il ne « prouve » rien
    et ne doit pas servir de critère ni de cible de feedback. Fonction pure.
    """
    for node in reversed(list(nodes or [])):
        if getattr(node, "status", None) != "success":
            continue
        if str(getattr(node, "step_type", "") or "") == "direct_answer":
            continue
        return node
    return None


def _pick_final_criteria(goal: str, nodes: List[Any]) -> tuple:
    """Critère concret pour la convergence finale ROOT (BUG-C point 1).

    On ne redescend PAS sur un `direct_answer` (son `expected_result` ne fait
    que reformuler la réponse/le but -> la convergence s'auto-validerait). On
    prend la dernière étape RÉELLE (action/vérification), en gardant le but
    comme critère si le sien est générique (`true`, `any`, ...). Le but reste
    le repli. Fonction pure.
    """
    desc, exp = goal, goal
    node = _last_real_node(nodes)
    if node is not None:
        nd = str(getattr(node, "description", "") or "").strip()
        ne = str(getattr(node, "expected_result", "") or "").strip()
        if nd:
            desc = nd
        if ne and ne.lower() not in _GENERIC_EXPECTED:
            exp = ne
    return desc, exp



def _pydantic_feedback(raw_error: str) -> str:
    """Message de rejet Pydantic actionnable : troncation = consigne de plan court.

    Fonction pure, testée vite. Le dump brut ne dit jamais quoi faire ;
    un JSON coupé en plein milieu dit toujours la même chose : trop long.
    """
    raw = str(raw_error or "")
    if "EOF while parsing" in raw or "Unterminated string" in raw:
        return _(
            "Votre réponse a été COUPÉE car trop longue : "
            "refaites un plan PLUS COURT (moins d'étapes, descriptions brèves). "
            "Détail technique : {}"
        ).format(raw[:300])
    return f"Erreur de validation Pydantic : {raw}"


def _is_truncation_error(raw_error: str) -> bool:
    """Réponse LLM coupée (budget sortie) ? Compteur de vague (plafond)."""
    raw = str(raw_error or "")
    return "EOF while parsing" in raw or "Unterminated string" in raw


class Solver(Supervisor, Entity):
    """
    Solver – exécute une mission.
    Hérite de Supervisor (pour la validation) et de Entity (pour l'identité et les DataProviders).
    """

    def __init__(
        self,
        solver_id: str,
        goal: str,
        parent: Supervisor,
        provider_manager,
        runtime_state,
        provider_id: str = None,
        model_id: str = None,
        llm: Optional[Llm] = None,
        depth: int = 0,
        context: str = "",
        parent_step_id: str = None,
        mission_store: Optional[MissionStore] = None
    ):
        Supervisor.__init__(self)
        Entity.__init__(
            self,
            name=solver_id,
            role="solver",
            llm=llm,
            parent=parent
        )

        self.goal = goal
        self.provider_manager = provider_manager
        self.runtime_state = runtime_state
        self.depth = depth
        self.context = context
        self.id = solver_id
        self.parent_step_id = parent_step_id
        self.mission_store = mission_store or MissionStore()
        self._preexecution_failures = 0
        self.execution_tree = None
        self.current_attempt = None
        self.signatures = []
        self._similar_missions = None

        if not self.llm and provider_id and model_id:
            from providers.provider_manager import ModelRequirement
            self.llm = Llm(
                provider_manager=provider_manager,
                provider_id=provider_id,
                model_id=model_id,
                runtime_state=runtime_state,
                requirement=ModelRequirement.for_solver(
                    preferred_provider=provider_id if provider_id != "auto" else None,
                    preferred_model=model_id if model_id != "auto" else None
                )
            )

        if not self.llm:
            raise ValueError(_("Solver requires a Llm instance or provider/model identifiers."))

        if isinstance(parent, Solver):
            self.variable_registry = dict(parent.variable_registry)
        else:
            self.variable_registry = {}

        # Gestion de la Progressive Disclosure : SEUL LE SOLVER ROOT (depth == 0) y a accès
        if self.depth == 0:
            if self.runtime_state.discovery_engine:
                registry_provider = SolverRegistryProvider(self)
                self.register_data_provider("registry", registry_provider)
                Logger.info(
                    _("[Solver:{id}] DataProvider 'registry' enregistré pour le Solver (Root).")
                    .format(id=self.id)
                )
                # Monde vivant : exposé au seul solver root (jamais sous-solvers,
                # jamais orchestrateur/presentator/learner).
                try:
                    from core.discovery.providers.world_provider import WorldProvider
                    self.register_data_provider("world", WorldProvider(self.runtime_state))
                    Logger.info(
                        _("[Solver:{id}] DataProvider 'world' enregistré (Root seul).")
                        .format(id=self.id)
                    )
                except Exception as e:
                    Logger.warning(f"[Solver:{id}] WorldProvider indisponible : {e}")

                # Activation explicite de la Progressive Disclosure pour le Root Solver
                if not self.llm._discovery_enabled:
                    self.llm.enable_discovery(self.runtime_state.discovery_engine, self)
                    Logger.info(
                        _("[Solver:{id}] Progressive Disclosure activée (Root Solver).")
                        .format(id=self.id)
                    )

                if self.llm and self.runtime_state.discovery_engine:
                    self.llm.set_data_context(self.variable_registry)
        else:
            # Sous-solver technique (depth > 0) : isolation du LLM et désactivation de la Progressive Disclosure
            if self.llm:
                self.llm = self.llm.clone(clear_context=True)
                self.llm.disable_discovery()
            Logger.info(
                _("[Solver:{id}] Progressive Disclosure désactivée pour le sous-solver (depth={depth}).")
                .format(id=self.id, depth=self.depth)
            )

        self.planner = Planner(
            name=f"planner_{solver_id}",
            llm=self.llm,
            runtime_state=self.runtime_state,
            parent=self
        )
        self.executor = Executor(solver_node=self)

    def get_data_providers(self) -> Dict[str, Any]:
        """Retourne les DataProviders du Solver (exclut rigoureusement 'skills').

        PD restreinte (Q10) : ni 'missions' (le Retriever couvre déjà via
        `_similar_missions`), ni 'history' (la conversation vit dans le
        contexte/mémoire, pas en forage). L'orchestrateur garde tout.
        """
        providers = super().get_data_providers()
        providers.pop("skills", None)
        providers.pop("missions", None)
        providers.pop("history", None)
        return providers

    # Faits scalaires d'une donnee structuree, pour le registre du planner.
    # Objectif : le planner doit VOIR une valeur courte et decisive (titre de
    # fenetre, booleen, compteur) sans payer le JSON complet ni dependre d'un
    # champ particulier. Regle purement structurelle : scalaires seulement,
    # bornes en nombre et en longueur, aucun nom de champ privilegie.
    _SCALAR_MAX_FIELDS = 8
    _SCALAR_MAX_CHARS = 64
    _SCALAR_MAX_TOTAL = 280

    def _scalar_facts(self, value: Any) -> str:
        if not isinstance(value, dict):
            return ""
        parts: List[str] = []
        used = 0
        for name in sorted(value.keys(), key=lambda k: str(k)):
            item = value.get(name)
            if isinstance(item, bool):
                text = "true" if item else "false"
            elif isinstance(item, (int, float)):
                text = str(item)
            elif isinstance(item, str):
                text = item.strip().replace("\n", " ")
            else:
                continue
            if not text:
                continue
            text = text[: self._SCALAR_MAX_CHARS]
            piece = f"{name}={text}"
            if used + len(piece) > self._SCALAR_MAX_TOTAL:
                break
            parts.append(piece)
            used += len(piece) + 3
            if len(parts) >= self._SCALAR_MAX_FIELDS:
                break
        return " · ".join(parts)

    def _get_registry_metadata_view(self) -> Dict[str, Any]:
        view: Dict[str, Any] = {}
        target_registry = getattr(self.runtime_state, "target_registry", None)
        current_attempt_no = getattr(
            getattr(self, "current_attempt", None), "attempt_number", None
        )
        for key, info in self.variable_registry.items():
            value = info.get("value")
            var_type = info.get("type", self._get_type_string(value))
            if var_type == "target" and not target_is_live(target_registry, value):
                continue

            if var_type == "bool":
                hint = f"(bool: {str(value).lower()})"
            elif var_type == "asset":
                asset_obj = info.get("asset")
                uri_str = asset_obj.get_uri() if asset_obj else str(value)
                hint = _("(DataAsset: {})").format(uri_str)
            elif var_type == "data":
                facts = self._scalar_facts(value)
                if facts:
                    hint = _("(données: {facts})").format(facts=facts)
                else:
                    hint = _("(donnée masquée – utilisez Progressive Disclosure pour inspecter)")
            elif var_type == "target":
                scope = str(info.get("scope") or "?")
                kind = str(info.get("target_kind") or "").strip()
                if kind and kind != scope:
                    hint = _("(cible {scope} · {kind})").format(scope=scope, kind=kind)
                else:
                    hint = _("(cible {scope})").format(scope=scope)
            else:
                # Fallback
                hint = _("(donnée cachée, accessible via Progressive Disclosure)")
                if isinstance(value, dict):
                    keys = list(value.keys())[:3]
                    hint = _("(objet JSON avec clés: {keys})").format(keys=", ".join(keys))
                elif isinstance(value, list):
                    hint = _("(liste de {count} éléments)").format(count=len(value))
                elif isinstance(value, str):
                    if len(value) > 100:
                        hint = _("(chaîne de {length} caractères)").format(length=len(value))
                    else:
                        hint = _("(chaîne: {preview}...)").format(preview=value[:50])
                elif value is None:
                    hint = _("(null)")
                else:
                    hint = _("(type: {type})").format(type=type(value).__name__)

            entry_meta: Dict[str, Any] = {
                "description": info.get("description", _("Pas de description")),
                "source": info.get("source", _("Inconnu")),
                "timestamp": info.get("timestamp", "N/A"),
                "type": var_type,
                "value_hint": hint,
            }
            if var_type == "target":
                # P1-6 : exposer le type reel et l'origine (tentative) pour que
                # le planner ne raisonne pas sur un alias perime comme s'il
                # etait declarable dans le plan courant.
                entry_meta["target_kind"] = str(
                    info.get("target_kind") or info.get("scope") or ""
                )
                entry_no = info.get("attempt_no")
                declarable = True
                stale_reason = ""
                if (
                    isinstance(entry_no, int)
                    and not isinstance(entry_no, bool)
                    and isinstance(current_attempt_no, int)
                    and entry_no < current_attempt_no
                ):
                    declarable = False
                    stale_reason = _(
                        "tentative {attempt} — non déclarable dans ce plan"
                    ).format(attempt=entry_no)
                entry_meta["declarable"] = declarable
                if stale_reason:
                    entry_meta["stale_reason"] = stale_reason
            view[key] = entry_meta
        return view

    def _get_type_string(self, value) -> str:
        """Méthode de fallback pour déduire le type si non stocké."""
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, (int, float)):
            return "number"
        if isinstance(value, str):
            return "string"
        if isinstance(value, list):
            return "list"
        if isinstance(value, dict):
            return "object"
        return "unknown"

    def assign_signatures(self, signatures: List[MissionSignature]) -> None:
        self.signatures = signatures
        self.runtime_state.solver_registry[self.id] = {
            "signatures": signatures,
            "similar_missions": None,
            "variable_registry": self.variable_registry
        }
        Logger.debug(f"[Solver:{self.id}] Signatures assignées : {len(signatures)}")

    async def run(self) -> SolverResult:
        self.runtime_state._solver_registry_for_tools = self.variable_registry
        with self.runtime_state.execution_context.scope(
            solver_id=self.id,
            depth=self.depth,
            parent_solver_id=self.parent.id if hasattr(self.parent, 'id') else None,
            attempt_number=None,
        ):
            if self.runtime_state.cancel_requested:
                return SolverResult(
                    status=ExecutionStatus.FAILED,
                    final_context=self.context,
                    error_reason=_("Génération annulée")
                )

            self.execution_tree = ExecutionTree(
                solver_id=self.id,
                goal=self.goal,
                parent_solver_id=self.parent.id if hasattr(self.parent, 'id') else None,
                parent_step_id=self.parent_step_id,
                depth=self.depth,
                started_at=time.time(),
                status="in_progress"
            )

            proposed_plan = None  # Initialisation avant le try

            try:
                similar_missions_context = None

                if not self.signatures:
                    try:
                        extractor = SignatureExtractor(llm=self.llm, runtime_state=self.runtime_state)
                        signatures = await extractor.extract(self.goal, self.context)
                        self.assign_signatures(signatures)
                        Logger.info(f"[Solver:{self.id}] {len(signatures)} signature(s) générée(s).")
                    except Exception as e:
                        Logger.error(f"[Solver:{self.id}] Échec de SignatureExtractor : {e}")

                similar_missions_context = None
                self._similar_missions = None

                if self.signatures:
                    registry_entry = self.runtime_state.solver_registry.get(self.id)
                    if registry_entry and registry_entry.get("similar_missions") is not None:
                        similar = registry_entry["similar_missions"]
                        if similar:
                            Logger.info(f"[Solver:{self.id}] Cache utilisé : {len(similar)} missions.")
                        else:
                            similar = None
                    else:
                        similar = None
                        try:
                            await self.propagate_event(Events.STATUS_UPDATE, {"message": "retrieving"})
                            retriever = Retriever(
                                runtime_state=self.runtime_state,
                                top_k=RETRIEVAL_TOP_K,
                                threshold=RETRIEVAL_THRESHOLD,
                                cache_manager=self.runtime_state.cache_manager
                            )
                            similar = await retriever.retrieve(
                                self.signatures,
                                query_mission_id=self.id
                            )
                            if registry_entry:
                                registry_entry["similar_missions"] = similar
                            else:
                                self.runtime_state.solver_registry[self.id] = {
                                    "signatures": self.signatures,
                                    "similar_missions": similar
                                }
                        except Exception as e:
                            Logger.error(f"[Solver:{self.id}] Échec du retrieval : {e}")

                    self._similar_missions = similar
                    self._candidate_skills = None

                    # Retrieval des Skills en parallèle / complément
                    try:
                        retriever = Retriever(
                            runtime_state=self.runtime_state,
                            top_k=RETRIEVAL_TOP_K,
                            threshold=RETRIEVAL_THRESHOLD,
                            cache_manager=self.runtime_state.cache_manager,
                            skill_registry=getattr(self.runtime_state, "skill_registry", None)
                        )
                        skills_found = await retriever.retrieve_skills(
                            signatures=self.signatures,
                            environment=getattr(self.runtime_state, "host_environment", None),
                            only_production=True
                        )
                        self._candidate_skills = skills_found
                        if skills_found:
                            Logger.info(f"[Solver:{self.id}] ⚡ {len(skills_found)} Skill(s) de production qualifié(s) identifié(s).")
                    except Exception as e:
                        Logger.error(f"[Solver:{self.id}] Échec du retrieval de Skills : {e}")

                    if similar:
                        try:
                            compactor = MissionCompactor(
                                parent=self,
                                cache_manager=self.runtime_state.cache_manager
                            )
                            compacted: CompactedAdvice = await compactor.compact(
                                goal=self.goal,
                                similar_missions=similar,
                                llm=self.llm,
                                runtime_state=self.runtime_state,
                                query_signatures=self.signatures
                            )
                            compacted_advice = compacted.advice
                            is_novel = compacted.is_novel
                            self.runtime_state.update_marker("is_novel", is_novel)
                            if compacted_advice:
                                similar_missions_context = compacted_advice
                                Logger.info(f"[Solver:{self.id}] MissionCompactor a produit un conseil de {len(compacted_advice)} caractères. Nouveau ? {is_novel}")
                            else:
                                temp_compactor = MissionCompactor()
                                similar_missions_context = temp_compactor._format_missions(similar)
                                Logger.warning(f"[Solver:{self.id}] MissionCompactor a retourné vide, utilisation de la liste brute formatée.")
                        except Exception as e:
                            Logger.error(f"[Solver:{self.id}] Erreur lors du MissionCompactor : {e}")
                            temp_compactor = MissionCompactor()
                            similar_missions_context = temp_compactor._format_missions(similar)
                    else:
                        self.runtime_state.update_marker("is_novel", True)
                        similar_missions_context = None

                with self.runtime_state.execution_context.scope(entity_name="Feasibility", entity_role="Solver"):
                    decision = await self._check_feasibility(similar_missions_context)

                if not decision.is_possible:
                    Logger.warning(f"[Solver:{self.id}] 🛑 Objectif impossible. Raison : {decision.reason}")
                    self.execution_tree.ended_at = time.time()
                    self.execution_tree.status = "failed"
                    enriched_context = self.context + f"\n\n[RAISON DE L'ÉCHEC] {decision.reason}"
                    return SolverResult(
                        status=ExecutionStatus.FAILED,
                        final_context=enriched_context,
                        error_reason=decision.reason,
                        execution_tree=self.execution_tree
                    )
                Logger.info(f"[Solver:{self.id}] 💡 Stratégie adoptée : {decision.refined_strategy}")

                success = False
                final_result = None
                final_verified_in_loop = False
                # Réponse honnête après échecs : mission clôturée en échec, mais
                # avec le texte du modèle (voir plus bas, `mission_honest_refusal`).
                honest_end = False
                execution_attempt = 0
                max_allowed = MAX_EXECUTION_TRIES
                attempt_counter = 0
                # Signaux de progrès : [(signature_échec, actions_matérielles)].
                # Stérile 2x de suite = résignation. Progrès + budget épuisé
                # = rallonge jugée (root seul, plafond dur côté orchestrateur).
                fail_history = []
                # Recul solver : rafraîchit la stratégie (re-faisabilité) plutôt
                # que de replanifier pareil (voir _recul_key_for pour les cas).
                # Erreurs de variables → direct planner (pas de recul utile).
                strategy_refreshed_key: Optional[str] = None
                # Rejets consécutifs du superviseur (plan_rejected) : à 2, le
                # planner ne sait plus quoi changer → recul solver. Remis à 0
                # dès qu'un plan passe la validation.
                _consecutive_supervisor_rejections = 0
                # Refus d'argument cible rendus par l'hôte APRES dispatch
                # (TARGET_REQUIRED / TARGET_SCHEMA_INVALID). Le contrat d'appel
                # est en cause, pas la stratégie : un seul essai de correction,
                # puis abandon (voir is_host_target_contract_refusal). Budget
                # par mission : au 2e refus, on abandonne.
                _host_target_refusals = 0
                # Anti faux-succès (Alerte 1) : cumul inter-tentatives.
                seen_tool_steps_total = 0
                material_success_total = 0                # Santé outils : même outil en échec N fois (toutes signatures)
                # = les outils sont en cause, pas le plan. On résigne au lieu
                # de brûler le budget. Remis à zéro dès qu'un outil réussit.
                tool_fail_streak: Dict[str, int] = {}

                # Observabilité : `attempt_failed` est émis une seule fois par
                # tentative, quel que soit le chemin de sortie (rejet avant
                # exécution ou échec d'exécution). Évite d'oublier un `continue`.
                self._attempt_failed_emitted: set = set()
                self._alignment_free_used = 0

                while True:
                    if self.runtime_state.cancel_requested:
                        break

                    try:
                        _ca = getattr(self, "current_attempt", None)
                        _ca_out = getattr(_ca, "outcome", None)
                        _ca_pid = getattr(_ca, "plan_id", None)
                        if (_ca is not None and _ca_out in ("failed", "rejected")
                                and _ca_pid not in self._attempt_failed_emitted):
                            self._attempt_failed_emitted.add(_ca_pid)
                            self._emit_attempt_event(
                                "attempt_failed", _ca,
                                getattr(_ca, "failure_reason", "") or "",
                            )
                    except Exception:
                        pass

                    if fail_history and is_sterile_streak(fail_history):
                        _resign_why = _("Abandon : même échec répété sans aucun progrès matériel. Inutile de relancer à l'identique.")
                        Logger.warning(f"[Solver:{self.id}] 🛑 {_resign_why}")
                        self.context += _("\n[Abandon] {}.").format(_resign_why)
                        break

                    # Garde-fou propre à la CONVERGENCE : un recul stratégique a
                    # déjà eu lieu ; si la même divergence persiste à l'identique,
                    # replanifier ne peut plus la réparer. La stérilité générique
                    # ne couvre que les vraies pannes d'outil.
                    if (
                        len(fail_history) >= 2
                        and strategy_refreshed_key == "convergence_failure"
                        and failure_signature_class(fail_history[-1][0])
                        == "convergence_failure"
                        and fail_history[-1][0] == fail_history[-2][0]
                    ):
                        _conv_why = _(
                            "Arrêt : divergence persistante après recul "
                            "stratégique. Replanifier à l'identique ne la "
                            "réparera pas."
                        )
                        Logger.warning(f"[Solver:{self.id}] 🛑 {_conv_why}")
                        Logger.event(
                            "convergence_circuit_open",
                            solver_id=self.id,
                        )
                        self.context += _("\n[Abandon] {}.").format(_conv_why)
                        break

                    # Recul solver — la stratégie est peut-être en cause, pas le
                    # plan. Un seul recul par classe et par mission (anti-boucle),
                    # puis on replanifie avec la stratégie rafraîchie :
                    #  - convergence_failure : dès le 1er échec (plan exécuté,
                    #    stratégie en cause) ;
                    #  - execution_failure : après 2 échecs de même classe (inchangé) ;
                    #  - plan_rejected : après 2 rejets consécutifs du superviseur
                    #    (le planner n'arrive plus à changer d'approche seul).
                    _recul_key = self._recul_key_for(fail_history, _consecutive_supervisor_rejections)
                    if _recul_key and strategy_refreshed_key != _recul_key:
                        strategy_refreshed_key = _recul_key
                        try:
                            with self.runtime_state.execution_context.scope(entity_name="Feasibility", entity_role="Solver"):
                                _new_decision = await self._check_feasibility(similar_missions_context)
                            if getattr(_new_decision, "is_possible", True):
                                decision = _new_decision
                                Logger.info(f"[Solver:{self.id}] 🔄 Stratégie rafraîchie (recul : {_recul_key}).")
                                Logger.event("solver_recul", solver_id=self.id, reason=_recul_key)
                                self.context += _("\n[Recul] Nouvelle stratégie après échecs répétés : {}.").format(
                                    getattr(decision, "refined_strategy", "")[:500])
                        except Exception as _e:
                            Logger.warning(f"[Solver:{self.id}] Recul impossible ({_e}) — on garde l'ancienne stratégie.")

                    # Disjoncteur quota : le quota vide ne se répare pas en
                    # replanifiant. Stopper proprement au lieu de spiraler en 429.
                    if fail_history and is_quota_streak(fail_history):
                        _quota_why = _("Arrêt : quota d'IA épuisé 2 fois de suite. Réessayez plus tard, inutile de brûler des tentatives.")
                        Logger.warning(f"[Solver:{self.id}] 🛑 {_quota_why}")
                        Logger.event(
                            "quota_circuit_open",
                            solver_id=self.id,
                            consecutive_quota_failures=2,
                        )
                        self.context += _("\n[Abandon] {}.").format(_quota_why)
                        break

                    # Disjoncteur infrastructure : un fournisseur injoignable
                    # ne se répare pas en replanifiant. Arrêt propre, message
                    # honnête : on n'accuse pas le plan.
                    if fail_history and is_infra_streak(fail_history):
                        _infra_why = _(
                            "Arrêt : fournisseur IA injoignable 3 fois de "
                            "suite. Ce n'est pas le plan qui est en cause — "
                            "réessayez quand le service répond."
                        )
                        Logger.warning(f"[Solver:{self.id}] 🛑 {_infra_why}")
                        Logger.event(
                            "provider_circuit_open",
                            solver_id=self.id,
                            consecutive_infra_failures=3,
                        )
                        self.context += _("\n[Abandon] {}.").format(_infra_why)
                        break

                    # Santé outils : on juge les outils, pas seulement les plans.
                    # Même outil en échec 3 tentatives DE SUITE = résignation
                    # explicite, pas de replan aveugle.
                    try:
                        _past = (self.execution_tree.attempts or []) if self.execution_tree else []
                        _sick = _update_tool_health(tool_fail_streak, list(_past))
                        if _sick:
                            _tool_why = _("Arrêt : outil(s) en échec répété ({tools}) malgré 3 tentatives — le problème vient des outils, pas du plan.").format(tools=", ".join(_sick[:3]))
                            Logger.warning(f"[Solver:{self.id}] 🛑 {_tool_why}")
                            Logger.event(
                                "tool_health_resign",
                                solver_id=self.id,
                                tools=_sick[:5],
                            )
                            self.context += _("\n[Abandon] {}.").format(_tool_why)
                            break
                    except Exception as _e:
                        Logger.debug(f"[Solver:{self.id}] Santé outils indisponible ({_e}).")

                    if execution_attempt >= max_allowed:
                        if not await self._maybe_extend_budget(fail_history, max_allowed):
                            break
                        max_allowed += 1
                        continue

                    # execution_attempt ne compte QUE les plans vraiment exécutés
                    # (un refus avant exécution ne mange plus le budget).
                    attempt_counter += 1
                    plan_id = make_plan_id()
                    self.current_attempt = PlanAttempt(
                        attempt_number=attempt_counter,
                        plan_id=plan_id,
                        started_at=time.time(),
                        outcome="in_progress",
                        failure_class=FailureClass.NONE
                    )
                    self.execution_tree.add_attempt(self.current_attempt)
                    self._emit_attempt_event(
                        "attempt_started", self.current_attempt,
                        max_attempts=max_allowed,
                    )

                    with self.runtime_state.execution_context.scope(attempt_number=attempt_counter):
                        try:
                            with self.runtime_state.execution_context.scope(entity_name="Planner", entity_role="Solver"):
                                _past_failures = []
                                try:
                                    # P-A (GO 03/11) : dédup des raisons
                                    # identiques. Le même message répété à
                                    # l'identique sur N tentatives ne doit pas
                                    # occuper 3 lignes du prompt (Cause 3,
                                    # runs 31/10 : « args illisibles » ×3).
                                    _seen_reasons: set = set()
                                    for _att in (getattr(getattr(self, "execution_tree", None), "attempts", None) or []):
                                        if getattr(_att, "outcome", None) in ("failed", "rejected") and getattr(_att, "failure_reason", None):
                                            _full = str(_att.failure_reason)
                                            _txt = _full if len(_full) <= 600 else (_full[:600] + " …[tronqué]")
                                            if _txt in _seen_reasons:
                                                continue
                                            _seen_reasons.add(_txt)
                                            _past_failures.append(
                                                f"- tentative {getattr(_att, 'attempt_number', '?')} : {_txt}"
                                            )
                                except Exception:
                                    _past_failures = []
                                # Doutes de ciblage (verdict `uncertain`,
                                # fail-open) : le planner doit les voir pour ne
                                # pas rejouer la meme cible a l'aveugle.
                                try:
                                    _tgt_store = getattr(
                                        self.runtime_state,
                                        "target_warnings_by_solver",
                                        None,
                                    )
                                    _tgt_warns = (
                                        list(_tgt_store.get(self.id, None) or [])
                                        if isinstance(_tgt_store, dict)
                                        else []
                                    )
                                    for _w in _tgt_warns[-3:]:
                                        _txt = f"- (cible) {str(_w).strip()}"
                                        if _txt in _seen_reasons:
                                            continue
                                        _seen_reasons.add(_txt)
                                        _past_failures.append(_txt)
                                except Exception:
                                    pass
                                # Perceptions non consommées : le planner suivant
                                # doit savoir qu'une info du monde a peut-être été
                                # ignorée, pour ne pas replanifier à l'aveugle.
                                try:
                                    _perc_store = getattr(
                                        self.runtime_state,
                                        "perception_warnings_by_solver",
                                        None,
                                    )
                                    _perc_warns = (
                                        list(_perc_store.get(self.id, None) or [])
                                        if isinstance(_perc_store, dict)
                                        else []
                                    )
                                    for _w in _perc_warns[-3:]:
                                        _txt = f"- (perception) {str(_w).strip()}"
                                        if _txt in _seen_reasons:
                                            continue
                                        _seen_reasons.add(_txt)
                                        _past_failures.append(_txt)
                                except Exception:
                                    pass
                                proposed_plan = await self.planner.propose_plan(
                                    goal=self.goal,
                                    context=self.context,
                                    strategy=decision.refined_strategy,
                                    variable_registry=self.variable_registry,
                                    candidate_skills=getattr(self, "_candidate_skills", []) or [],
                                    enable_world_pd=attempt_counter > 1,
                                    # -6 (et non -3) pour que le motif d'échec
                                    # ET les avertissements (cible/perception)
                                    # restent visibles ensemble.
                                    previous_failures="\n".join(_past_failures[-6:]),
                                )
                            self.current_attempt.proposed_plan = proposed_plan.model_dump(mode='json')
                            self.current_attempt.advice_injected = getattr(self.planner, "_cached_advice", None) or None

                            has_abs = any(step.type.value == "abstract_task" for step in proposed_plan.steps)
                            if has_abs:
                                self.runtime_state.update_marker("has_abstract_task", True)

                        except ValidationError as pydantic_error:
                            error_msg = _pydantic_feedback(str(pydantic_error))
                            Logger.warning(f"[Solver:{self.id}] ⚠️ Plan invalide (Pydantic) : {error_msg}")
                            self._record_plan_rejection(error_msg, attempt_counter, store_plan=False)
                            try:
                                from core.alignment import note_truncation
                                note_truncation(self.runtime_state, "Plan", str(pydantic_error))
                            except Exception:
                                pass

                            await self.propagate_event(Events.PLANNER_RETRY, {
                                "reason": error_msg,
                                "attempt": self._preexecution_failures + 1,
                                "max_attempts": MAX_PREEXECUTION_FAILURES
                            })

                            _rejected_plan = self._resolve_rejected_plan(proposed_plan)
                            if _rejected_plan is not None:
                                rejected_plan_summary = self._summarize_plan(_rejected_plan)
                            else:
                                rejected_plan_summary = _("Aucun plan généré (erreur de validation JSON)")

                            feedback_msg = self._build_plan_retry_feedback(
                                error_msg, rejected_plan_summary
                            )
                            self.context = f"{self.context}\n{feedback_msg}" if self.context else feedback_msg
                            self._preexecution_failures += 1
                            if self._preexecution_failures >= MAX_PREEXECUTION_FAILURES:
                                break
                            continue
                        except ValueError as plan_error:
                            error_msg = str(plan_error)
                            Logger.warning(f"[Solver:{self.id}] ⚠️ Plan invalide (Validation personnalisée) : {plan_error}")
                            self._record_plan_rejection(error_msg, attempt_counter)

                            await self.propagate_event(Events.PLANNER_RETRY, {
                                "reason": str(plan_error),
                                "attempt": self._preexecution_failures + 1,
                                "max_attempts": MAX_PREEXECUTION_FAILURES
                            })

                            _rejected_plan = self._resolve_rejected_plan(proposed_plan)
                            if _rejected_plan is not None:
                                rejected_plan_summary = self._summarize_plan(_rejected_plan)
                            else:
                                rejected_plan_summary = _("Aucun plan généré (erreur de validation)")
                            feedback_msg = self._build_plan_retry_feedback(
                                error_msg, rejected_plan_summary
                            )
                            self.context = f"{self.context}\n{feedback_msg}" if self.context else feedback_msg
                            self._preexecution_failures += 1
                            if self._preexecution_failures >= MAX_PREEXECUTION_FAILURES:
                                break
                            continue

                        except (
                            ProviderServiceUnavailableError,
                            ProviderQuotaExhaustedError,
                        ) as provider_error:
                            # Panne du fournisseur IA (503 de surcharge, quota,
                            # budget de failover épuisé) : ce n'est pas le plan
                            # qui est en cause, et le provider a déjà exercé ses
                            # rotations de clés. On la compte comme un échec
                            # d'INFRASTRUCTURE : l'arbre la voit, et les
                            # disjoncteurs existants (quota ×2, infra ×3)
                            # arrêtent proprement au lieu de spiraler.
                            # Avant : l'exception s'échappait de la boucle et
                            # tuait la mission sur-le-champ, sans consommer le
                            # budget de tentatives (run 16/11 : un 503 au Plan
                            # = mission morte, 8 clés jamais essayées).
                            self._record_provider_outage(
                                provider_error, attempt_counter, fail_history
                            )
                            continue

                        if self.runtime_state.cancel_requested:
                            self.current_attempt.ended_at = time.time()
                            self.current_attempt.outcome = "failed"
                            self.current_attempt.failure_class = FailureClass.USER_CANCELLED
                            self._emit_attempt_event(
                                "attempt_failed", self.current_attempt,
                                _("Annulation demandée"),
                            )
                            self.current_attempt.failure_reason = _("Annulation demandée")
                            break

                        previous_attempts = self.execution_tree.attempts[:-1] if self.execution_tree else []
                        await self.propagate_event(Events.PLAN_PROPOSED, {
                            "mission_id": self.id,
                            "parent_step_id": self.parent_step_id or "",
                            "solver_id": self.id,
                            "plan_id": plan_id,
                        })
                        if _is_pure_direct_answer_plan(proposed_plan):
                            # Réponse directe pure : RIEN à valider (ni gates, ni juge).
                            # Valider du texte reviendrait à punir l'honnêteté.
                            Logger.info(f"[Solver:{self.id}] 🕊️ Réponse directe pure : validation sautée.")
                            Logger.event(
                                "plan_validation_skipped",
                                solver_id=self.id,
                                attempt=attempt_counter,
                                reason="direct_answer only"
                            )
                        else:
                            try:
                                validation_outcome = await self.validate_plan(
                                    proposed_plan, self.id, previous_attempts=previous_attempts,
                                    plan_id=plan_id, strategy=decision.refined_strategy,
                                )
                            except (
                                ProviderServiceUnavailableError,
                                ProviderQuotaExhaustedError,
                            ) as provider_error:
                                # Le juge de conformité est un appel LLM comme un
                                # autre : un 503 pendant le jugement ne dit rien
                                # du plan. Sans ce filet, l'exception sortait de
                                # la boucle et tuait la mission APRÈS la
                                # planification (mission 2, 08:57:24 et 08:58:05 :
                                # fournisseur muet -> plan jeté -> mission morte).
                                self._record_provider_outage(
                                    provider_error, attempt_counter, fail_history
                                )
                                continue
                            is_valid = bool(validation_outcome)
                            rejection_reason = getattr(
                                validation_outcome, "reason", _("Plan refusé par le superviseur")
                            )
                            if not is_valid:
                                self.runtime_state.update_marker("plan_rejected", True)
                                Logger.warning(f"[Solver:{self.id}] Plan refusé par le superviseur : {rejection_reason}")
                                Logger.event(
                                    "plan_rejected_supervisor",
                                    solver_id=self.id,
                                    attempt=attempt_counter,
                                    reason=rejection_reason
                                )
                                self.current_attempt.ended_at = time.time()
                                self.current_attempt.outcome = "rejected"
                                self.current_attempt.failure_class = FailureClass.PLAN_REJECTED_SUPERVISOR
                                self.current_attempt.failure_reason = rejection_reason
                                self._emit_attempt_event(
                                    "attempt_failed", self.current_attempt, rejection_reason
                                )
                                try:
                                    self._attempt_failed_emitted.add(self.current_attempt.plan_id)
                                except Exception:
                                    pass
                                self.current_attempt.target_entity = "Planner"
                                self.context += _("\n[Échec] Plan refusé par le Superviseur : {reason}").format(reason=rejection_reason)
                                self._preexecution_failures += 1
                                _consecutive_supervisor_rejections += 1
                                if self._preexecution_failures >= MAX_PREEXECUTION_FAILURES:
                                    break
                                continue

                        # Plan accepté : la série de rejets du superviseur est cassée.
                        _consecutive_supervisor_rejections = 0

                        for step in proposed_plan.steps:
                            step.id = make_step_id(step.id)

                        _supersedes = None
                        if previous_attempts:
                            _supersedes = getattr(previous_attempts[-1], "plan_id", None)
                        plan_payload = {
                            "mission_id": self.id,
                            "goal": self.goal,
                            "parent_step_id": self.parent_step_id or "",
                            "plan_id": plan_id,
                            "steps": [
                                {
                                    "id": step.id,
                                    "description": step.description,
                                    "type": step.type.value,
                                    "status": ExecutionStatus.PENDING,
                                    "tool_name": getattr(step, 'tool_name', None),
                                    "step_context": step.step_context or ""
                                } for step in proposed_plan.steps
                            ]
                        }
                        if _supersedes:
                            plan_payload["supersedes"] = _supersedes
                        await self.propagate_event(Events.PLAN_GENERATED, plan_payload)

                        execution_attempt += 1
                        self.runtime_state.update_marker("execution_attempt", execution_attempt)

                        with self.runtime_state.execution_context.scope(entity_name="Executor", entity_role="Solver"):
                            result = await self.executor.execute_plan(
                                plan=proposed_plan,
                                current_context=self.context,
                                current_attempt=self.current_attempt
                            )

                        self.context = result.final_context
                        self.current_attempt.ended_at = time.time()

                        # Étapes cruciales sautées : `is_crucial` ne sert QU'AU
                        # RUM (mise en avant pour le Présentateur). Une étape
                        # sautée par une condition légitime n'est PAS un échec :
                        # les branches exclusives d'un plan conditionnel en
                        # sautent toujours une. Une condition cassée, elle, fait
                        # échouer l'étape AVANT la convergence et reste un
                        # défaut de plan (cf. Executor._evaluate_condition).
                        _skipped_crucial = list(getattr(result, "skipped_crucial_ids", None) or [])
                        if result.status == ExecutionStatus.SUCCESS and _skipped_crucial:
                            Logger.info(
                                f"[Solver:{self.id}] ℹ️ Étape(s) cruciale(s) sautée(s) par "
                                f"branchement conditionnel : {', '.join(_skipped_crucial[:5])} "
                                f"(RUM conservé, pas de blocage de convergence)."
                            )

                        _plan_tool_steps = 0
                        _plan_material = 0
                        _plan_evidence = 0
                        try:
                            _plan_tool_steps = sum(
                                1 for s in (proposed_plan.steps or [])
                                if getattr(getattr(s, "type", None), "value", getattr(s, "type", None)) == "tool_call"
                            )
                            _plan_material = int(getattr(result, "material_success_count", 0) or 0)
                            _plan_evidence = int(getattr(result, "evidence_success_count", 0) or 0)
                            # Cumuls : observabilité/télémétrie seulement. Le
                            # verdict anti faux-succès, lui, porte sur le PLAN
                            # COURANT (voir plus bas).
                            seen_tool_steps_total += _plan_tool_steps
                            material_success_total += _plan_material
                        except Exception:
                            pass
                        # Un echec d'alignement sans action materielle ne
                        # consomme pas le budget d'action : c'est une lecture
                        # qui n'a pas prouve le monde, pas une tentative de
                        # mission perdue. Borne separee, jamais infinie.
                        if (
                            result.status != ExecutionStatus.SUCCESS
                            and getattr(result, "failure_class", None)
                            == FailureClass.ALIGNMENT_FAILURE
                            and _plan_material == 0
                            and self._alignment_free_used < MAX_ALIGNMENT_FREE_TRIES
                        ):
                            self._alignment_free_used += 1
                            execution_attempt = max(0, execution_attempt - 1)
                            try:
                                self.current_attempt.counts_toward_budget = False
                            except Exception:
                                pass
                        if result.status == ExecutionStatus.SUCCESS:
                            from core.plan_models import is_mission_success, is_suspect_final_answer
                            _ok, _why = is_mission_success(
                                _plan_tool_steps > 0, _plan_material + _plan_evidence
                            )
                            if not _ok:
                                Logger.error(f"[Solver:{self.id}] ❌ Faux-succès bloqué : {_why}")
                                self.current_attempt.outcome = "failed"
                                self.current_attempt.failure_class = FailureClass.EXECUTION_FAILURE
                                self.current_attempt.failure_reason = _why
                                self.context += _("\n[Échec] {}.").format(_why)
                                self._record_failure(fail_history, FailureClass.EXECUTION_FAILURE, _why, result)
                                continue
                            if getattr(self, "depth", 0) == 0:
                                _suspect = is_suspect_final_answer(proposed_plan, fail_history)
                                if _suspect:
                                    Logger.warning(f"[Solver:{self.id}] ⚠️ Réponse finale sans outil après échecs : vérification STRICTE (monde frais exigé).")
                                _fok, _fwhy = await self._verify_mission_convergence(result, strict=_suspect)
                                if not _fok:
                                    # Réponse honnête (aucune action revendiquée)
                                    # après des échecs déjà constatés : replanifier
                                    # ne peut pas réparer un but inatteignable.
                                    # On clôt la mission en ÉCHEC (jamais en
                                    # succès) mais on rend la réponse du modèle
                                    # au lieu d'un « échec définitif » muet.
                                    # Mission 1 : 3 plans brûlés de 08:17:39 à
                                    # 08:27:46 pour finir sans aucune réponse.
                                    if _suspect and len(fail_history) >= 2:
                                        Logger.warning(
                                            f"[Solver:{self.id}] 🕊️ Réponse honnête après échecs : "
                                            f"mission clôturée sans nouvel essai ({_fwhy})."
                                        )
                                        try:
                                            Logger.event(
                                                "mission_honest_refusal",
                                                solver_id=self.id,
                                                reason=str(_fwhy)[:500],
                                            )
                                        except Exception:
                                            pass
                                        self.current_attempt.outcome = "failed"
                                        self.current_attempt.failure_class = FailureClass.CONVERGENCE_FAILURE
                                        self.current_attempt.failure_reason = _fwhy
                                        try:
                                            self._attempt_failed_emitted.add(self.current_attempt.plan_id)
                                            self._emit_attempt_event(
                                                "attempt_failed", self.current_attempt, _fwhy
                                            )
                                        except Exception:
                                            pass
                                        final_result = result
                                        honest_end = True
                                        break
                                    Logger.error(f"[Solver:{self.id}] ❌ Vérification finale (tour {execution_attempt}) : {_fwhy} — nouvel essai.")
                                    self.current_attempt.outcome = "failed"
                                    self.current_attempt.failure_class = FailureClass.CONVERGENCE_FAILURE
                                    self.current_attempt.failure_reason = _fwhy
                                    self.context += _("\n[Échec] {}.").format(_fwhy)
                                    self._record_failure(fail_history, FailureClass.CONVERGENCE_FAILURE, _fwhy, result)
                                    continue
                                final_verified_in_loop = True
                            self.current_attempt.outcome = "success"
                            self.current_attempt.failure_class = FailureClass.NONE
                            success = True
                            final_result = result
                            break
                        else:
                            self.current_attempt.outcome = "failed"
                            if result.failure_class:
                                self.current_attempt.failure_class = result.failure_class
                            else:
                                self.current_attempt.failure_class = FailureClass.EXECUTION_FAILURE
                            self.current_attempt.failure_reason = result.error_reason or _("Échec d'exécution")
                            self.current_attempt.target_entity = result.target_entity or "Executor"
                            # Code ferme : le learner adresse la leçon depuis
                            # un fait, jamais depuis une prose ou un nom d'outil.
                            _result_code = str(
                                getattr(result, "error_code", "") or ""
                            ).strip()
                            if _result_code:
                                self.current_attempt.error_code = _result_code
                            self.last_failure_bundle = getattr(result, "failure_bundle", None)
                            self.last_breakout_report = getattr(result, "breakout_report", None)
                            Logger.warning(f"[Solver:{self.id}] 🔄 Échec exécution (Tentative {execution_attempt}/{max_allowed}). Raison : {result.error_reason}")
                            if self.last_breakout_report:
                                bo = self.last_breakout_report
                                bo_dict = bo.to_dict() if hasattr(bo, "to_dict") else (bo if isinstance(bo, dict) else {})
                                cps_valides = bo_dict.get("completed_checkpoints") or getattr(bo, "completed_checkpoints", [])
                                fail_step = bo_dict.get("failed_checkpoint_id") or getattr(bo, "failed_checkpoint_id", "inconnue")
                                bo_reason = bo_dict.get("error_message") or getattr(bo, "error_message", result.error_reason)
                                self.context += _(
                                    "\n\n[RUPTURE DE SKILL DÉTECTÉE (Breakout)]"
                                    "\n- Checkpoints déjà validés et acquis : {}"
                                    "\n- Étape/Action en échec : {}"
                                    "\n- Cause de la rupture : {}"
                                    "\n- DIRECTIVE DE REPLANIFICATION : Ne recommencez pas les actions couvertes par les checkpoints déjà validés. Reprenez le plan à partir du point d'échec avec des primitives atomiques ou une voie alternative."
                                ).format(cps_valides or "aucun", fail_step, bo_reason)
                            else:
                                self.context += _("\n[Raison de l'échec] {}. Vous devez adapter le prochain plan.").format(result.error_reason)

                            _abandon_payload = {
                                "mission_id": self.id,
                                "parent_step_id": self.parent_step_id or "",
                                "plan_id": plan_id,
                                "reason": (str(getattr(result, "error_reason", "") or "").strip()
                                           or _("Échec (Tentative {}/{}).").format(execution_attempt, max_allowed)),
                            }
                            _failed_step = self._last_failed_step_id()
                            if _failed_step:
                                _abandon_payload["failed_step_id"] = _failed_step
                            await self.propagate_event(Events.PLAN_ABANDONED, _abandon_payload)
                            self._record_failure(
                                fail_history,
                                self.current_attempt.failure_class,
                                self.current_attempt.failure_reason,
                                getattr(result, "material_success_count", 0),
                            )

                            # 3 désalignements consécutifs : relire ne répare
                            # rien. On le dit explicitement au planner et on
                            # force un changement d'ancre/d'approche.
                            if _perception_stall(fail_history):
                                _stall_why = _(
                                    "3 lectures consécutives sans alignement : "
                                    "la cible ou l'ancre ne correspond pas au monde. "
                                    "Ne relis pas à l'identique — change d'ancre "
                                    "(description sémantique, autre producteur) ou "
                                    "d'approche, ou explique honnêtement l'impossibilité."
                                )
                                Logger.warning(f"[Solver:{self.id}] 🔁 {_stall_why}")
                                self.context += _("\n[ALIGNEMENT] {}.").format(_stall_why)
                                try:
                                    Logger.event(
                                        "perception_stall",
                                        solver_id=self.id,
                                        streak=3,
                                        last_reason=str(
                                            self.current_attempt.failure_reason or ""
                                        )[:500],
                                    )
                                except Exception:
                                    pass

                            # Erreur de contrat pre-dispatch : l'alias a ete
                            # accepte par les gates structurelles mais le runtime
                            # ne l'a pas publie. Replanifier a l'identique ne
                            # peut pas reparer cette liaison, et les succes
                            # `target` repetes ne sont pas un vrai progres.
                            # Un refus de contrat pre-dispatch n'est pas une
                            # raison de fermer le disjoncteur des le 1er essai.
                            # Tant que le plan n'a produit AUCUN progres materiel
                            # et que l'echec n'a pas encore ete rejoue a
                            # l'identique, la tentative d'alignement gratuite
                            # reste due : replanifier avec le refus en contexte
                            # (autre ancre/producteur, ou abandon honnete) est
                            # une vraie chance de correction. Le disjoncteur ne
                            # s'ouvre que sur progres materiel reel ou recidive
                            # stricte.
                            _contract_refusal = is_nonretryable_contract_failure(
                                result.error_reason
                            )
                            _same_failure_replayed = (
                                len(fail_history) >= 2
                                and fail_history[-1][0] == fail_history[-2][0]
                            )
                            if _contract_refusal and not (
                                _plan_material > 0 or _same_failure_replayed
                            ):
                                Logger.info(
                                    f"[Solver:{self.id}] Refus de contrat sans progres "
                                    "materiel : une tentative d'alignement reste due."
                                )
                            if _contract_refusal and (
                                _plan_material > 0 or _same_failure_replayed
                            ):
                                _contract_why = _(
                                    "Abandon : référence de cible non liée avant "
                                    "dispatch. Replanifier à l'identique ne peut pas "
                                    "réparer la liaison runtime."
                                )
                                Logger.warning(f"[Solver:{self.id}] 🛑 {_contract_why}")
                                self.context += _("\n[Abandon] {}.").format(_contract_why)
                                try:
                                    Logger.event(
                                        "contract_failure_circuit_open",
                                        solver_id=self.id,
                                        reason=str(result.error_reason or "")[:500],
                                    )
                                except Exception:
                                    pass
                                break

                            # Refus de contrat cible par l'hôte (post-dispatch) :
                            # relancer la même stratégie ne peut pas réparer un
                            # argument qui viole le schéma déclaré. On autorise
                            # UNE correction ciblée (le planner voit l'erreur),
                            # puis on abandonne au 2e refus.
                            if is_host_target_contract_refusal(
                                result.error_reason,
                                getattr(result, "error_code", None),
                            ):
                                _host_target_refusals += 1
                                try:
                                    Logger.event(
                                        "host_target_refusal",
                                        solver_id=self.id,
                                        reason=str(result.error_reason or "")[:500],
                                        count=_host_target_refusals,
                                    )
                                except Exception:
                                    pass
                                if host_refusal_budget_exhausted(_host_target_refusals):
                                    _refusal_why = _(
                                        "Abandon : l'hôte a refusé deux fois "
                                        "l'argument cible (contrat d'appel). "
                                        "Corriger la stratégie ne change pas "
                                        "le schéma attendu par l'hôte."
                                    )
                                    Logger.warning(f"[Solver:{self.id}] 🛑 {_refusal_why}")
                                    self.context += _("\n[Abandon] {}.").format(_refusal_why)
                                    try:
                                        Logger.event(
                                            "host_target_refusal_circuit_open",
                                            solver_id=self.id,
                                            count=_host_target_refusals,
                                        )
                                    except Exception:
                                        pass
                                    break

                self.execution_tree.ended_at = time.time()

                if honest_end and final_result is not None and not success:
                    # La mission n'est PAS un succès (aucune action vérifiée),
                    # mais l'utilisateur reçoit la réponse du modèle et la raison
                    # du refus au lieu d'un « échec définitif » sans contenu.
                    self.execution_tree.status = "failed"
                    if self.current_attempt and self.current_attempt.ended_at is None:
                        self.current_attempt.ended_at = time.time()
                    if getattr(self, "depth", 0) == 0:
                        await self._handle_skill_lifecycle_post_execution(is_success=False)
                        await self._emit_stats_snapshot()
                    final_result.status = ExecutionStatus.FAILED
                    final_result.execution_tree = self.execution_tree
                    final_result.error_reason = _(
                        "But non atteint (réponse honnête du modèle) : {why}"
                    ).format(why=self.current_attempt.failure_reason if self.current_attempt else "")
                    return final_result

                if success and final_result is not None:
                    # Vérification finale ROOT : le but est-il VRAIMENT atteint ?
                    # (les sous-solvers sont déjà revérifiés par leur parent ;
                    # le root n'avait personne au-dessus de lui).
                    # Filet : déjà vérifiée dans la boucle en cas de succès —
                    # on ne revérifie que si ce n'est pas fait (ex : sortie
                    # de boucle sur annulation partielle).
                    if getattr(self, "depth", 0) == 0 and not final_verified_in_loop:
                        from core.plan_models import is_suspect_final_answer as _suspect_fn
                        _ok, _why = await self._verify_mission_convergence(
                            final_result,
                            strict=_suspect_fn(proposed_plan, fail_history),
                        )
                        if not _ok:
                            Logger.error(f"[Solver:{self.id}] ❌ Vérification finale : {_why}")
                            success = False
                            final_result = None
                            self.current_attempt.outcome = "failed"
                            self.current_attempt.failure_class = FailureClass.CONVERGENCE_FAILURE
                            self.current_attempt.failure_reason = _why
                            self.context += _("\n[Échec] {}.").format(_why)

                if success and final_result is not None:
                    self.execution_tree.status = "success"

                    if getattr(self, "depth", 0) == 0:
                        await self._emit_stats_snapshot()

                    if self.signatures:
                        is_novel = self.runtime_state.execution_markers.get("is_novel", False)
                        should_store = False
                        if self._similar_missions is None:
                            should_store = True
                        else:
                            should_store = is_novel
                        if should_store:
                            asyncio.create_task(self._store_mission_profiles_async())
                        else:
                            Logger.debug(f"[Solver:{self.id}] Stockage MissionProfiles ignoré (mission non nouvelle).")

                    if getattr(self, "depth", 0) == 0:
                        await self._handle_skill_lifecycle_post_execution(is_success=True)

                    final_result.execution_tree = self.execution_tree
                    if getattr(self, "depth", 0) == 0:
                        await self._emit_stats_snapshot()
                    return final_result

                self.execution_tree.status = "failed"
                if self.current_attempt and self.current_attempt.ended_at is None:
                    self.current_attempt.ended_at = time.time()
                    self.current_attempt.outcome = "failed"
                    if self.runtime_state.cancel_requested:
                        self.current_attempt.failure_class = FailureClass.USER_CANCELLED
                        self.current_attempt.failure_reason = _("Annulation demandée")
                    else:
                        self.current_attempt.failure_class = FailureClass.MAX_RETRIES_REACHED
                        self.current_attempt.failure_reason = _("Échec définitif : impossible d'accomplir la tâche après plusieurs tentatives.")

                if getattr(self, "depth", 0) == 0:
                    await self._handle_skill_lifecycle_post_execution(is_success=False)

                error_msg = self.current_attempt.failure_reason if self.current_attempt else _("Échec inconnu")
                result = SolverResult(
                    status=ExecutionStatus.FAILED,
                    final_context=self.context,
                    error_reason=error_msg,
                    execution_tree=self.execution_tree
                )
                if getattr(self, "depth", 0) == 0:
                    await self._emit_stats_snapshot()
                return result

            except Exception as general_error:
                Logger.error(_("[Solver:{}] 🔥 Erreur critique inattendue : {}").format(self.id, str(general_error)))
                self.execution_tree.ended_at = time.time()
                self.execution_tree.status = "failed"
                if self.current_attempt and self.current_attempt.ended_at is None:
                    self.current_attempt.ended_at = time.time()
                    self.current_attempt.outcome = "failed"
                    self.current_attempt.failure_class = FailureClass.EXECUTION_FAILURE
                    self.current_attempt.failure_reason = str(general_error)
                raise general_error

            finally:
                # --- OBSERVABILITÉ : Émettre le registre du solver ---
                try:
                    registry_metadata_view = self._get_registry_metadata_view()
                    Logger.event(
                        "solver_registry",
                        solver_id=self.id,
                        registry=registry_metadata_view,
                        attempt_number=self.current_attempt.attempt_number if self.current_attempt else None,
                        goal=self.goal,
                        status=self.execution_tree.status if self.execution_tree else "unknown"
                    )
                except Exception as e:
                    Logger.warning(f"[Solver:{self.id}] Échec de l'émission du registre : {e}")

                if self.id in self.runtime_state.solver_registry:
                    del self.runtime_state.solver_registry[self.id]
                    Logger.debug(f"[Solver:{self.id}] Entrée supprimée du registre.")

    def _record_plan_rejection(self, error_msg: str, attempt_counter: int, store_plan: bool = True) -> None:
        """Trace un rejet avant-exécution : marqueur + event + tentative + plan.

        Les 2 chemins (Pydantic, validation perso) passent ici : sans event ni
        plan stocké, le rejet est invisible dans la vue HTML. store_plan=False
        quand le plan incriminé n'existe pas (Pydantic levée pendant la
        génération : on ne stockerait qu'un vieux plan périmé).
        """
        self.runtime_state.update_marker("plan_rejected", True)
        Logger.event(
            "plan_rejected_validation",
            solver_id=self.id,
            attempt=attempt_counter,
            reason=error_msg,
            failure_class="PLAN_REJECTED_VALIDATION"
        )
        self.current_attempt.ended_at = time.time()
        self.current_attempt.outcome = "rejected"
        self.current_attempt.failure_class = FailureClass.PLAN_REJECTED_VALIDATION
        self.current_attempt.failure_reason = error_msg
        self.current_attempt.planner_feedback = error_msg
        self.current_attempt.target_entity = "Planner"
        self._emit_attempt_event("attempt_failed", self.current_attempt, error_msg)
        try:
            self._attempt_failed_emitted.add(self.current_attempt.plan_id)
        except Exception:
            pass
        if not store_plan:
            return
        try:
            _rejected = getattr(getattr(self, 'planner', None), '_last_proposed_plan', None)
            if _rejected is not None:
                self.current_attempt.proposed_plan = _rejected.model_dump(mode='json')
        except Exception:
            pass

    def _resolve_rejected_plan(self, proposed_plan: Optional[Plan]) -> Optional[Plan]:
        """Plan à afficher dans le feedback de retry (F1).

        `propose_plan` lève `ValueError` APRÈS avoir posé
        `planner._last_proposed_plan`, donc la variable locale `proposed_plan`
        du Solver reste `None` et le modèle lisait « Aucun plan généré ».
        Le Planner remet ce champ à `None` en début de génération : aucun
        risque de ressortir un plan périmé.
        """
        if proposed_plan is not None:
            return proposed_plan
        return getattr(getattr(self, "planner", None), "_last_proposed_plan", None)

    def _build_plan_retry_feedback(self, error_msg: str, rejected_plan_summary: str) -> str:
        """Bloc unique de feedback après rejet (F6) — une seule source."""
        return (
            _("\n[⚠️ REJET DU PLAN PRÉCÉDENT]\n")
            + _("Le système a rejeté votre plan pour l'erreur suivante :\n{}\n").format(error_msg)
            + _("Voici la structure de votre plan rejeté pour vous aider à identifier l'erreur :\n")
            + rejected_plan_summary
            + _("\nVeuillez corriger cette erreur dans votre nouveau plan.")
        )

    def _summarize_plan(self, plan: Plan) -> str:
        """Génère un résumé concis d'un plan pour le feedback."""
        lines = [_("Structure du plan rejeté :")]
        for step in plan.steps:
            _target = getattr(step, "output_target_name", None)
            _target_txt = f", target={_target}" if _target else ""
            lines.append(
                f"  - {step.id}: type={step.type.value}, "
                f"output_var={step.output_variable_name or 'None'}, "
                f"expected={step.expected_result}, "
                f"tool={getattr(step, 'tool_name', 'None')}"
                f"{_target_txt}"
            )
        used_vars = set()
        for step in plan.steps:
            for field in [step.execute_if, step.response_text, step.tool_args_json]:
                if field:
                    matches = re.findall(r'\$@_([a-zA-Z0-9_-]+)', field)
                    used_vars.update(matches)
        lines.append(
            _("Variables utilisées : {}").format(
                ", ".join(used_vars) if used_vars else _("aucune")
            )
        )
        return "\n".join(lines)

    def _format_similar_missions(self, similar: List[Dict]) -> str:
        lines = []
        limit = RETRIEVAL_MAX_RESULTS_INJECTED
        for idx, sm in enumerate(similar[:limit], 1):
            lines.append(f"{idx}. Mission : {sm.get('goal', '')}")
            lines.append(f"   Résumé : {sm.get('summary', '')}")
            lines.append(f"   Score : {sm.get('score', 0):.2f}")
        return "\n".join(lines)

    def _format_candidate_skills(self, skills: List[Dict[str, Any]]) -> str:
        if not skills:
            return ""
        lines = []
        for idx, sk in enumerate(skills, 1):
            s_id = sk.get("skill_id", "")
            desc = sk.get("description", "")
            ver = sk.get("version", 1)
            trust = sk.get("trust_score", 1.0)
            cps = ", ".join(sk.get("checkpoints", [])) or "aucun"
            lines.append(f"{idx}. Skill ID : `{s_id}` (v{ver}, Score Confiance : {trust:.2f})")
            lines.append(f"   Description : {desc}")
            lines.append(f"   Checkpoints vérifiables : {cps}")
        return "\n".join(lines)

    async def _snapshot_world_default(self, max_chars: Optional[int] = None) -> str:
        """Photo par défaut (Prices : manifeste > convention > rien, log motivé).

        Délègue à `core.alignment.fetch_world_state_snapshot`.
        Contexte affiché, jamais preuve. Fail-open total.
        """
        try:
            from core.alignment import fetch_world_state_snapshot
            return await fetch_world_state_snapshot(self.runtime_state, max_chars=max_chars)
        except Exception as e:
            Logger.debug(f"[Solver:{self.id}] Snapshot monde indisponible ({e}).")
            return ""

    async def _check_feasibility(self, similar_missions_context: Optional[List[Dict]] = None) -> FeasibilityDecision:
        await self.propagate_event(Events.STATUS_UPDATE, {"message": "solving"})
        Logger.info(f"[Solver:{self.id}] 🤔 Évaluation de la faisabilité...")

        tools_view = await self.runtime_state.tools_manager.get_tools_view(goal_query=self.goal)
        formatted_tools = [
            f"- {t['name']} [{t.get('kind', 'action')}] ({t['role']}): {t['description']}"
            + (" [effet incertain]" if t.get("name") in self.runtime_state.tools_manager.uncertain_tool_names() else "")
            for t in tools_view
        ]
        try:
            tools_guidance = get_prompt_loader().load(
                "_kinds_legend.md", lang=self.runtime_state.language)
        except Exception:
            tools_guidance = ""
        try:
            from core.alignment import toolset_nudge
            _nudge = toolset_nudge([
                t for t in tools_view
                if isinstance(t, dict) and str(t.get("source") or "external") == "external"
            ])
            if _nudge:
                tools_guidance = (tools_guidance + "\n\n" + _nudge).strip()
            _tm = getattr(self.runtime_state, "tools_manager", None)
            _perception = set(_tm.perception_tool_names()) if _tm is not None and hasattr(_tm, "perception_tool_names") else set()
            if _perception and "perceive_action" in {str(t.get("name")) for t in tools_view if isinstance(t, dict)}:
                tools_guidance = (tools_guidance + "\n\n" + _(
                    "Pour agir sur ce qu'on voit (clic sur un élément perçu) : "
                    "préfère `perceive_action` (voit + agit, aucune référence à écrire). "
                    "Seulement si des outils `[perception]` sont listés ci-dessus."
                )).strip()
        except Exception:
            pass

        skills_text = self._format_candidate_skills(getattr(self, "_candidate_skills", []) or [])

        try:
            from core.prompt_capabilities import target_prompt_flags
            target_flags = target_prompt_flags(self.runtime_state, tools_view)
        except Exception:
            target_flags = {
                "targets_enabled": False,
                "target_selection_enabled": False,
            }
        registry_view = self._get_registry_metadata_view()
        registry_text = self._format_registry_metadata(
            registry_view, targets_enabled=target_flags["targets_enabled"]
        )

        loader = get_prompt_loader()
        if hasattr(self, '_cached_advice') and self._cached_advice is not None:
            advice = self._cached_advice
        else:
            advice = ""
            if hasattr(self.runtime_state, 'learner') and self.runtime_state.learner:
                try:
                    advice = await self.runtime_state.learner.get_advice(
                        entity_types=["Solver"], goal=self.goal
                    )
                    self._cached_advice = advice
                except Exception as e:
                    Logger.error(f"[Solver:{self.id}] Erreur récupération des conseils : {e}")

        try:
            from core.alignment import world_guidance_visible
            _show_world = world_guidance_visible(tools_view)
        except Exception:
            _show_world = True
        try:
            _snapshot = await self._snapshot_world_default() if _show_world else ""
        except Exception:
            _snapshot = ""
        prompt = loader.load(
            "feasibility.md",
            lang=self.runtime_state.language,
            goal=self.goal,
            context=self.context,
            tools="\n".join(formatted_tools),
            tools_guidance=tools_guidance,
            world_guidance=_show_world,
            world_snapshot=_snapshot,
            skills=skills_text,
            similar_missions=similar_missions_context,
            registry=registry_text,
            advice=advice,
            targets_enabled=target_flags["targets_enabled"],
            target_selection_enabled=target_flags["target_selection_enabled"],
        )

        decision: FeasibilityDecision = await self.llm.generate_structured(
            prompt=prompt,
            schema=FeasibilityDecision,
            tag="FeasibilityDecision",
            mission_id=self.id
        )
        return decision

    async def _store_mission_profiles_async(self):
        if not self.signatures:
            return
        try:
            embedding_manager = self.runtime_state.embedding_manager
            if not embedding_manager or not embedding_manager.active_provider:
                Logger.warning(f"[Solver:{self.id}] Aucun provider d'embedding actif, stockage ignoré.")
                return
            store = MissionProfileStore()
            active_model = embedding_manager.active_provider.model_name
            try:
                store.use_embedding_model(active_model)
            except Exception:
                pass
            dimension = embedding_manager.dimension
            root_mission_id = self.runtime_state.current_mission_id or self.id

            for idx, sig in enumerate(self.signatures):
                signature_text = f"{sig.action} {sig.object}"
                embedding = await embedding_manager.embed(signature_text)
                if embedding is None:
                    # Pas de vecteur (fallback incompatible) : ne pas stocker
                    # de trace introuvable (sinon apprentissage sur du vide).
                    Logger.warning(
                        f"[Solver:{self.id}] Vecteur indisponible pour '{signature_text}' : profil ignoré."
                    )
                    continue
                store.insert_profile(
                    mission_id=self.id,
                    signature_text=signature_text,
                    embedding=embedding,
                    action=sig.action,
                    object=sig.object,
                    desired_state=sig.desired_state,
                    signature_index=idx,
                    signature_count=len(self.signatures),
                    embedding_model=active_model,
                    embedding_dimension=dimension,
                    root_mission_id=root_mission_id
                )
            Logger.info(f"[Solver:{self.id}] ✅ {len(self.signatures)} embedding(s) stocké(s) (root={root_mission_id}).")
        except Exception as e:
            Logger.warning(f"[Solver:{self.id}] Échec stockage embeddings : {e}")

    async def validate_plan(
        self,
        plan: Plan,
        child_solver_id: str,
        previous_attempts: Optional[List] = None,
        mission_history_tree: Optional[Any] = None,
        plan_id: Optional[str] = None,
        strategy: Optional[str] = None,
    ):
        root_solver = self._get_root_solver()
        mission_history_tree = mission_history_tree or (root_solver.execution_tree if root_solver else self.execution_tree)
        kwargs = {
            "previous_attempts": previous_attempts,
            "mission_history_tree": mission_history_tree,
            "plan_id": plan_id,
        }
        # Rétro-compatibilité : n'envoyer `strategy` que s'il est fourni, pour
        # ne pas casser un parent qui implémente encore l'ancienne signature.
        if strategy is not None:
            kwargs["strategy"] = strategy
        try:
            return await self.parent.validate_plan(
                plan,
                child_solver_id,
                **kwargs,
            )
        except TypeError as e:
            message = str(e)
            if "strategy" in message and "strategy" in kwargs:
                Logger.warning(
                    f"[Solver:{self.id}] validate_plan : parent sans 'strategy', repli ({e})."
                )
                kwargs.pop("strategy", None)
                return await self.parent.validate_plan(
                    plan, child_solver_id, **kwargs
                )
            if "mission_history_tree" not in message:
                raise
            Logger.warning(
                f"[Solver:{self.id}] validate_plan : repli sur l'appel sans mission_history_tree ({e})."
            )
            kwargs.pop("mission_history_tree", None)
            return await self.parent.validate_plan(
                plan, child_solver_id, **kwargs
            )

    def _last_failed_step_id(self) -> Optional[str]:
        """Id de la dernière étape en échec de la tentative courante (observabilité).

        Sert au `plan.abandoned` : le front cible la branche concernée. None si
        aucune étape n'a échoué (ex : échec avant exécution).
        """
        try:
            for node in reversed(list(getattr(self.current_attempt, "nodes", []) or [])):
                st = getattr(node, "status", None)
                if (st == ExecutionStatus.FAILED
                        or str(getattr(st, "value", st)).lower() == "failed"):
                    return getattr(node, "step_id", None)
        except Exception:
            pass
        return None

    def _get_root_solver(self) -> 'Solver':
        node = self
        while hasattr(node, "goal") and hasattr(node, "depth") and hasattr(node, "id"):
            parent = getattr(node, "parent", None)
            if parent is None or not (hasattr(parent, "goal") and hasattr(parent, "depth") and hasattr(parent, "id")):
                return node
            node = parent
        return self

    def _build_ancestor_chain(self) -> List[Dict[str, Any]]:
        chain = []
        node = self
        while hasattr(node, "goal") and hasattr(node, "depth") and hasattr(node, "id"):
            chain.append({"depth": node.depth, "goal": node.goal, "solver_id": node.id})
            node = getattr(node, "parent", None)
            if node is None:
                break
        chain.reverse()
        return chain

    async def request_depth_extension(self, ancestor_chain: List[Dict[str, Any]], child_solver_id: str) -> bool:
        try:
            return await self.parent.request_depth_extension(ancestor_chain, child_solver_id)
        except TypeError as e:
            Logger.error(
                f"[Solver:{self.id}] request_depth_extension : incompatibilité de version "
                f"détectée ({e}) — extension refusée par prudence plutôt que de planter la mission."
            )
            return False

    def _format_registry_metadata(
        self, registry_view: dict, targets_enabled: bool = False
    ) -> str:
        """Formate la vue des métadonnées du registre pour l'affichage dans un prompt."""
        if not registry_view:
            return _("(registre vide)")
        lines = []
        for key, meta in registry_view.items():
            marker = ""
            if targets_enabled and meta.get("type") == "target":
                kind = str(meta.get("target_kind") or "").strip()
                marker = f" (target {kind})" if kind else " (target)"
            stale = str(meta.get("stale_reason") or "").strip()
            if stale:
                marker += f" [⚠️ {stale}]"
            lines.append(f"- **`$@_{key}`**{marker} : {meta.get('description', '')}")
            lines.append(f"  - Type : {meta.get('type', 'unknown')} | Source : {meta.get('source', 'N/A')}")
            lines.append(f"  - Hint : {meta.get('value_hint', '')}")
        return "\n".join(lines)

    async def report_critical_failure(self, error_context: str, child_solver_id: str):
        await self.parent.report_critical_failure(error_context, child_solver_id)

    async def _emit_stats_snapshot(self) -> None:
        """Photo compteurs en fin de mission (3b) : même contenu que
        `stats.get` global (tokens + troncatures). Journal + paquet
        transport. Zéro comportement, jamais bloquant."""
        try:
            store = getattr(self.runtime_state, "llm_usage", None) or {}
            total = (store.get("total", {}) or {}) if isinstance(store, dict) else {}
            by_mission = (store.get("by_mission", {}) or {}) if isinstance(store, dict) else {}
            trunc = getattr(self.runtime_state, "truncation_count", None)
            trunc_out = dict(trunc) if isinstance(trunc, dict) else ({"__total__": trunc} if trunc else {})
            _wstats = getattr(self.runtime_state, "waiting_stats", None)
            waiting_out = dict(_wstats) if isinstance(_wstats, dict) else {}
            fields = {
                "mission_id": self.id,
                "total": total,
                "by_mission": by_mission,
                "truncations": trunc_out,
                "waiting": waiting_out,
            }
            Logger.event("stats.snapshot", **fields)
            try:
                await self.propagate_event("stats.snapshot", dict(fields))
            except Exception:
                pass
        except Exception:
            pass

    async def execute_tool(self, tool_name: str, arguments: dict) -> str:
        return await self.runtime_state.tools_manager.execute_tool(
            tool_name, arguments, llm=self.llm
        )

    async def propagate_event(self, event_name: str, payload: dict):
        await self.parent.propagate_event(event_name, payload)

    async def process(self, *args, **kwargs) -> Any:
        return await self.run()

    def _emit_attempt_event(
        self, name: str, attempt: Any, reason: str = "", **extra
    ) -> None:
        """Evenement de cycle de vie d'une tentative (observabilite honnete).

        `attempt_started` est emis a la creation de la tentative,
        `attempt_failed` au moment ou son issue est connue (rejet avant
        execution ou echec d'execution). L'ancien nom `mission_retry` etait
        trompeur : il partait au demarrage, pas au retry.
        """
        try:
            failure_class = getattr(attempt, "failure_class", None)
            failure_value = getattr(failure_class, "value", failure_class)
            # P1-8 : distinguer « plan proposé » (attempt_number) de « plan
            # réellement exécuté » (execution_attempt). Un rejet avant action
            # ne consomme pas le budget : l'événement doit le dire, pas le
            # laisser deviner. Mission YouTube : 4 tentatives pour 3 exécutions.
            execution_no = None
            try:
                execution_no = (
                    getattr(self.runtime_state, "execution_markers", {}) or {}
                ).get("execution_attempt")
            except Exception:
                execution_no = None
            non_budget = {
                FailureClass.PLAN_REJECTED_VALIDATION.value,
                FailureClass.PLAN_REJECTED_SUPERVISOR.value,
                FailureClass.USER_CANCELLED.value,
                # Une panne d'infrastructure ne dit rien de la qualité du plan.
                FailureClass.INFRA_FAILURE.value,
            }
            if str(name).endswith("started"):
                counts_toward_budget: Optional[bool] = None
            else:
                explicit = getattr(attempt, "counts_toward_budget", None)
                counts_toward_budget = (
                    bool(explicit) if explicit is not None
                    else str(failure_value or "") not in non_budget
                )
            fields = {
                "solver_id": self.id,
                "attempt_number": getattr(attempt, "attempt_number", None),
                "execution_attempt": execution_no,
                "counts_toward_budget": counts_toward_budget,
                "plan_id": getattr(attempt, "plan_id", None),
                "outcome": getattr(attempt, "outcome", None),
                "failure_class": failure_value,
            }
            if reason:
                fields["reason"] = str(reason)
            for _key, _value in (extra or {}).items():
                fields[str(_key)] = _value
            Logger.event(name, **fields)
        except Exception:
            pass

    def _record_provider_outage(
        self, provider_error: BaseException, attempt_counter: int, fail_history
    ) -> None:
        """Panne fournisseur : échec d'INFRASTRUCTURE, jamais un échec de plan.

        Point d'entrée UNIQUE pour les deux endroits où le fournisseur peut
        tomber — pendant la planification et pendant le jugement de conformité.
        Sans ce partage, le second chemin laissait l'exception sortir de la
        boucle et tuait la mission (mission 2 : 08:57:24, 08:58:05).

        Elle n'est imputée ni au plan ni à la cible ; les disjoncteurs existants
        (quota ×2, infra ×3) s'occupent de l'arrêt propre.
        """
        why = _("Fournisseur IA indisponible : {}").format(provider_error)
        try:
            self.current_attempt.ended_at = time.time()
            self.current_attempt.outcome = "failed"
            self.current_attempt.failure_class = FailureClass.INFRA_FAILURE
            self.current_attempt.failure_reason = why
        except Exception:
            pass
        self._record_failure(fail_history, FailureClass.INFRA_FAILURE, why, 0)
        Logger.warning(
            f"[Solver:{self.id}] 🔌 {why} — tentative {attempt_counter} "
            "classée infrastructure, replanification tentée."
        )
        self.context += _("\n[Échec] {}.").format(why)

    @staticmethod
    def _record_failure(fail_history, failure_class, reason, result_or_material) -> None:
        """Ajoute (signature, matériel) à l'historique d'échecs (pur)."""
        try:
            material = result_or_material
            if not isinstance(material, int):
                material = getattr(result_or_material, "material_success_count", 0) or 0
            tool = ""
            code = ""
            if not isinstance(result_or_material, int) and result_or_material is not None:
                tool = str(getattr(result_or_material, "failed_tool", "") or "")
                code = str(getattr(result_or_material, "error_code", "") or "")
                bundle = getattr(result_or_material, "failure_bundle", None)
                if not code and bundle is not None:
                    if isinstance(bundle, dict):
                        error = bundle.get("error")
                        if isinstance(error, dict):
                            code = str(error.get("code") or "")
                        if not code:
                            code = str(bundle.get("error_code") or "")
                    else:
                        code = str(getattr(bundle, "error_code", "") or "")
            fail_history.append((
                normalize_failure_signature(
                    failure_class, reason, tool=tool, code=code
                ),
                int(material),
            ))
        except Exception:
            fail_history.append((normalize_failure_signature(failure_class, reason), 0))

    @staticmethod
    def _recul_key_for(fail_history, consecutive_supervisor_rejections: int) -> Optional[str]:
        """Clé du recul stratégie (ou None). Pur, testable.

        - convergence_failure : dès le 1er échec (le plan a été exécuté : c'est
          la stratégie qui a échoué, pas la syntaxe du plan).
        - alignment_failure : dès le 1er échec (même raison : relire à
          l'identique ne répare pas un désalignement).
        - execution_failure : après 2 échecs de même classe (comportement historique).
        - plan_rejected : après 2 rejets consécutifs du superviseur (le planner
          n'arrive plus à changer d'approche seul → problème stratégique).
        """
        key: Optional[str] = None
        try:
            if fail_history:
                last = failure_signature_class(fail_history[-1][0])
                if last in ("convergence_failure", "alignment_failure"):
                    key = last
                elif len(fail_history) >= 2:
                    c1 = failure_signature_class(fail_history[-1][0])
                    c2 = failure_signature_class(fail_history[-2][0])
                    if c1 == c2 and c1 in ("execution_failure", "convergence_failure"):
                        key = c1
        except Exception:
            key = None
        if consecutive_supervisor_rejections >= 2:
            key = key or "plan_rejected"
        return key

    def _summarize_retry_progress(self, fail_history, max_allowed) -> str:
        """Résumé pour le juge de rallonge (pur)."""
        lines = [_("Budget standard épuisé : {} exécution(s).").format(max_allowed)]
        try:
            best = max(int(m) for _, m in fail_history)
        except Exception:
            best = 0
        lines.append(_("Meilleur score matériel : {} action(s) réussie(s).").format(best))
        for i, (sig, mat) in enumerate(list(fail_history)[-3:], 1):
            lines.append(f"- Échec {i} : {mat} action(s) matérielle(s), {sig}")
        lines.append(f"But : {self.goal}")
        return "\n".join(lines)

    async def _maybe_extend_budget(self, fail_history, max_allowed) -> bool:
        """Demande UNE rallonge au juge si progrès réel (root seul).

        Jamais sans travail matériel accompli. Échec du juge = refus.
        """
        if getattr(self, "depth", 0) != 0:
            return False
        if not fail_history:
            return False
        try:
            last_mat = int(fail_history[-1][1])
        except Exception:
            last_mat = 0
        if last_mat <= 0:
            return False
        fn = getattr(self.parent, "request_retry_extension", None)
        if fn is None:
            return False
        try:
            granted = await fn(self.id, self._summarize_retry_progress(fail_history, max_allowed))
        except Exception as e:
            Logger.warning(f"[Solver:{self.id}] Rallonge impossible ({e}) — abandon.")
            return False
        if granted:
            Logger.info(f"[Solver:{self.id}] ➕ Rallonge accordée : tentative {max_allowed + 1}.")
        return bool(granted)

    async def _verify_mission_convergence(self, final_result, strict: bool = False) -> tuple:
        """Vérification finale ROOT : le but est-il VRAIMENT atteint ?

        Preuves ÉTIQUETÉES ([RÉPONSE]/[RUM nom]/[MONDE], capées), jamais
        de dump de registre : le juge voyait des métadonnées au lieu de la
        preuve et échouait sur du "tronqué". Juge isolé, PD restreinte
        (registre + monde) pour un éventuel contrôle visuel.
        `strict` (réponse finale sans outil après échecs) : monde frais
        EXIGÉ — snapshot vide/muet = refus (fail-closed, dernière porte
        anti faux-succès). `tool_status` UNKNOWN : aucune étape outil ne
        tourne ici, on ne fabrique pas de OK.
        Échec infra -> on ne tue PAS la mission (fail-open + warning),
        sauf en strict où le silence du monde vaut refus.
        Retour (ok, raison).
        """
        def _done(ok: bool, why: str = "") -> tuple:
            """Mémorise le verdict pour le rapport final (F3)."""
            try:
                self.runtime_state.last_convergence_ok = bool(ok)
                self.runtime_state.last_convergence_reason = str(why or "")
            except Exception:
                pass
            return bool(ok), str(why or "")

        _gaps: List[str] = []
        _perc_proofs: List[str] = []
        try:
            from core.plan_models import ConvergenceDecision
            loader = get_prompt_loader()
            response_text = str(getattr(final_result, "response", "") or "")
            try:
                from core.executor import Executor as _Executor
                _strip = _Executor._strip_tool_prefix
            except Exception:
                def _strip(x):
                    return str(x or "")
            response_text = _strip(response_text)
            evidence_parts = [f"[RÉPONSE] {response_text[:1200]}"] if response_text.strip() else []
            try:
                rum = getattr(self.runtime_state, "mission_rum", None) or {}
                for name in sorted(rum.keys())[:8]:
                    entry = rum.get(name) or {}
                    val = entry.get("value", entry) if isinstance(entry, dict) else entry
                    val = _strip(val)
                    tag = ""
                    try:
                        _att = (entry.get("attempt_no", None) if isinstance(entry, dict) else None)
                        tag = f" t{_att}" if _att is not None else ""
                    except Exception:
                        pass
                    evidence_parts.append(f"[RUM {name}{tag}] {str(val)[:200]}")
            except Exception:
                pass
            try:
                _trail = list(getattr(getattr(self, "executor", None), "_perception_trail", None) or [])
                _reg = getattr(self, "variable_registry", None) or {}
                _budget = 800
                for _vname in reversed(_trail):
                    if _budget <= 0:
                        break
                    _entry = _reg.get(_vname) if isinstance(_reg, dict) else None
                    _v = (_entry.get("value", "") if isinstance(_entry, dict) else "")
                    _v = _strip(_v)
                    if not str(_v).strip():
                        continue
                    _line = f"[PERCEPTION {_vname}] {str(_v)[:200]}"
                    evidence_parts.append(_line)
                    _perc_proofs.append(_line)
                    _budget -= len(_line)
            except Exception:
                pass
            try:
                _warns = []
                try:
                    _runtime = self.runtime_state
                    for _attr in (
                        "perception_warnings_by_solver",
                        "target_warnings_by_solver",
                    ):
                        _store = getattr(_runtime, _attr, None)
                        if isinstance(_store, dict):
                            for _w in (_store.get(self.id, None) or []):
                                _text = str(_w).strip()
                                if _text and _text not in _warns:
                                    _warns.append(_text)
                except Exception:
                    _warns = []
                # A1 : warnings = variable dédiée, HORS du cap `evidence` (jamais tronqués).
                world_warnings = "\n".join(
                    f"[AVERTISSEMENT] Attention, l'executor n'a pas pris en compte cet état du monde : {_w}. Soyez vigilant."
                    for _w in _warns[:5]
                )
            except Exception:
                world_warnings = ""
            _gaps = []
            try:
                # Lacunes (porte déterministe) vs avertissements (juge seul).
                _gaps, plan_gaps = plan_convergence_warnings(
                    self.runtime_state, self.id
                )
            except Exception:
                _gaps, plan_gaps = [], ""
            # Sorties `any` non consommées : avertissement, jamais un échec.
            try:
                _exp_store = getattr(self.runtime_state, "expected_warnings_by_solver", None)
                if isinstance(_exp_store, dict):
                    _exp = [
                        str(w).strip()
                        for w in (_exp_store.get(self.id, None) or [])
                        if str(w).strip()
                    ]
                else:
                    _exp = []
                expected_warnings = "\n".join(f"- {w}" for w in _exp[:5])
            except Exception:
                expected_warnings = ""
            # Porte déterministe (F2) : lacunes acceptées + zéro perception
            # non vide depuis l'acceptation du plan = refus AVANT le juge.
            # Le LLM ignore ces lacunes de façon reproductible ; le trail de
            # perception est remis à zéro à chaque `execute_plan`.
            try:
                _tm_gate = getattr(self.runtime_state, "tools_manager", None)
                _perc_tools = set()
                if _tm_gate is not None and hasattr(_tm_gate, "perception_tool_names"):
                    _perc_tools = set(_tm_gate.perception_tool_names() or set())
            except Exception:
                _perc_tools = set()
            _gap_refusal = gap_convergence_refusal(
                _gaps, _perc_proofs, bool(_perc_tools)
            )
            if _gap_refusal:
                Logger.warning(
                    f"[Solver:{self.id}] ⛔ Convergence refusée sans LLM : "
                    f"{len(_gaps)} lacune(s) non prouvée(s)."
                )
                return _done(False, _gap_refusal)
            if _gaps and not _perc_tools:
                Logger.warning(
                    f"[Solver:{self.id}] Porte de lacunes désactivée : "
                    "aucun outil de perception déclaré par l'hôte."
                )
            evidence = "\n".join(p for p in evidence_parts if p)[:6000]
            try:
                from core.alignment import plan_risk, risk_sentence
                _tm = getattr(self.runtime_state, "tools_manager", None)
                _uncertain = set(_tm.uncertain_tool_names()) if _tm is not None and hasattr(_tm, "uncertain_tool_names") else set()
                _perception = set(_tm.perception_tool_names()) if _tm is not None and hasattr(_tm, "perception_tool_names") else set()
                _executed_tools = []
                try:
                    for _node in getattr(getattr(self, "current_attempt", None), "nodes", []) or []:
                        _tname = getattr(_node, "tool_name", None)
                        if _tname:
                            _executed_tools.append(str(_tname))
                except Exception:
                    pass
                alignment_note = risk_sentence(plan_risk(_executed_tools, _uncertain, _perception))
            except Exception:
                alignment_note = ""
            try:
                from core.alignment import (
                    FINAL_WORLD_SNAPSHOT_CHARS,
                    fetch_world_state_snapshot,
                )
                _final_snapshot = await fetch_world_state_snapshot(
                    self.runtime_state, max_chars=FINAL_WORLD_SNAPSHOT_CHARS)
            except Exception:
                _final_snapshot = ""
            if strict and not _final_snapshot.strip():
                return _done(False, _("Vérification STRICTE : monde frais muet après échecs — réponse finale refusée."))
            _final_desc, _final_expected = _pick_final_criteria(
                self.goal, getattr(getattr(self, "current_attempt", None), "nodes", None))
            prompt = loader.load(
                "convergence.md",
                lang=self.runtime_state.language,
                step_description=_final_desc,
                expected_result=_final_expected,
                actual_result=evidence or _("(aucune preuve textuelle disponible)"),
                tool_status="UNKNOWN",
                alignment_note=alignment_note,
                world_snapshot=_final_snapshot,
                world_warnings=world_warnings,
                plan_gaps=plan_gaps,
                expected_warnings=expected_warnings,
            )
            conv_llm = self.llm
            try:
                conv_llm = self.llm.clone(role_name="convergence")
                engine = getattr(self.runtime_state, "discovery_engine", None)
                if engine is not None:
                    conv_llm.enable_discovery(engine, self, allowed_data_types={"world", "registry"})
                    conv_llm.set_data_context(getattr(self, "variable_registry", None))
            except Exception as e:
                Logger.warning(f"[Solver:{self.id}] Clone convergence impossible ({e}).")
                conv_llm = self.llm
            decision = await conv_llm.generate_structured(
                prompt=prompt,
                schema=ConvergenceDecision,
                tag="ConvergenceDecision",
                mission_id=self.id,
            )
            if getattr(decision, "is_convergent", False):
                return _done(True)
            _reason = str(getattr(decision, "reason", "") or _("But non atteint."))
            _node = _last_real_node(
                getattr(getattr(self, "current_attempt", None), "nodes", None))
            if _node is not None:
                _sid = str(getattr(_node, "step_id", "") or "").strip()
                _sdesc = str(getattr(_node, "description", "") or "").strip()
                _target = (f"{_sid} ({_sdesc})".strip() if _sid else _sdesc)
                if _target:
                    _reason += _(
                        " Étape possiblement concernée : {target}. "
                        "Piste à évaluer : faire évoluer l'approche de cette étape, "
                        "ou ajuster l'attente si le délai semble en cause. "
                        "Cette étape n'est pas nécessairement la cause ; "
                        "remonte aussi le plan si l'indice est ambigu."
                    ).format(target=_target)
            return _done(False, _reason)
        except Exception as e:
            Logger.warning(f"[Solver:{self.id}] Vérification finale impossible ({e}) — mission conservée.")
            return _done(True, "")

    async def _handle_skill_lifecycle_post_execution(self, is_success: bool):
        """
        Évalue la récurrence et orchestre le cycle de vie du Skill Engine à la fin de chaque tâche Solver.
        """
        if not self.signatures:
            return

        try:
            from memory.mission_profile_store import MissionProfileStore
            from core.skills.registry import SkillRegistry
            from core.skills.models import SkillManifest, SkillState, ExecutionEnvironment
            from core.constants import (
                SKILL_DISCOVERY_THRESHOLD,
                SKILL_SHADOW_SUCCESS_THRESHOLD,
                SKILL_SHADOW_MISMATCH_THRESHOLD,
                SKILL_CIRCUIT_BREAKER_MAX_FAILURES
            )
            from core.skills.governance import (
                resolve_skill_governance,
                canonical_skill_id,
                legacy_skill_id,
            )

            def _host_governance() -> dict:
                """Bloc `skill_governance` du manifeste hôte (vide = défauts)."""
                try:
                    hm = getattr(self.runtime_state, "host_manifest", None)
                    if hm is None:
                        return {}
                    if isinstance(hm, dict):
                        return dict(hm.get("skill_governance") or {})
                    return dict(getattr(hm, "skill_governance", None) or {})
                except Exception:
                    return {}

            host_gov = _host_governance()

            profile_store = MissionProfileStore()
            try:
                _mgr2 = getattr(self.runtime_state, "embedding_manager", None)
                _mid2 = getattr(_mgr2, "active_provider_id", None) if _mgr2 else None
                if _mid2:
                    profile_store.use_embedding_model(_mid2)
            except Exception:
                pass
            registry = SkillRegistry()

            # Concaténation de toutes les signatures de l'intention globale
            signature_parts = []
            primary_action = None
            primary_obj = None
            
            for sig in self.signatures:
                action = getattr(sig, "action", "").strip().lower()
                obj = getattr(sig, "object", "").strip().lower()
                if action and obj:
                    if not primary_action:
                        primary_action = action
                        primary_obj = obj
                    signature_parts.append(f"{action} {obj}")
            
            if not signature_parts:
                return
                
            combined_signature_text = ", ".join(signature_parts)
            
            # Embed avec le modèle actif de l'hôte (même espace que la requête).
            # Échec = pas de vecteur (comptage par hash exact uniquement) :
            # jamais de zéros factices, ils se ressemblent tous.
            from core.embedding_service import embed_managed
            embedding = None
            try:
                embedding = await embed_managed(
                    self.runtime_state, combined_signature_text,
                    expect_model=getattr(profile_store, "embedding_model", None))
            except Exception as e:
                Logger.warning(f"[Solver:{self.id}] Échec de l'embedding, comptage par hash uniquement. {e}")
                embedding = None
                
            # 1. Enregistrer le résultat (vectoriel) et obtenir l'ID canonique et le compte
            canonical_profile_id, consecutive_count = profile_store.record_execution_result_vectorial(
                signature_text=combined_signature_text,
                embedding=embedding,
                is_success=is_success,
                action=primary_action,
                object_name=primary_obj
            )
            self.canonical_profile_id = canonical_profile_id
            mission_id = getattr(self.execution_tree, "mission_id", None) if hasattr(self, "execution_tree") else None
            # P3 — IDs neutres `skill.` ; repli lecture seule `desktop.` (migration).
            skill_id = canonical_skill_id(primary_action, primary_obj)
            legacy_id = legacy_skill_id(primary_action, primary_obj)

            if canonical_profile_id != -1 and hasattr(self, "mission_store") and self.mission_store and mission_id:
                self.mission_store.link_episode_to_profile(mission_id, canonical_profile_id)

            # Gouvernance : résolue une fois ici (découverte), re-résolue plus bas
            # avec le niveau du skill dès qu'il existe. Source loggée à chaque fois.
            gov, gov_sources = resolve_skill_governance(
                skill_id, tier="standard", host_governance=host_gov
            )
            Logger.event(
                "skill_governance",
                skill_id=skill_id,
                solver_id=self.id,
                mission_id=mission_id,
                values=gov,
                sources=gov_sources,
            )

            # Émission immédiate et inconditionnelle de l'événement de cycle de vie (Events & HTML)
            lifecycle_payload = {
                "solver_id": self.id,
                "mission_id": mission_id,
                "canonical_profile_id": canonical_profile_id,
                "consecutive_count": consecutive_count,
                "threshold": gov["discovery_threshold"],
                "governance_source": gov_sources.get("discovery_threshold", "defaut"),
                "skill_id": skill_id,
                "is_success": is_success,
                "signature": combined_signature_text,
            }
            Logger.event("skill_lifecycle", **lifecycle_payload)
            if hasattr(self, "propagate_event"):
                await self.propagate_event("skill_lifecycle", lifecycle_payload)

            if is_success and canonical_profile_id != -1:
                Logger.info(f"[Solver:{self.id}] 🎯 Succès enregistré pour profil {canonical_profile_id} (succès consécutifs: {consecutive_count}).")

                existing = registry.get_skill(skill_id) if skill_id else None
                if not existing and legacy_id:
                    legacy_manifest = registry.get_skill(legacy_id)
                    if legacy_manifest:
                        skill_id = legacy_id
                        existing = legacy_manifest
                # Niveau du skill existant (sensibilité figée à la synthèse).
                if existing:
                    gov, gov_sources = resolve_skill_governance(
                        skill_id,
                        tier=getattr(existing, "risk_level", "standard"),
                        host_governance=host_gov,
                    )
                if not existing:
                    # CAS A: Seuil de découverte atteint -> Synthèse & Création Candidate Skill (DRAFT -> SHADOW)
                    if consecutive_count >= gov["discovery_threshold"]:
                        Logger.info(f"[Solver:{self.id}] 🚀 SEUIL DE DÉCOUVERTE ATTEINT ({consecutive_count} >= {gov['discovery_threshold']} succès, source {gov_sources.get('discovery_threshold')}) ! Synthèse du Méta-Plan pour '{skill_id}'.")
                        
                        recent_trees = self.mission_store.get_recent_trees_by_profile_id(canonical_profile_id, limit=SKILL_DISCOVERY_THRESHOLD) if hasattr(self, "mission_store") and self.mission_store else []
                        if not recent_trees and hasattr(self, "execution_tree") and self.execution_tree:
                            tree_dict = self.execution_tree.model_dump(mode="json") if hasattr(self.execution_tree, "model_dump") else (self.execution_tree.to_dict() if hasattr(self.execution_tree, "to_dict") else self.execution_tree)
                            recent_trees = [tree_dict]
                        
                        from core.skills.synthesizer import SkillSynthesizer
                        if hasattr(self, "llm") and self.llm:
                            # Cloner le LLM du Solver pour créer un LLM dédié, vierge et isolé pour la synthèse
                            dedicated_llm = self.llm.clone(role_name="skill_synthesizer")
                            synthesizer = SkillSynthesizer(llm=dedicated_llm)
                            created_manifest = await synthesizer.synthesize(
                                skill_id=skill_id,
                                combined_signature=combined_signature_text,
                                primary_action=primary_action,
                                primary_object=primary_obj,
                                recent_trees=recent_trees,
                                mission_id=mission_id,
                            )
                            if created_manifest:
                                Logger.event(
                                    "skill_created",
                                    skill_id=skill_id,
                                    version=1,
                                    state=SkillState.SHADOW.value,
                                    solver_id=self.id,
                                    mission_id=mission_id,
                                    canonical_profile_id=canonical_profile_id
                                )
                        else:
                            Logger.warning(f"[Solver:{self.id}] Impossible de lancer le Synthesizer : LLM non disponible.")
                else:
                    # CAS B: Le skill existe déjà -> Le Skill Engine gère l'évaluation / shadow avec Aligner de traces
                    active_info = registry.get_active_version(skill_id)
                    if active_info:
                        ver, state, trust = active_info
                        if state == SkillState.SHADOW:
                            # 1. Extraction de la trace réelle exécutée lors de cette mission
                            trace_nodes: List[Dict[str, Any]] = []
                            if hasattr(self, "execution_tree") and self.execution_tree and self.execution_tree.last_attempt:
                                attempt = self.execution_tree.last_attempt
                                raw_nodes = getattr(attempt, "nodes", []) or getattr(getattr(attempt, "execution_graph", None), "nodes", [])
                                for n in raw_nodes:
                                    t_name = getattr(n, "tool_name", None) or (n.get("tool_name") if isinstance(n, dict) else None)
                                    action_val = getattr(n, "action", None) or (n.get("action") if isinstance(n, dict) else None)
                                    t_args = getattr(n, "tool_args", None) or getattr(n, "arguments", None) or (n.get("tool_args") if isinstance(n, dict) else None) or (n.get("arguments") if isinstance(n, dict) else {}) or {}
                                    t_status = getattr(n, "status", "") or (n.get("status") if isinstance(n, dict) else "")
                                    trace_nodes.append({
                                        "tool_name": t_name or action_val or "",
                                        "action": action_val or t_name or "",
                                        "tool_args": t_args if isinstance(t_args, dict) else {},
                                        "status": t_status
                                    })

                            # 2. Récupération du méta-plan de la compétence en Shadow
                            flow_payload = registry.get_flow_payload(skill_id, ver)
                            meta_plan_nodes: List[Dict[str, Any]] = []
                            if isinstance(flow_payload, dict):
                                meta_plan_nodes = (
                                    flow_payload.get("meta_plan") or 
                                    flow_payload.get("plan_nodes") or 
                                    flow_payload.get("nodes") or 
                                    flow_payload.get("steps") or 
                                    []
                                )
                            elif isinstance(flow_payload, list):
                                meta_plan_nodes = flow_payload

                            # 3. Évaluation scientifique de concordance (LCS)
                            from core.skills.aligner import SkillTraceAligner
                            align_res = SkillTraceAligner.evaluate_concordance(
                                observed_trace=trace_nodes,
                                meta_plan=meta_plan_nodes
                            )

                            if align_res.is_aligned:
                                updated_trust = registry.record_run_metric(skill_id, ver, success=True, is_shadow=True)
                                shadow_successes = updated_trust.shadow_validation_count
                                shadow_need = gov["shadow_success_threshold"]
                                Logger.info(
                                    f"[Solver:{self.id}] 🛡️ Concordance Shadow VALIDÉE pour '{skill_id}' v{ver} "
                                    f"({align_res.reason}) - Validation {shadow_successes}/{shadow_need} (source {gov_sources.get('shadow_success_threshold')})."
                                )
                                Logger.event(
                                    "skill_shadow_validated",
                                    skill_id=skill_id,
                                    version=ver,
                                    shadow_successes=shadow_successes,
                                    threshold=shadow_need,
                                    governance_source=gov_sources.get("shadow_success_threshold", "defaut"),
                                    concordance_reason=align_res.reason,
                                    solver_id=self.id,
                                    mission_id=mission_id
                                )
                                if shadow_successes >= shadow_need:
                                    # P1 champion vs challenger : la vN+1 ne prend le pointeur
                                    # que si elle prouve plus que la prod actuelle (+ marge).
                                    champion_trust = None
                                    try:
                                        _cman, _champ = registry.get_active_skill(skill_id)
                                        if _champ is not None and _champ.version != ver:
                                            champion_trust = _champ.trust_profile.trust_score
                                    except Exception:
                                        champion_trust = None
                                    challenger = min(0.95, 0.5 + 0.15 * shadow_successes)
                                    margin = gov["champion_margin"]
                                    if champion_trust is not None and challenger < champion_trust + margin:
                                        Logger.warning(
                                            f"[Solver:{self.id}] 🛡️ Champion gardé : '{skill_id}' v{_champ.version} "
                                            f"(confiance {champion_trust:.2f}) bat v{ver} ({challenger:.2f} + marge {margin})."
                                        )
                                        Logger.event(
                                            "skill_champion_blocked",
                                            skill_id=skill_id,
                                            version=ver,
                                            champion_version=_champ.version,
                                            champion_trust=champion_trust,
                                            challenger_score=challenger,
                                            margin=margin,
                                            solver_id=self.id,
                                            mission_id=mission_id,
                                        )
                                    else:
                                        Logger.info(f"[Solver:{self.id}] 🎉 PROMOTION EN PRODUCTION: Skill '{skill_id}' v{ver} qualifié !")
                                        registry.transition_state(
                                            skill_id=skill_id,
                                            version=ver,
                                            target_state=SkillState.PRODUCTION,
                                            reason=f"Validation shadow réussie avec concordance LCS ({align_res.reason})."
                                        )
                                        Logger.event(
                                            "skill_transition",
                                            skill_id=skill_id,
                                            version=ver,
                                            target_state=SkillState.PRODUCTION.value,
                                            reason=f"Validation shadow réussie avec concordance LCS ({align_res.reason}).",
                                            solver_id=self.id,
                                            mission_id=mission_id
                                        )
                            else:
                                updated_trust = registry.record_run_metric(skill_id, ver, success=True, is_shadow=True, shadow_mismatch=True)
                                mismatches = updated_trust.shadow_mismatch_count
                                mismatch_need = gov["shadow_mismatch_threshold"]
                                Logger.warning(
                                    f"[Solver:{self.id}] ⚠️ Mission réussie mais trace NON CONCORDANTE avec le Méta-Plan Shadow '{skill_id}' v{ver}. "
                                    f"{align_res.reason} -> Mismatches consécutifs: {mismatches}/{mismatch_need} (source {gov_sources.get('shadow_mismatch_threshold')})."
                                )
                                Logger.event(
                                    "skill_shadow_mismatch",
                                    skill_id=skill_id,
                                    version=ver,
                                    shadow_mismatch_count=mismatches,
                                    threshold=mismatch_need,
                                    governance_source=gov_sources.get("shadow_mismatch_threshold", "defaut"),
                                    concordance_reason=align_res.reason,
                                    is_simplification=align_res.is_simplification,
                                    solver_id=self.id,
                                    mission_id=mission_id
                                )

                                if mismatches >= mismatch_need:
                                    Logger.warning(
                                        f"[Solver:{self.id}] 🛑 Seuil d'obsolescence Shadow atteint ({mismatches} >= {SKILL_SHADOW_MISMATCH_THRESHOLD}). "
                                        f"Skill '{skill_id}' v{ver} placé en QUARANTINE."
                                    )
                                    registry.transition_state(
                                        skill_id=skill_id,
                                        version=ver,
                                        target_state=SkillState.QUARANTINE,
                                        reason=f"Obsolescence Shadow: {mismatches} divergences consécutives observées sur missions réussies ({align_res.reason})."
                                    )
                                    Logger.event(
                                        "skill_shadow_stale",
                                        skill_id=skill_id,
                                        version=ver,
                                        target_state=SkillState.QUARANTINE.value,
                                        reason=f"Obsolescence Shadow: {mismatches} divergences consécutives.",
                                        solver_id=self.id,
                                        mission_id=mission_id
                                    )

                                    # Déclenchement automatique immédiat d'une re-synthèse vN+1 sur la base des traces optimales
                                    if consecutive_count >= gov["discovery_threshold"] and hasattr(self, "llm") and self.llm:
                                        Logger.info(f"[Solver:{self.id}] ♻️ Re-synthèse immédiate déclenchée pour '{skill_id}' avec les traces simplifiées.")
                                        recent_trees = self.mission_store.get_recent_trees_by_profile_id(canonical_profile_id, limit=SKILL_DISCOVERY_THRESHOLD) if hasattr(self, "mission_store") and self.mission_store else []
                                        if not recent_trees and hasattr(self, "execution_tree") and self.execution_tree:
                                            tree_dict = self.execution_tree.model_dump(mode="json") if hasattr(self.execution_tree, "model_dump") else (self.execution_tree.to_dict() if hasattr(self.execution_tree, "to_dict") else self.execution_tree)
                                            recent_trees = [tree_dict]
                                        
                                        from core.skills.synthesizer import SkillSynthesizer
                                        dedicated_llm = self.llm.clone(role_name="skill_synthesizer")
                                        synthesizer = SkillSynthesizer(llm=dedicated_llm)
                                        await synthesizer.synthesize(
                                            skill_id=skill_id,
                                            combined_signature=combined_signature_text,
                                            primary_action=primary_action,
                                            primary_object=primary_obj,
                                            recent_trees=recent_trees,
                                            mission_id=mission_id,
                                        )
                        elif state == SkillState.PRODUCTION:
                            # Les métriques d'exécution réelle (succès ou breakout) sont déjà fidèlement
                            # enregistrées par SkillExecutionEngine au moment précis où le skill s'exécute.
                            # On n'enregistre pas de succès aveugle ici pour éviter de masquer un breakout
                            # lorsque la mission a finalement réussi grâce au fallback / retry du Solver.
                            Logger.info(f"[Solver:{self.id}] 📊 Skill en Production '{skill_id}' v{ver} actif pour cette mission.")
                    else:
                        # CAS C: Le skill existe mais aucune version active (ex: QUARANTINE ou RETIRED)
                        if consecutive_count >= gov["discovery_threshold"] and hasattr(self, "llm") and self.llm:
                            Logger.info(f"[Solver:{self.id}] 🚀 Re-synthèse d'une nouvelle version pour le skill sans version active '{skill_id}'.")
                            recent_trees = self.mission_store.get_recent_trees_by_profile_id(canonical_profile_id, limit=SKILL_DISCOVERY_THRESHOLD) if hasattr(self, "mission_store") and self.mission_store else []
                            if not recent_trees and hasattr(self, "execution_tree") and self.execution_tree:
                                tree_dict = self.execution_tree.model_dump(mode="json") if hasattr(self.execution_tree, "model_dump") else (self.execution_tree.to_dict() if hasattr(self.execution_tree, "to_dict") else self.execution_tree)
                                recent_trees = [tree_dict]
                            
                            from core.skills.synthesizer import SkillSynthesizer
                            dedicated_llm = self.llm.clone(role_name="skill_synthesizer")
                            synthesizer = SkillSynthesizer(llm=dedicated_llm)
                            await synthesizer.synthesize(
                                skill_id=skill_id,
                                combined_signature=combined_signature_text,
                                primary_action=primary_action,
                                primary_object=primary_obj,
                                recent_trees=recent_trees,
                                mission_id=mission_id,
                            )

            elif not is_success and canonical_profile_id != -1:
                # ÉCHEC: reset consecutive_successes
                Logger.warning(f"[Solver:{self.id}] ⚠️ Échec enregistré pour profil {canonical_profile_id}. Succès consécutifs réinitialisés à 0.")
                skill_id = canonical_skill_id(primary_action, primary_obj)
                active_info = registry.get_active_version(skill_id)
                if active_info is None and legacy_skill_id(primary_action, primary_obj):
                    active_info = registry.get_active_version(legacy_skill_id(primary_action, primary_obj))
                    if active_info:
                        skill_id = legacy_skill_id(primary_action, primary_obj)
                _tier = "standard"
                try:
                    _man = registry.get_skill(skill_id) if skill_id else None
                    if _man is not None:
                        _tier = getattr(_man, "risk_level", "standard")
                except Exception:
                    pass
                _gov_fb, _gov_fb_src = resolve_skill_governance(skill_id, tier=_tier, host_governance=host_gov)
                if active_info:
                    ver, state, trust = active_info
                    if state == SkillState.PRODUCTION:
                        updated_trust = registry.record_run_metric(
                            skill_id, ver, success=False, breaker_max=_gov_fb["circuit_breaker_max_failures"]
                        )
                        breaker_need = _gov_fb["circuit_breaker_max_failures"]
                        if updated_trust.consecutive_failures >= breaker_need:
                            Logger.error(f"[Solver:{self.id}] 🚨 CIRCUIT BREAKER: Passage de '{skill_id}' v{ver} en QUARANTINE ({updated_trust.consecutive_failures} échecs, seuil {breaker_need} source {_gov_fb_src.get('circuit_breaker_max_failures')}).")
                            registry.transition_state(
                                skill_id=skill_id,
                                version=ver,
                                target_state=SkillState.QUARANTINE,
                                reason=f"{updated_trust.consecutive_failures} échecs consécutifs en production (seuil {breaker_need})."
                            )
                            Logger.event(
                                "skill_transition",
                                skill_id=skill_id,
                                version=ver,
                                target_state=SkillState.QUARANTINE.value,
                                reason=f"{updated_trust.consecutive_failures} échecs consécutifs en production (seuil {breaker_need}).",
                                solver_id=self.id,
                                mission_id=mission_id
                            )
                            # --- PLAFOND RÉPARATIONS (dynamique, jamais en dur) ---
                            repairs_done = registry.count_repairs(skill_id)
                            max_rep = _gov_fb["max_repairs"]
                            if max_rep is not None and repairs_done >= max_rep:
                                Logger.warning(
                                    f"[Solver:{self.id}] 🛑 Plafond réparations atteint pour '{skill_id}' "
                                    f"({repairs_done}/{max_rep}, source {_gov_fb_src.get('max_repairs')}) : RETIRED, rapport humain requis."
                                )
                                registry.transition_state(
                                    skill_id=skill_id,
                                    version=ver,
                                    target_state=SkillState.RETIRED,
                                    reason=f"Plafond de réparations atteint ({repairs_done}/{max_rep}).",
                                )
                                Logger.event(
                                    "skill_retired",
                                    skill_id=skill_id,
                                    version=ver,
                                    repairs_done=repairs_done,
                                    max_repairs=max_rep,
                                    solver_id=self.id,
                                    mission_id=mission_id,
                                )
                            else:
                                # --- LANCEMENT DE L'AUTO-REPARATION ---
                                from core.skills.repair_engine import SkillRepairEngine
                                if hasattr(self, "llm") and self.llm:
                                    # Cloner le LLM du Solver pour créer un LLM dédié, vierge et isolé pour la réparation
                                    dedicated_repair_llm = self.llm.clone(role_name="skill_repair")
                                    repair_engine = SkillRepairEngine(llm=dedicated_repair_llm)
                                    await repair_engine.repair_skill(
                                        skill_id=skill_id,
                                        failed_version=ver,
                                        failure_bundle=getattr(self, "last_failure_bundle", None),
                                        breakout_report=getattr(self, "last_breakout_report", None),
                                        mission_id=mission_id,
                                    )

        except Exception as e:
            Logger.error(f"[Solver:{self.id}] Erreur post-exécution dans _handle_skill_lifecycle_post_execution: {e}")


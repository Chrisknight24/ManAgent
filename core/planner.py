"""
planner.py
==========
Composant d'ingénierie de plan (Stateless).
Hérite désormais de Entity pour bénéficier de l'ID unique et des DataProviders.
Version corrigée : activation explicite de la Progressive Disclosure.
"""

import asyncio
import difflib
import json
from pydantic import ValidationError
from .plan_models import Plan, PlanStep, StepType
from core.llm import Llm
from utils.logger import Logger
import re
from core.prompt_loader import get_prompt_loader
from core.i18n import _
from core.constants import Events, ModelCapabilities, LLM_STRUCTURED_MAX_OUTPUT_TOKENS
from typing import Tuple, List, Optional, Any, Dict, Union
from core.entity import Entity
from core.targets import target_is_live

PLANNER_PD_ENABLED = False


def target_example_context(tools_manager: Any) -> Dict[str, Any]:
    """Variables d'EXEMPLE 3, dérivées du manifeste (aucun nom en dur).

    Le prompt doit montrer un exemple **valide**, pas seulement plausible :

    - `target_producer_tool` : un outil qui déclare `produces` ;
    - `target_source_tool` : un AUTRE outil qui produit des candidates ;
    - `target_consumer_tool` : un outil d'action avec un consommateur ;
    - `target_consumer_args` : ses arguments requis recopiés de SON schéma
      (première valeur `enum` ou `default`), plus son paramètre consommateur
      à `$TARGET`. Aucun argument n'est inventé : un exemple qui nomme un
      paramètre absent du schéma apprend au modèle à mal appeler l'outil.

    Retourne des placeholders d'indirection si le manifeste ne fournit pas la
    capacité : le template reste lisible, sans exemple vide.
    """
    context: Dict[str, Any] = {
        "target_producer_tool": _("<un outil [produces] de OUTILS>"),
        "target_source_tool": _("<un outil hôte qui lit le monde de OUTILS>"),
        "target_consumer_tool": _("<un outil d'action à cible de OUTILS>"),
        "target_consumer_args": {"<paramètre cible>": "$TARGET"},
    }
    if tools_manager is None:
        return context
    try:
        names = list(tools_manager.target_contract_names())
    except Exception:
        return context

    producer_candidates: List[str] = []
    source_candidates: List[str] = []
    consumer_candidates: List[Dict[str, Any]] = []
    tools = getattr(tools_manager, "_tools", {}) or {}
    for name in names:
        try:
            contract = tools_manager.get_target_contract(name)
        except Exception:
            continue
        if contract is None or not getattr(contract, "is_effective", False):
            continue
        producers = tuple(getattr(contract, "producers", ()) or ())
        consumers = sorted(contract.consumer_param_names())
        tool_def = tools.get(name) or {}
        if producers:
            producer_candidates.append(name)
        if any(getattr(p, "mode", "") == "candidates" for p in producers):
            source_candidates.append(name)
        if str(tool_def.get("kind") or "") == "action" and consumers:
            params = tool_def.get("parameters") or {}
            properties = params.get("properties") or {}
            consumer_spec = contract.consumer_for(consumers[0])
            consumer_candidates.append({
                "name": name,
                "param": consumers[0],
                "props": properties,
                "required": params.get("required") or [],
                "size": len(properties),
                # Une action dont la cible est REQUISE est sans ambiguïté une
                # action *sur cible* ; une cible optionnelle (ex. clavier
                # mode=text) peut agir sans cible et ferait un mauvais exemple.
                "target_required": bool(
                    consumer_spec is not None and consumer_spec.required
                ),
            })
    if not producer_candidates:
        return context

    producer_tool = producer_candidates[0]
    context["target_producer_tool"] = producer_tool
    for name in source_candidates:
        if name != producer_tool:
            context["target_source_tool"] = name
            break
    # Exemple le plus court ET valide : d'abord une action dont la cible est
    # requise (mouse plutôt que clavier mode=text), puis l'outil le plus simple.
    for candidate in sorted(
        consumer_candidates,
        key=lambda item: (
            not item["target_required"],
            item["size"],
            item["name"],
        ),
    ):
        if candidate["name"] == producer_tool:
            continue
        example_args: Dict[str, Any] = {}
        for pname in candidate["required"]:
            if pname == candidate["param"]:
                continue
            spec = candidate["props"].get(pname) or {}
            enum = spec.get("enum") if isinstance(spec, dict) else None
            if isinstance(enum, (list, tuple)) and enum:
                example_args[pname] = enum[0]
            elif isinstance(spec, dict) and "default" in spec:
                example_args[pname] = spec["default"]
        example_args[candidate["param"]] = "$TARGET"
        context["target_consumer_tool"] = candidate["name"]
        context["target_consumer_args"] = example_args
        break
    return context


class PlannerRegistryProvider:
    """
    DataProvider pour le Planner – interroge le registre du Solver parent
    via le runtime_state.execution_context.
    """

    def __init__(self, planner: 'Planner'):
        self.planner = planner

    def get_data_type(self) -> str:
        return "registry"

    def get_targets(self) -> List[str]:
        ctx = self.planner.runtime_state.execution_context
        solver_id = ctx.get("solver_id")
        if not solver_id:
            return []
        registry = self.planner.runtime_state.solver_registry.get(solver_id, {}).get("variable_registry", {})
        return list(registry.keys()) if registry else []

    def get_data(self, target: str) -> Any:
        ctx = self.planner.runtime_state.execution_context
        solver_id = ctx.get("solver_id")
        if not solver_id:
            return None
        registry = self.planner.runtime_state.solver_registry.get(solver_id, {}).get("variable_registry", {})
        return registry.get(target, {}).get("value")

    def get_metadata(self, target: str) -> Dict[str, Any]:
        ctx = self.planner.runtime_state.execution_context
        solver_id = ctx.get("solver_id")
        if not solver_id:
            return {}
        registry = self.planner.runtime_state.solver_registry.get(solver_id, {}).get("variable_registry", {})
        info = registry.get(target, {})
        return {
            "description": info.get("description", _("Pas de description")),
            "source": info.get("source", _("Inconnu")),
            "timestamp": info.get("timestamp", "N/A")
        }


# Producteurs internes qui peuvent ancrer une cible. Noms des méta-outils du
# cerveau (pas d'un hôte) : la réparation reste agnostique.
_TARGET_ANCHOR_TOOLS = ("perceive_understand", "perceive_action")
_TARGET_ANCHOR_ARGS = ("target_producer", "target_description")


def _step_target_refs(step: Any) -> List[str]:
    """Références `$@_...` utilisées comme argument `target` d'une étape."""
    try:
        from core.plan_models import parse_tool_args_json
        args = parse_tool_args_json(getattr(step, "tool_args_json", "") or "{}")
    except Exception:
        return []
    if not isinstance(args, dict):
        return []
    refs: List[str] = []

    def _scan(value: Any) -> None:
        if isinstance(value, dict):
            for key, sub in value.items():
                if str(key).lower() == "target" and isinstance(sub, str):
                    match = re.fullmatch(r"\s*(?:\$@_|@\$_)([A-Za-z0-9_-]+)\s*", sub)
                    if match and match.group(1) not in refs:
                        refs.append(match.group(1))
                else:
                    _scan(sub)
        elif isinstance(value, list):
            for sub in value:
                _scan(sub)

    _scan(args)
    return refs


def repair_missing_target_declarations(plan: Plan) -> List[str]:
    """Réparer l'omission mécanique `output_target_name` sur un ancrage.

    Cas réel (mission bureau, tentative 3) : `step_8` ancre une cible via
    `target_producer`/`target_description`, `step_9` la consomme via
    `$@_option_vider`, mais `step_8` n'a pas `output_target_name` -> plan
    rejeté, tentative brûlée, alors que l'intention est non ambiguë.

    Réparation CONSERVATRICE : uniquement si l'alias inconnu est unique ET
    qu'un SEUL ancrage précédent n'a pas encore de nom de sortie. Sinon, on
    ne devine rien et la validation signale l'erreur. Toute réparation est
    rendue visible en avertissement (jamais silencieuse). Fonction pure
    vis-à-vis de l'hôte.
    """
    steps = list(getattr(plan, "steps", []) or [])
    if not steps:
        return []

    anchors: List[tuple] = []
    for position, step in enumerate(steps):
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        if str(getattr(step, "tool_name", "") or "") not in _TARGET_ANCHOR_TOOLS:
            continue
        try:
            from core.plan_models import parse_tool_args_json
            args = parse_tool_args_json(getattr(step, "tool_args_json", "") or "{}")
        except Exception:
            args = {}
        if not isinstance(args, dict):
            continue
        if not any(args.get(name) for name in _TARGET_ANCHOR_ARGS):
            continue
        if str(getattr(step, "output_target_name", "") or "").strip():
            continue
        anchors.append((position, step))

    warnings: List[str] = []
    declared = {
        str(getattr(step, "output_target_name", "") or "").strip()
        for step in steps
    }
    declared.discard("")

    for position, step in enumerate(steps):
        unknown = [ref for ref in _step_target_refs(step) if ref not in declared]
        if len(unknown) != 1:
            continue
        candidates = [
            (pos, anchor)
            for pos, anchor in anchors
            if pos < position
            and not str(getattr(anchor, "output_target_name", "") or "").strip()
        ]
        if len(candidates) != 1:
            continue
        producer = candidates[0][1]
        producer.output_target_name = unknown[0]
        declared.add(unknown[0])
        anchors = [
            (pos, anchor) for pos, anchor in anchors if anchor is not producer
        ]
        warnings.append(
            _("Réparation automatique : l'étape '{}' déclare la cible '{}' "
              "consommée par '{}' (le plan omettait ce nom de sortie).")
            .format(getattr(producer, "id", "?"), unknown[0], getattr(step, "id", "?"))
        )
    return warnings


class Planner(Entity):
    """
    Planner – construit des plans d'action.
    Hérite de Entity.
    """

    def __init__(
        self,
        name: str,
        llm: Llm,
        runtime_state,
        parent: Optional[Entity] = None
    ):
        super().__init__(name=name, role="planner", llm=llm, parent=parent)
        self.runtime_state = runtime_state
        self._cached_advice: Optional[str] = None
        self._last_proposed_plan: Optional[Plan] = None

        if self.llm and (not hasattr(self.llm, "requirement") or self.llm.requirement.role_name == "general"):
            from providers.provider_manager import ModelRequirement
            self.llm.requirement = ModelRequirement.for_planner(
                preferred_provider=self.llm.provider_id if self.llm.provider_id != "auto" else None,
                preferred_model=self.llm.model_id if self.llm.model_id != "auto" else None
            )

        if self.runtime_state.discovery_engine:
            registry_provider = PlannerRegistryProvider(self)
            self.register_data_provider("registry", registry_provider)
            Logger.info(
                _("[Planner:{name}] DataProvider 'registry' enregistré (via contexte d'exécution).")
                .format(name=self.name)
            )

            if PLANNER_PD_ENABLED:
                if not self.llm._discovery_enabled:
                    self.llm.enable_discovery(self.runtime_state.discovery_engine, self)
                    Logger.info(
                        _("[Planner:{name}] Progressive Disclosure activée.")
                        .format(name=self.name)
                    )
            else:
                Logger.debug(
                    f"[Planner:{self.name}] Progressive Disclosure désactivée pour cette entité "
                    f"(PLANNER_PD_ENABLED=False)."
                )

    def get_data_providers(self) -> Dict[str, Any]:
        """Retourne les DataProviders du Planner (exclut rigoureusement 'skills')."""
        providers = super().get_data_providers()
        providers.pop("skills", None)
        return providers

    async def process(self, *args, **kwargs) -> Plan:
        goal = kwargs.get("goal", args[0] if args else "")
        context = kwargs.get("context", args[1] if len(args) > 1 else "")
        strategy = kwargs.get("strategy", args[2] if len(args) > 2 else "")
        variable_registry = kwargs.get("variable_registry", args[3] if len(args) > 3 else {})
        candidate_skills = kwargs.get("candidate_skills", args[4] if len(args) > 4 else None)
        enable_world_pd = kwargs.get("enable_world_pd", args[5] if len(args) > 5 else False)
        return await self.propose_plan(goal, context, strategy, variable_registry, candidate_skills=candidate_skills, enable_world_pd=enable_world_pd)

    async def propose_plan(
        self,
        goal: str,
        context: str,
        strategy: str,
        variable_registry: dict,
        candidate_skills: Optional[Union[List[Dict[str, Any]], str]] = None,
        enable_world_pd: bool = False,
        previous_failures: str = "",
    ) -> Plan:
        # Reset AVANT tout await : si la génération ou la validation échoue,
        # `_last_proposed_plan` doit décrire CE plan-là (ou None), jamais un
        # plan périmé d'une tentative précédente. C'est ce champ que le Solver
        # relit pour afficher le plan rejeté dans le feedback de retry (F1).
        self._last_proposed_plan = None
        if hasattr(self.runtime_state, 'orchestrator') and self.runtime_state.orchestrator:
            await self.runtime_state.orchestrator.propagate_event(Events.STATUS_UPDATE, {"message": "planning"})
        Logger.info("[Planner] 🧠 Traduction de la stratégie en plan d'action structuré...")

        fallback_msg = "Aucun conseil historique ou sémantique pertinent disponible pour cette tâche."
        if self._cached_advice is None:
            self._cached_advice = fallback_msg
            if hasattr(self.runtime_state, 'learner') and self.runtime_state.learner:
                try:
                    advice_result = await self.runtime_state.learner.get_advice(
                        entity_types=["Planner", "Executor", "TargetResolver"], goal=goal
                    )
                    if advice_result:
                        self._cached_advice = advice_result
                except Exception as e:
                    Logger.error(f"[Planner] Erreur récupération des conseils : {e}")
                    self._cached_advice = fallback_msg
        advice = self._cached_advice
        if advice:
            Logger.info(f"[Planner] 💡 Conseil injecté ({len(advice)} caractères).")

        tools_view = await self.runtime_state.tools_manager.get_tools_view()
        try:
            from core.alignment import world_guidance_visible
            show_world_guidance = world_guidance_visible(tools_view)
        except Exception:
            show_world_guidance = True
        try:
            from core.prompt_capabilities import target_prompt_flags
            target_flags = target_prompt_flags(self.runtime_state, tools_view)
        except Exception:
            target_flags = {
                "targets_enabled": False,
                "target_selection_enabled": False,
            }

        # P-D (GO 03/11) : EXEMPLE 3 du prompt reçoit les VRAIS noms d'outils
        # cibles, lus depuis le manifeste hôte au moment du rendu. Agnostique
        # par construction : aucun nom d'hôte codé en dur, ses cartes d'outils
        # (contrats 'produces' / consommateur) font foi. Sans capacité, le
        # helper rend des placeholders d'indirection (même style qu'EXEMPLE 1).
        target_example = target_example_context(
            getattr(self.runtime_state, "tools_manager", None)
            if target_flags["targets_enabled"] else None
        )
        # Monde vivant : UNIQUEMENT en retry (premier passage inchangé :
        # rapide, pas cher). Le solver active après le 1er échec.
        if enable_world_pd and self.runtime_state.discovery_engine:
            try:
                from core.discovery.providers.world_provider import WorldProvider
                self.register_data_provider("world", WorldProvider(self.runtime_state))
                if self.llm and not self.llm._discovery_enabled:
                    self.llm.enable_discovery(self.runtime_state.discovery_engine, self)
                Logger.info(
                    _("[Planner:{name}] Monde vivant exposé (retry seul).")
                    .format(name=self.name)
                )
            except Exception as e:
                Logger.warning(f"[Planner:{self.name}] World PD indisponible : {e}")
        loader = get_prompt_loader()

        skills_text = ""
        if candidate_skills:
            if isinstance(candidate_skills, str):
                skills_text = candidate_skills
            elif isinstance(candidate_skills, list):
                lines = []
                for idx, sk in enumerate(candidate_skills, 1):
                    if isinstance(sk, dict):
                        s_id = sk.get("skill_id", "")
                        desc = sk.get("description", "")
                        ver = sk.get("version", 1)
                        trust = sk.get("trust_score", 1.0)
                        preconds = sk.get("preconditions", [])
                        postconds = sk.get("postconditions", [])
                        
                        lines.append(f"{idx}. Skill ID : `{s_id}` (v{ver}, Score Confiance : {trust:.2f})")
                        lines.append(f"   Description : {desc}")
                        if preconds:
                            pre_str = ", ".join([str(p.get("description") if isinstance(p, dict) else p) for p in preconds])
                            lines.append(f"   ⚡ Préconditions : {pre_str}")
                        if postconds:
                            post_str = ", ".join([str(p.get("description") if isinstance(p, dict) else p) for p in postconds])
                            lines.append(f"   🎯 Postconditions : {post_str}")
                    else:
                        lines.append(f"{idx}. {sk}")
                skills_text = "\n".join(lines)

        enriched_registry = {}
        target_registry = getattr(self.runtime_state, "target_registry", None)
        for name, info in (variable_registry or {}).items():
            if info.get("type") == "target" and not target_is_live(
                target_registry, info.get("value")
            ):
                continue
            enriched_registry[name] = {
                "description": info.get("description", ""),
                "timestamp": info.get("timestamp", "N/A"),
                "source": info.get("source", "N/A"),
            }
            if target_flags["targets_enabled"] and info.get("type") == "target":
                enriched_registry[name]["type"] = "target"

        # --- PRÉPARATION DES MODALITÉS GÉRÉES / DYNAMIQUES POUR LE PLANIFICATEUR ---
        supported_modalities = []
        unsupported_modalities = []
        
        modalities_def = {
            "audio": {
                "capability": ModelCapabilities.AUDIO,
                "formats": ["MP3", "WAV", "OGG", "M4A", "FLAC"],
                "name": "audio (fichiers audio, voix)",
            },
            "video": {
                "capability": ModelCapabilities.VIDEO,
                "formats": ["MP4", "MKV", "AVI", "MOV"],
                "name": "vidéo (fichiers vidéo, flux)",
            },
            "vision": {
                "capability": ModelCapabilities.VISION,
                "formats": ["PNG", "JPG", "JPEG", "WEBP", "GIF"],
                "name": "vision (images, photos, captures d'écran)",
            }
        }
        
        for mod_key, mod_info in modalities_def.items():
            has_cap = False
            if self.llm.provider_manager.get_model_metadata(self.llm.model_id) is not None:
                has_cap = self.llm.provider_manager.has_model_capability(self.llm.model_id, mod_info["capability"])
            
            info_dict = {
                "name": mod_info["name"],
                "formats": ", ".join(mod_info["formats"])
            }
            if has_cap:
                supported_modalities.append(info_dict)
            else:
                unsupported_modalities.append(info_dict)

        try:
            from core.alignment import fetch_world_state_snapshot
            _plan_snapshot = await fetch_world_state_snapshot(
                self.runtime_state, projection="planner")
        except Exception:
            _plan_snapshot = ""
        prompt = loader.load(
            "planner.md",
            lang=self.runtime_state.language,
            goal=goal,
            context=context,
            strategy=strategy,
            previous_failures=previous_failures or "",
            world_guidance=show_world_guidance,
            world_snapshot=_plan_snapshot,
            variable_registry=enriched_registry,
            tools=tools_view,
            skills=skills_text,
            advice=advice,
            model_id=self.llm.model_id,
            supported_modalities=supported_modalities,
            unsupported_modalities=unsupported_modalities,
            targets_enabled=target_flags["targets_enabled"],
            target_selection_enabled=target_flags["target_selection_enabled"],
            **target_example,
        )

        proposed_plan: Plan = await self.llm.generate_structured(
            prompt=prompt,
            schema=Plan,
            tag="Plan",
            # P-E (GO 03/11) : PLANNER_PD_ENABLED est désormais le vrai gate
            # de l'entité. Jusqu'ici il ne commandait que l'enregistrement du
            # DataProvider : l'injection `discovery_injection.md` (4,25 Ko)
            # partait quand même sur les retries (enable_world_pd, attempt>1)
            # — incohérence confirmée sur les runs 31/10 (PD sur 4/6 calls
            # Plan avec flag désactivé).
            with_discovery=bool(enable_world_pd and PLANNER_PD_ENABLED),
            max_output_tokens=LLM_STRUCTURED_MAX_OUTPUT_TOKENS
        )

        try:
            plan_json = proposed_plan.model_dump_json(indent=2)
            Logger.debug(f"[Planner] Plan généré :\n{plan_json}")
        except Exception as e:
            Logger.warning(f"[Planner] Impossible de logger le plan : {e}")

        self._last_proposed_plan = proposed_plan
        if not proposed_plan.steps:
            raise ValueError(_("Le plan généré par le LLM est structurellement valide mais ne contient aucune étape."))

        Logger.info(f"[Planner] ✅ Plan structuré reçu avec {len(proposed_plan.steps)} étapes.")

        repair_warnings = repair_missing_target_declarations(proposed_plan)
        is_valid, warnings = self._validate_plan(proposed_plan, variable_registry)
        warnings = list(repair_warnings) + list(warnings)
        if not is_valid:
            raise ValueError(_("Plan invalide :\n") + "\n".join(warnings))
        elif warnings:
            Logger.warning(f"[Planner] ⚠️ Plan valide avec warnings : {', '.join(warnings)}")

        return proposed_plan

    def _validate_plan(self, plan: Plan, variable_registry: dict = None) -> Tuple[bool, List[str]]:
        known_vars = set(variable_registry.keys()) if variable_registry else set()
        # Normalisation symétrique pour les variables héritées
        for var in list(known_vars):
            if var.startswith("bool_"):
                known_vars.add("data_" + var[5:])
            elif var.startswith("data_"):
                known_vars.add("bool_" + var[5:])

        errors = []
        warnings = []
        all_steps_by_id = {step.id: step for step in plan.steps}
        # Les noms déclarés PAR LE PLAN COURANT peuvent légitimement réutiliser
        # un alias hérité du registre (tentative précédente). Sinon une cible
        # re-déclarée (`zone_bureau`, `desktop_empty_area`, ...) était traitée
        # comme une collision dure -> plan rejeté, tentative brûlée.
        declared_targets_in_plan: set = set()
        try:
            from core.plan_validator import find_duplicate_step_ids
            _dup_ids = find_duplicate_step_ids(plan)
        except Exception:
            _dup_ids = []
        if _dup_ids:
            errors.append(
                _("Identifiants d'étape dupliqués : {ids}. Chaque étape doit avoir un id unique (les ids servent de nom de variable : $@_data_<id>, $@_bool_<id>).")
                .format(ids=", ".join(_dup_ids))
            )
        steps_seen_so_far = set()
        # Pistes de correction : (variable demandée, variables connues à ce point).
        # Le feedback doit montrer la sortie, pas seulement l'erreur, sinon un
        # modèle faible rejoue la même variable inconnue en boucle.
        unknown_hints = []
        # Références exécutables inconnues : var -> [step_ids consommateurs].
        # Regroupées en UNE piste après la boucle (P1.3).
        unknown_refs: Dict[str, List[str]] = {}
        unknown_target_refs: set = set()

        def _produced_names(st) -> set:
            """Noms produits par une étape (pour exempter sa propre prose)."""
            names = {f"bool_{st.id}", f"data_{st.id}"}
            if getattr(st, "output_variable_name", None):
                out_name = st.output_variable_name
                clean = re.sub(r'^(bool_|data_)+', '', out_name)
                names.update({out_name, clean, f"bool_{clean}", f"data_{clean}"})
            return names

        def _collect_used(*fields) -> set:
            used = set()
            for field in fields:
                if field:
                    matches = re.findall(r'(?:\$@_|@\$_)([a-zA-Z0-9_-]+)', str(field))
                    used.update(matches)
            return used

        def _used_as_target_arg(st, raw_var: str) -> bool:
            """Vrai si la référence inconnue alimente un argument nommé 'target'."""
            try:
                from core.plan_models import parse_tool_args_json
                args = parse_tool_args_json(getattr(st, "tool_args_json", "") or "{}")
                if not isinstance(args, dict):
                    return False
            except Exception:
                return False
            wanted = {f"$@_{raw_var}", f"@$_{raw_var}"}

            def _scan(value) -> bool:
                if isinstance(value, dict):
                    for key, sub in value.items():
                        if (str(key).lower() == "target"
                                and isinstance(sub, str) and sub.strip() in wanted):
                            return True
                        if _scan(sub):
                            return True
                elif isinstance(value, list):
                    return any(_scan(sub) for sub in value)
                return False

            return _scan(args)

        def _check_var(raw_var: str, known: set, step, step_idx: int, is_prose: bool = False) -> None:
            # Doctrine : exécutable (execute_if, args) = rigide (erreur, ça planterait).
            # Prose (description, response_text, step_context) = souple (avertissement
            # seul, jamais un rejet — un rejet coûte une tentative pour un doute de style).
            dest = warnings if is_prose else errors
            clean_root = re.sub(r'^(bool_|data_)+', '', raw_var)
            is_bool_ref = raw_var.startswith("bool_")
            is_data_ref = raw_var.startswith("data_")
            canonical_var = f"bool_{clean_root}" if is_bool_ref else (f"data_{clean_root}" if is_data_ref else raw_var)
            var = canonical_var

            is_available = False
            if raw_var in known or canonical_var in known:
                is_available = True
            elif clean_root in known:
                # Nom nu légitime : `output_variable_name` ou `output_target_name`
                # déclaré tel quel par une étape antérieure.
                is_available = True
            elif is_prose and clean_root in all_steps_by_id and clean_root in steps_seen_so_far:
                # Prose SEULEMENT : tolérance de style, jamais un canal exécutable.
                # `$@_step_7` nu n'existe pas à l'exécution (seuls `bool_<id>` /
                # `data_<id>` sont auto-publiés) : le Supervisor le refuse, donc
                # le Planner doit le refuser aussi (F2).
                is_available = True

            if not is_available:
                # Vérifier si la variable fait référence à une étape connue
                matched_step_id = None
                if clean_root in all_steps_by_id:
                    matched_step_id = clean_root

                # Vérifier si elle correspond à l'output_variable_name d'une étape future
                future_step = None
                for future_idx in range(step_idx + 1, len(plan.steps)):
                    cand_step = plan.steps[future_idx]
                    if cand_step.output_variable_name:
                        out_name = cand_step.output_variable_name
                        cand_clean = re.sub(r'^(bool_|data_)+', '', out_name)
                        if clean_root == cand_clean or var == out_name:
                            future_step = cand_step
                            break

                if matched_step_id:
                    target_step = all_steps_by_id[matched_step_id]
                    if target_step.type == StepType.DIRECT_ANSWER:
                        dest.append(
                            _("L'étape '{}' tente d'utiliser la variable '{}' associée à l'étape '{}' de type 'direct_answer' (les réponses directes ne produisent pas de données pour d'autres étapes).")
                            .format(step.id, var, matched_step_id)
                        )
                    elif matched_step_id not in steps_seen_so_far:
                        dest.append(
                            _("L'étape '{}' tente d'utiliser la variable '{}' provenant de l'étape future '{}' (erreur de causalité : l'étape n'a pas encore été exécutée).")
                            .format(step.id, var, matched_step_id)
                        )
                    elif not (is_bool_ref or is_data_ref):
                        # `$@_step_2` nu : ce canal n'existe pas (seuls
                        # `bool_<id>` / `data_<id>` sont auto-publiés). Nommer
                        # le bon canal évite une tentative brûlée (F2).
                        dest.append(
                            _("L'étape '{}' référence '{}' sans préfixe : ce nom n'existe pas. Écrivez '{}' pour la valeur ou '{}' pour le succès de l'étape '{}'.")
                            .format(
                                step.id, var,
                                f"$@_data_{matched_step_id}",
                                f"$@_bool_{matched_step_id}",
                                matched_step_id,
                            )
                        )
                    else:
                        dest.append(
                            _("L'étape '{}' tente d'utiliser la variable '{}' issue de l'étape '{}' qui n'a pas produit de données valides.")
                            .format(step.id, var, matched_step_id)
                        )
                elif future_step:
                    dest.append(
                        _("L'étape '{}' tente d'utiliser la variable '{}' issue de l'étape future '{}' (erreur de causalité temporelle).")
                        .format(step.id, var, future_step.id)
                    )
                else:
                    if is_prose:
                        # Prose : avertissement seul, jamais un rejet.
                        dest.append(
                            _("L'étape '{}' mentionne la variable inconnue '{}' qui n'a été produite par aucune étape antérieure ni par le contexte.")
                            .format(step.id, var)
                        )
                    else:
                        # Référence exécutable inconnue : regroupée en une seule
                        # piste après la boucle (pas un mur de texte répété).
                        unknown_refs.setdefault(var, [])
                        if step.id not in unknown_refs[var]:
                            unknown_refs[var].append(step.id)
                        if _used_as_target_arg(step, raw_var):
                            unknown_target_refs.add(var)
                        else:
                            # Pas de piste « Vouliez-vous dire » pour une cible :
                            # le message « Cibles non déclarées » ci-dessous est
                            # le bon, et `difflib` enverrait vers `$@_data_step_N`
                            # (mauvais canal, tentative brûlée).
                            unknown_hints.append((var, sorted(set(known))))

        for step_idx, step in enumerate(plan.steps):
            # 1. Champs exécutables : antériorités seules (strict, erreur = rejet).
            for raw_var in _collect_used(step.execute_if, step.tool_args_json):
                _check_var(raw_var, known_vars, step, step_idx, is_prose=False)
            # 1b. Prose : sa propre sortie = déclaration, pas usage. Souple :
            # variable inconnue dans le texte = avertissement seul, jamais un rejet.
            prose_known = set(known_vars) | _produced_names(step)
            for raw_var in _collect_used(step.response_text, step.step_context, step.description):
                _check_var(raw_var, prose_known, step, step_idx, is_prose=True)

            # 3. Enregistrer les variables produites par cette étape
            steps_seen_so_far.add(step.id)

            if step.type in [StepType.TOOL_CALL, StepType.ABSTRACT_TASK]:
                known_vars.add(f"bool_{step.id}")
                known_vars.add(f"data_{step.id}")

            if step.output_variable_name:
                out_name = step.output_variable_name
                clean_out_root = re.sub(r'^(bool_|data_)+', '', out_name)
                known_vars.add(out_name)
                known_vars.add(clean_out_root)
                known_vars.add(f"bool_{clean_out_root}")
                known_vars.add(f"data_{clean_out_root}")

            target_name = getattr(step, "output_target_name", None)
            if target_name and str(target_name).strip():
                target_name = str(target_name).strip()
                if target_name in declared_targets_in_plan:
                    errors.append(
                        _("L'étape '{}' déclare une cible '{}' qui entre en collision "
                          "avec un nom déjà déclaré dans CE plan.").format(step.id, target_name)
                    )
                declared_targets_in_plan.add(target_name)
                known_vars.add(target_name)

            # 4. Vérifications d'intégrité tool_args_json
            if step.type == StepType.TOOL_CALL and step.tool_args_json:
                # P-B (GO 03/11) : le parseur tolérant rattrape les cas bénins
                # (fence de code, commentaire traîne, échappement invalide) ;
                # le rejet n'est plus réservé qu'à l'irrécupérable, avec le
                # texte fautif (sinon le modèle réécrit la même traîne).
                from core.plan_models import parse_tool_args_json
                args = parse_tool_args_json(step.tool_args_json)
                if args is None:
                    _raw_args = step.tool_args_json.strip() if isinstance(step.tool_args_json, str) else ""
                    _snippet = _raw_args if len(_raw_args) <= 80 else (_raw_args[:80] + "…")
                    errors.append(
                        _("L'étape '{}' a des args illisibles. Texte fautif : {}")
                        .format(step.id, _snippet)
                    )
                if isinstance(args, dict):
                    forbidden_keys = ["output_variable_name", "output_var", "var_name", "variable_name"]
                    for key in forbidden_keys:
                        if key in args:
                            errors.append(
                                _("L'étape '{}' définit '{}' dans tool_args_json, ce qui est interdit. "
                                "Utilisez uniquement le champ output_variable_name de l'étape pour nommer des variables.")
                                .format(step.id, key)
                            )
                            break

        try:
            from core.plan_validator import find_target_plan_problems
            runtime_state = getattr(self, "runtime_state", None)
            tools_mgr = getattr(runtime_state, "tools_manager", None)
            errors.extend(find_target_plan_problems(plan, tools_mgr))
        except Exception as e:
            warnings.append(
                _("Validation des cibles indisponible : {err}").format(err=e)
            )

        if unknown_refs:
            refs_txt = ", ".join(
                f"$@_{var} ({', '.join(sorted(set(sids))[:4])})"
                for var, sids in list(unknown_refs.items())[:8]
            )
            errors.append(
                _("Références inconnues : {refs}. Aucune étape antérieure ne produit ces noms.")
                .format(refs=refs_txt)
            )
        if unknown_target_refs:
            # Indice émis UNE seule fois, quel que soit le nombre de cibles.
            errors.append(
                _("Cibles non déclarées : {vars}. Ces variables alimentent l'argument 'target' : déclarez chaque cible via 'output_target_name' sur l'étape qui la crée (outil producteur), et non via 'output_variable_name'.")
                .format(vars=", ".join(f"$@_{v}" for v in sorted(unknown_target_refs)[:8]))
            )

        if unknown_hints:
            # UNE piste groupée : liste des variables disponibles une seule fois,
            # puis les suggestions par variable. Pas de bloc répété par référence.
            grouped: Dict[str, List[str]] = {}
            for bad_var, known_list in unknown_hints:
                grouped.setdefault(bad_var, known_list)
            first_known = next(iter(grouped.values())) if grouped else []
            available = ", ".join(f"$@_{k}" for k in first_known[:10])
            parts = [
                _("Variables disponibles à ce point : {available}.").format(
                    available=available or _("(aucune — produisez d'abord une étape)"))
            ]
            guesses = []
            for bad_var, known_list in grouped.items():
                suggestions = difflib.get_close_matches(bad_var, known_list, n=2, cutoff=0.6)
                if suggestions:
                    guesses.append(
                        f"$@_{bad_var} → " + " / ".join(f"$@_{s}" for s in suggestions)
                    )
            if guesses:
                parts.append(
                    _("Vouliez-vous dire : {guess} ?").format(guess=" ; ".join(guesses)))
            errors.append(" ".join(parts))

        if not errors:
            return True, warnings
        return False, errors

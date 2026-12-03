"""
tools_manager.py
================
Gestionnaire des outils (externes et internes).
Hérite de Entity pour bénéficier de l'ID unique et des DataProviders.
Peut utiliser un LLM (passé en paramètre) pour interpréter des requêtes en langage naturel.
"""
import os
import json
import time
import inspect
import asyncio
import re
from typing import Dict, Any, List, Optional, Callable
from core.entity import Entity
try:
    from core.llm import Llm
except Exception:
    class Llm:
        pass
from utils.logger import Logger
from core.i18n import _
from core.prompt_loader import get_prompt_loader
try:
    from core.tools_models import ToolDecision
except Exception:
    class ToolDecision:
        pass
from core.constants import Events
from core.host_manifest import HostManifest
from core.target_contract import (
    TargetContract,
    lint_target_payload,
    parse_target_contract,
)


class ToolsManager(Entity):
    """
    Gestionnaire central des outils.
    - Outils externes : déclarés par le frontend (C++), utilisés par le Planner.
    - Outils internes : exécutés par le ToolsManager lui-même (extraction JSON, analyse, etc.).
    Peut utiliser un LLM (passé en paramètre) pour interpréter les requêtes en langage naturel.
    """

    def __init__(
        self,
        name: str = "tools_manager",
        llm: Optional[Llm] = None,
        parent: Optional[Entity] = None,
        runtime_state=None
    ):
        super().__init__(name=name, role="Tool Registry & Validator", llm=llm, parent=parent)
        self.runtime_state = runtime_state
        self._host_manifest: Optional[HostManifest] = None
        self._tools: Dict[str, Dict] = {}
        self._target_contracts: Dict[str, TargetContract] = {}
        self._tool_handlers: Dict[str, Callable] = {}
        self._internal_tool_handlers: Dict[str, Callable] = {}
        self._internal_tools_metadata: Dict[str, Dict] = {}
        self._prompt_loader = get_prompt_loader()

        self._register_default_internal_tools()

    def set_host_manifest(self, manifest: HostManifest):
        """Définit le manifeste de l'hôte pour la validation dynamique et l'agnosticisme."""
        self._host_manifest = manifest

    # =====================================================
    # OUTILS INTERNES (défauts)
    # =====================================================

    def _register_default_internal_tools(self):
        try:
            from tools.internal_tools import (
                extract_json_value,
                llm_analyze_data,
                llm_analyze_multi_data,
                execute_skill_tool,
                perceive_understand,
                perceive_action,
            )

            self.register_internal_tool(
                name="extract_json_value",
                handler=extract_json_value,
                description=_(
                    "Extrait une valeur d'un objet JSON stocké dans une variable du registre. "
                    "Le paramètre 'data' doit être le NOM de la variable (ex: 'data_file_read' ou '$@_data_file_read'), "
                    "et non sa valeur brute. "
                    "Utilisez 'key' pour une extraction directe par clé, ou 'path' pour un chemin pointé."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "data": {"type": "string", "description": "Nom de la variable contenant le JSON"},
                        "key": {"type": "string", "description": "Clé à extraire"},
                        "path": {"type": "string", "description": "Chemin pointé (prioritaire sur key)"}
                    },
                    "required": ["data"]
                },
                capabilities=["extraire des valeurs depuis un JSON"],
                kind="utility",
            )

            self.register_internal_tool(
                name="llm_analyze_data",
                handler=llm_analyze_data,
                description=_(
                    "Analyse une donnée (JSON, CSV, texte, code) ou un fichier multimédia/visuel (image, photo, capture d'écran, schéma, document PDF, vidéo) à l'aide d'un LLM multimodal (vision & texte). "
                    "Requiert 'source' (nom de la variable ou de l'asset, ex: 'data_image_asset', 'files://photo.png') et 'query' (question ou instruction d'analyse en langage naturel). "
                    "Optionnels : 'from_line' et 'to_line' pour analyser une plage spécifique dans un fichier/texte volumineux. "
                    "Retourne le résultat détaillé de l'analyse dans 'data'. "
                    "N'utilisez cet outil QUE pour UNE SEULE variable : si la requête porte sur "
                    "DEUX variables ou plus (comparaison, cohérence, calcul croisé...), utilisez "
                    "'llm_analyze_multi_data' à la place."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "description": "Nom de la variable ou URI de l'asset contenant les données, l'image ou le document"},
                        "query": {"type": "string", "description": "Question ou consigne d'analyse en langage naturel"},
                        "from_line": {"type": "integer", "description": "Ligne de début optionnelle pour forage/découpage progressif"},
                        "to_line": {"type": "integer", "description": "Ligne de fin optionnelle pour forage/découpage progressif"}
                    },
                    "required": ["source", "query"]
                },
                capabilities=[
                    "analyser des données textuelles, structurées et du code",
                    "analyser le contenu d'une image, photo, capture d'écran ou schéma visuel avec un LLM multimodal (vision)",
                    "analyser des documents PDF et pièces jointes multimédias",
                    "effectuer de la reconnaissance visuelle, OCR et extraction sur des images"
                ],
                kind="perception",
            )

            self.register_internal_tool(
                name="llm_analyze_multi_data",
                handler=llm_analyze_multi_data,
                description=_(
                    "Analyse CONJOINTE de plusieurs variables à l'aide d'un LLM : comparaison, "
                    "cohérence, calcul croisé entre DEUX variables ou plus. "
                    "Requiert 'sources' (liste d'AU MOINS DEUX noms de variables) et 'query' "
                    "(question en langage naturel portant sur l'ensemble des sources). "
                    "N'utilisez PAS cet outil pour une seule variable : dans ce cas, utilisez "
                    "'llm_analyze_data' à la place."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "sources": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                            "description": "Liste des noms de variables à analyser conjointement (au moins 2)"
                        },
                        "query": {"type": "string", "description": "Question en langage naturel portant sur l'ensemble des sources"}
                    },
                    "required": ["sources", "query"]
                },
                capabilities=[
                    "comparer plusieurs variables entre elles",
                    "analyser conjointement plusieurs sources de données",
                    "calculer une différence ou une cohérence entre deux variables ou plus"
                ],
                kind="perception",
            )

            self.register_internal_tool(
                name="execute_skill",
                handler=execute_skill_tool,
                description=_(
                    "Exécute un Skill composite ManAgent (méta-outil déterministe pré-qualifié). "
                    "Idéal et prioritaire pour accomplir des flux complexes récurrents à moindre coût et latence. "
                    "Requiert 'skill_id' (identifiant du Skill) et 'parameters' (dictionnaire des arguments)."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "skill_id": {"type": "string", "description": "Identifiant unique du Skill (ex: 'desktop.excel.clean')"},
                        "parameters": {"type": "object", "description": "Paramètres d'entrée du Skill (supporte les pointeurs $@_data_xxx)"},
                        "version": {"type": "integer", "description": "Version optionnelle du Skill (défaut: version active en production)"}
                    },
                    "required": ["skill_id"]
                },
                capabilities=[
                    "exécuter un skill composite",
                    "lancer une automatisation de flux déterministe",
                    "exécuter une compétence qualifiée"
                ],
                kind="action",
            )

            self.register_internal_tool(
                name="perceive_understand",
                handler=perceive_understand,
                description=_(
                    "Outil de LECTURE du monde (méta-outil) : perçoit via un outil "
                    "EXTERNE (hôte) puis fait comprendre le résultat par LLM. "
                    "Seule voie autorisée pour lire le monde — jamais d'appel direct "
                    "à un outil externe de perception. "
                    "Requiert 'question' + une source : 'source_tool' avec "
                    "'source_args' optionnels, ou 'source_data' déjà disponible, ou "
                    "'target_producer' (outil hôte `kind=utility` déclarant "
                    "`produces`) avec 'target_args' recopiés de SON schéma et "
                    "'target_description' en langage naturel. "
                    "'source_tool' + 'target_producer' = flux composite : la "
                    "source rend des candidates fraîches, la meilleure est "
                    "choisie puis injectée dans le paramètre consommateur "
                    "DÉCLARÉ du producteur (même étape, aucune référence "
                    "périmée). Le producteur ancre une cible fraîche, liée à "
                    "'output_target_name' du plan. 'format_response' optionnel."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "Que chercher/comprendre, en langage naturel"},
                        "source_tool": {"type": "string", "description": "Nom d'un outil EXTERNE (hôte) à appeler"},
                        "source_args": {"type": "object", "description": "Arguments de l'outil source"},
                        "source_data": {"type": "string", "description": "Variable déjà disponible (alternative à source_tool)"},
                        "target_producer": {"type": "string", "description": "Outil EXTERNE kind=utility dont le contrat déclare produces : transforme une ancre sémantique en cible fraîche"},
                        "target_args": {"type": "object", "description": "Arguments du producteur, recopiés de SON schéma déclaré (jamais inventés)"},
                        "target_description": {"type": "string", "description": "Ce que la cible doit être, en langage naturel (choix parmi les candidates)"},
                        "format_response": {"type": "string", "description": "Format strict attendu de la réponse (vide = rapport libre)"}
                    },
                    "required": ["question"]
                },
                capabilities=[
                    "lire le monde via un outil externe puis le faire comprendre par LLM",
                    "extraire une valeur précise (identifiant, nombre, oui/non) d'une perception",
                ],
                kind="perception",
            )

            self.register_internal_tool(
                name="perceive_action",
                handler=perceive_action,
                description=_(
                    "VOIT puis AGIT en une seule étape (méta-outil composite) : "
                    "`perceive_understand` lit et ancre une cible fraîche, puis "
                    "l'outil d'action hôte la consomme aussitôt par son NOM LOCAL. "
                    "Aucune référence brute (id/case) n'est écrite dans le plan, "
                    "donc aucune devinette ni référence périmée. "
                    "Requiert 'question' + une source (comme perceive_understand : "
                    "'source_tool' (+ 'target_producer'/'target_args' pour le flux "
                    "composite lecture → candidate → producteur) ou 'source_data') "
                    "+ 'action_tool'. 'action_args' : gabarit ; toute valeur EXACTEMENT "
                    "égale à \"$TARGET\" reçoit le nom local ancré. "
                    "'target_description' optionnel. Ancrage incertain = échec honnête, "
                    "jamais d'action aveugle."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "Que trouver, en langage naturel"},
                        "source_tool": {"type": "string", "description": "Outil perception EXTERNE (hôte)"},
                        "source_args": {"type": "object", "description": "Arguments de la perception"},
                        "source_data": {"type": "string", "description": "Variable déjà disponible (alternative à source_tool)"},
                        "target_producer": {"type": "string", "description": "Outil EXTERNE kind=utility dont le contrat déclare produces"},
                        "target_args": {"type": "object", "description": "Arguments du producteur, recopiés de SON schéma déclaré"},
                        "target_description": {"type": "string", "description": "Description sémantique de la cible"},
                        "action_tool": {"type": "string", "description": "Outil action EXTERNE (hôte)"},
                        "action_args": {"type": "object", "description": "Gabarit d'args ($TARGET = nom local ancré)"}
                    },
                    "required": ["question", "action_tool"]
                },
                capabilities=[
                    "voir puis agir en une étape sans écrire de référence",
                    "ancrer une cible perçue puis exécuter l'action aussitôt",
                ],
                kind="perception",
            )

            Logger.debug(
                "[ToolsManager] Outils internes enregistrés : "
                "extract_json_value, llm_analyze_data, llm_analyze_multi_data, execute_skill, perceive_understand, perceive_action."
            )
        except ImportError as e:
            Logger.warning(f"[ToolsManager] Impossible d'importer les outils internes : {e}")
        # P5 : `investigate` n'existe que si le routeur de scope est activé.
        self._sync_scope_router_tool()

    # =====================================================
    # ROUTEUR DE SCOPE (P5) — outil conditionnel
    # =====================================================

    def _scope_router_enabled(self) -> bool:
        """Vrai si le routeur de scope est activé dans le RuntimeState."""
        return bool(getattr(self.runtime_state, "enable_scope_router", False))

    def _sync_scope_router_tool(self) -> None:
        """Ajoute/retire `investigate` selon le flag, sans redémarrage.

        Off : l'outil n'est ni connu, ni visible, ni exécutable — le
        comportement est strictement celui d'avant P5. On : l'outil est
        exposé aux entités et route la question vers les providers.
        """
        enabled = self._scope_router_enabled()
        present = "investigate" in self._internal_tool_handlers
        if enabled and not present:
            try:
                from tools.internal_tools import investigate
            except Exception as exc:
                Logger.warning(f"[ToolsManager] `investigate` indisponible : {exc}")
                return
            self.register_internal_tool(
                name="investigate",
                handler=investigate,
                description=_(
                    "Pose une question en langage naturel sur l'état du monde, "
                    "les fichiers, l'historique, les skills ou le registre. "
                    "Le routeur choisit la source. Aucune action n'est exécutée."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": _(
                                "Ce que tu cherches, en langage naturel "
                                "(ex: « Est-ce que Paint est ouvert ? »)."
                            ),
                        }
                    },
                    "required": ["question"],
                },
                capabilities=["investigation en langage naturel", "lecture seule"],
                kind="perception",
            )
        elif not enabled and present:
            self._internal_tool_handlers.pop("investigate", None)
            self._internal_tools_metadata.pop("investigate", None)
            Logger.debug("[ToolsManager] Routeur de scope désactivé : `investigate` retiré.")

    def register_internal_tool(self, name: str, handler: Callable, description: str = "",
                               parameters_schema: dict = None, capabilities: List[str] = None,
                               kind: str = "utility") -> None:
        """
        Enregistre un outil interne avec ses métadonnées et ses capacités.
        Les capacités sont utilisées pour générer la description dynamique du tool_manager.

        `kind` suit le vocabulaire du manifeste (`perception`, `action`,
        `utility`). Il est stocké pour que le comptage des succès matériels et
        l'attribution des échecs lisent une déclaration, jamais un nom d'outil.
        """
        self._internal_tool_handlers[name] = handler
        self._internal_tools_metadata[name] = {
            "description": description,
            "parameters": parameters_schema or {},
            "capabilities": capabilities or [],
            "kind": kind or "utility",
        }
        Logger.debug(f"[ToolsManager] Outil interne '{name}' enregistré (caps: {capabilities}, kind: {kind}).")

    def _get_internal_tools_view(self) -> List[Dict]:
        """
        Retourne la vue unifiée des outils internes : tool_manager et load_literal_data,
        avec une description compilée dynamiquement à partir des sous-outils gérés et de leurs capacités.
        """
        self._sync_scope_router_tool()
        tool_summaries = []
        all_caps = []
        for tool_name, meta in self._internal_tools_metadata.items():
            desc = meta.get("description", "")
            caps = meta.get("capabilities", [])
            for c in caps:
                if c not in all_caps:
                    all_caps.append(c)
            caps_str = f" [{', '.join(caps)}]" if caps else ""
            tool_summaries.append(f"  • {tool_name}{caps_str}")

        compiled_tools_str = "\n".join(tool_summaries) if tool_summaries else "  • Aucun sous-outil"
        compiled_caps_str = ", ".join(all_caps) if all_caps else _("traitement et analyse de données")

        description = _(
            "Outil de délégation et chef d'orchestre d'analyse de données. "
            "Il permet d'exécuter des traitements et des analyses avancées via ses sous-outils internes gérés.\n"
            "N'agit JAMAIS directement sur le monde : analyse, route et compose ; "
            "pour transformer le monde, passez par un outil hôte [action] ou une requête complète explicite.\n"
            "Capacités dynamiques supportées : {caps}.\n"
            "Sous-outils actuellement gérés :\n{tools}\n"
            "Formulez simplement le besoin dans le paramètre 'request'."
        ).format(caps=compiled_caps_str, tools=compiled_tools_str)

        view = [
            {
                "name": "perceive_understand",
                "role": "Lecture du monde (méta-outil)",
                "kind": "perception",
                "description": _(
                    "LIT le monde via un outil externe puis le fait comprendre par LLM. "
                    "Seule voie autorisée pour lire le monde (jamais d'appel direct "
                    "à un outil externe de perception). "
                    "Paramètres : 'question' (que chercher, langage naturel), "
                    "'source_tool' (outil externe hôte) + 'source_args' ou 'source_data' "
                    "(variable déjà disponible), ou 'target_producer' (outil hôte "
                    "kind=utility déclarant produces) + 'target_args' recopiés de son "
                    "schéma + 'target_description' ; 'source_tool' + 'target_producer' "
                    "enchaîne lecture de candidates et ancrage dans la même étape ; "
                    "'format_response' optionnel."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "source_tool": {"type": "string"},
                        "source_args": {"type": "object"},
                        "source_data": {"type": "string"},
                        "target_producer": {"type": "string"},
                        "target_args": {"type": "object"},
                        "target_description": {"type": "string"},
                        "format_response": {"type": "string"}
                    },
                    "required": ["question"]
                },
                "source": "internal"
            },
            {
                "name": "execute_skill",
                "role": "Skill Composite",
                "kind": "action",
                "description": _(
                    "Exécute un Skill composite ManAgent pré-qualifié (méta-outil déterministe). "
                    "Idéal et prioritaire pour accomplir un flux d'actions récurrent avec zéro surcoût LLM. "
                    "Requiert impérativement 'skill_id' (identifiant exact du Skill) et 'parameters' (dictionnaire d'arguments ou {})."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill_id": {"type": "string", "description": _("Identifiant exact d'un Skill disponible et pré-qualifié (ex: 'domaine.action.cible')")},
                        "parameters": {"type": "object", "description": _("Paramètres d'entrée du Skill (supporte les pointeurs $@_data_xxx)")}
                    },
                    "required": ["skill_id"]
                },
                "source": "internal"
            },
            {
                "name": "tool_manager",
                "role": "Analyse de données (interne)",
                "kind": "perception",
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "request": {"type": "string", "description": "Requête en langage naturel limitées aux capacités de l'outil"}
                    },
                    "required": ["request"]
                },
                "source": "internal"
            },
            {
                "name": "load_literal_data",
                "role": "Injection de données",
                "kind": "utility",
                "description": _("Permet d'injecter une valeur littérale brute (texte, JSON, liste, chiffre) dans le registre en la retournant telle quelle. Utilisez impérativement 'output_variable_name' dans l'étape du plan pour la sauvegarder."),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "string", "description": "La valeur littérale brute à injecter (texte brut ou JSON sérialisé)"}
                    },
                    "required": ["value"]
                },
                "source": "internal"
            }
        ]
        if self._scope_router_enabled() and "investigate" in self._internal_tool_handlers:
            meta = self._internal_tools_metadata.get("investigate", {})
            view.append({
                "name": "investigate",
                "role": "Investigation multi-scope (méta-outil)",
                "kind": "perception",
                "description": meta.get("description", ""),
                "parameters": meta.get("parameters", {}),
                "source": "internal",
            })
        return view

    def _get_internal_tools_description(self) -> str:
        """Utilisé pour le prompt interne du ToolsManager (pour lui-même)."""
        self._sync_scope_router_tool()
        lines = []
        for name, meta in self._internal_tools_metadata.items():
            lines.append(f"- **{name}** : {meta['description']}")
            if meta.get('parameters'):
                lines.append(f"  Paramètres : {meta['parameters']}")
        return "\n".join(lines) if lines else "Aucun outil interne disponible."

    def _get_external_tools_description(self) -> str:
        """Schémas des outils HÔTE pour le prompt (le LLM ne devine plus les args).

        Compact : nom + kind + params requis (+ valeurs permises si `enum`
        déclaré). Pur hormis la lecture.
        """
        from core.alignment import allowed_values
        lines = []
        for name in sorted((self._tools or {}).keys()):
            tool = self._tools.get(name)
            if not isinstance(tool, dict):
                continue
            if str(tool.get("source") or "external") != "external":
                continue
            params = tool.get("parameters") or {}
            required = params.get("required", []) if isinstance(params, dict) else []
            extras = []
            if isinstance(required, list):
                for param in required:
                    vals = allowed_values(tool, str(param))
                    if vals:
                        extras.append(f"{param} in {{{'|'.join(vals)}}}")
                    else:
                        extras.append(str(param))
            kind = tool.get("kind") or "action"
            lines.append(f"- **{name}** [{kind}] : requis=[{', '.join(extras) or 'aucun'}]")
        return "\n".join(lines) if lines else "Aucun outil hôte déclaré."

    # =====================================================
    # OUTILS EXTERNES
    # =====================================================

    def register_host_manifest(self, manifest_data: Any) -> HostManifest:
        """
        Enregistre ou met à jour le manifeste dynamique de l'hôte (RPA, IDE, robot,
        tableur, computer-use...).
        Permet à l'application hôte d'annoncer ses capacités et ses outils de manière
        totalement agnostique et dynamique.
        """
        if isinstance(manifest_data, HostManifest):
            host_manifest = manifest_data
        elif isinstance(manifest_data, dict):
            host_manifest = HostManifest.from_dict(manifest_data)
        else:
            host_manifest = HostManifest()

        # 1. Enregistrer dans runtime_state si disponible
        if self.runtime_state:
            self.runtime_state.host_manifest = host_manifest

        # 2. Charger les outils externes déclarés dans le manifest
        if host_manifest.tools:
            self.load_tools_from_payload(host_manifest.tools)

        manifest_targets = None
        if isinstance(manifest_data, dict):
            manifest_targets = manifest_data.get("targets")
        if manifest_targets is None:
            manifest_targets = getattr(host_manifest, "targets", None)
        has_contracts = any(
            isinstance(tool, dict) and tool.get("target_contract")
            for tool in (host_manifest.tools or [])
        )
        if manifest_targets and not has_contracts:
            Logger.warning(
                "[ToolsManager] HostManifest declares 'targets' without any "
                "tool 'target_contract'; targets stay inert."
            )
        if self.runtime_state and hasattr(self.runtime_state, "reset_target_registry"):
            self.runtime_state.reset_target_registry()

        Logger.info(
            f"[ToolsManager] 🌐 HostManifest enregistré : "
            f"host='{host_manifest.host_name}' v{host_manifest.host_version}, "
            f"os='{host_manifest.os}', "
            f"capacités={len(host_manifest.capabilities)}, "
            f"outils_externes={len(host_manifest.tools)}"
        )
        return host_manifest

    def get_host_manifest(self) -> Optional[HostManifest]:
        """Retourne le HostManifest courant."""
        if self.runtime_state and hasattr(self.runtime_state, "host_manifest"):
            return self.runtime_state.host_manifest
        return None

    def get_target_contract(self, tool_name: str) -> Optional[TargetContract]:
        """Contrat valide d'un outil, ou None si absent/invalide."""
        return self._target_contracts.get(tool_name)

    def has_target_contracts(self) -> bool:
        """True si au moins un contrat effectif est enregistre."""
        return any(contract.is_effective for contract in self._target_contracts.values())

    def target_contract_names(self) -> List[str]:
        return sorted(self._target_contracts)

    def has_candidate_target_producers(self) -> bool:
        """True si un contrat declare un producteur en mode candidates."""
        return any(
            producer.mode == "candidates"
            for contract in self._target_contracts.values()
            for producer in contract.producers
        )

    def register_tool(self, name: str, role: str, description: str, parameters_schema: dict, source: str = "external", kind: str = "action", returns: Optional[List[Dict]] = None, effects: Optional[str] = None, effects_timeout_ms: Optional[int] = None, target_contract: Optional[Dict[str, Any]] = None, changing_effects: Optional[List[str]] = None) -> None:
        try:
            timeout_ms = int(effects_timeout_ms) if effects_timeout_ms is not None else None
            if timeout_ms is not None and timeout_ms <= 0:
                timeout_ms = None
        except Exception:
            timeout_ms = None
        declared_changes = [
            str(value).strip()
            for value in (changing_effects or [])
            if str(value).strip()
        ]
        self._tools[name] = {
            "name": name,
            "role": role,
            "kind": kind or "action",
            "description": description,
            "parameters": parameters_schema,
            "source": source,
            "returns": list(returns or []),
            "effects": (effects or "").strip().lower() or None,
            "effects_timeout_ms": timeout_ms,
            "changing_effects": declared_changes,
        }
        if target_contract is None:
            self._target_contracts.pop(name, None)
        else:
            result = parse_target_contract(
                target_contract,
                tool_name=name,
                parameters_schema=parameters_schema,
            )
            for warning in result.warnings:
                Logger.warning(f"[ToolsManager] target_contract: {warning}")
            if result.ok and result.contract is not None:
                self._target_contracts[name] = result.contract
            else:
                self._target_contracts.pop(name, None)
                for error in result.errors:
                    Logger.error(f"[ToolsManager] target_contract: {error}")
                # Un contrat est tout ou rien : une seule erreur le rend
                # INACTIF (aucune cible ancrable par cet outil). On le dit une
                # fois, sans ambiguite, pour que l'absence de `target.*` dans la
                # trace ne soit jamais confondue avec un gate silencieux.
                Logger.error(
                    f"[ToolsManager] target_contract INACTIF pour '{name}' : "
                    f"{len(result.errors)} erreur(s), cibles desactivees pour "
                    "cet outil."
                )
        Logger.debug(f"[ToolsManager] Outil enregistré : {name} (source={source}, kind={kind})")

    def get_tool_timeout_ms(self, tool_name: str) -> Optional[int]:
        """Délai d'attente déclaré par l'outil après action (P1, aucun si absent)."""
        tool = self._tools.get(tool_name) if isinstance(getattr(self, "_tools", None), dict) else None
        if not isinstance(tool, dict):
            return None
        try:
            value = tool.get("effects_timeout_ms")
            return int(value) if value is not None and int(value) > 0 else None
        except Exception:
            return None

    def get_tool_changing_effects(self, tool_name: str) -> List[str]:
        """Evenements de changement declares par l'outil (liste ouverte)."""
        tool = self._tools.get(tool_name) if isinstance(getattr(self, "_tools", None), dict) else None
        if not isinstance(tool, dict):
            return []
        declared = tool.get("changing_effects") or []
        if isinstance(declared, str):
            declared = [declared]
        return [str(value).strip() for value in declared if str(value).strip()]

    def get_tool_returns(self, tool_name: str) -> List[Dict]:
        """Sorties typées déclarées au manifeste pour un outil (contrat `returns`).

        Vocabulaire imposé par ManAgent (MIME). Liste vide = texte (repli actuel).
        """
        tool = self._tools.get(tool_name) if isinstance(getattr(self, "_tools", None), dict) else None
        if not isinstance(tool, dict):
            return []
        declared = tool.get("returns") or []
        return [d for d in declared if isinstance(d, dict) and d.get("field") and d.get("asset")]

    def get_tool_kind(self, tool_name: str) -> str:
        """Nature déclarée d'un outil : `action`, `perception` ou `utility`.

        Lue dans le manifeste, jamais devinée depuis un nom d'outil. Replis
        explicites, du plus sûr au plus prudent :
          - outil externe non déclaré -> `action` (un outil inconnu peut
            transformer le monde ; on ne le compte pas comme une lecture) ;
          - outil interne déclaré -> son `kind` (perception pour les
            lecteurs/analyseurs, action pour ceux qui exécutent) ;
          - outil interne non déclaré -> `utility` (nos méta-outils ne
            transforment pas le monde).
        """
        name = str(tool_name or "")
        if not name:
            return "action"
        tools = self._tools if isinstance(getattr(self, "_tools", None), dict) else {}
        tool = tools.get(name)
        if isinstance(tool, dict):
            kind = str(tool.get("kind") or "").strip()
            return kind or "action"
        metadata = (
            self._internal_tools_metadata
            if isinstance(getattr(self, "_internal_tools_metadata", None), dict)
            else {}
        )
        meta = metadata.get(name)
        if isinstance(meta, dict):
            kind = str(meta.get("kind") or "").strip()
            return kind or "utility"
        handlers = (
            self._internal_tool_handlers
            if isinstance(getattr(self, "_internal_tool_handlers", None), dict)
            else {}
        )
        if name in handlers or name in ("tool_manager", "analyze_data", "load_literal_data"):
            return "utility"
        return "action"

    def register_typed_assets(self, assets: List[Any], session_id: str = "default_session") -> Dict[str, str]:
        """Enregistre des assets typés et renvoie {target_id: uri}.

        Registre fichiers de session (schéma `outputs`). Échec = {} (fail-open).
        """
        uris: Dict[str, str] = {}
        if not assets:
            return uris
        try:
            registry = None
            engine = getattr(self.runtime_state, "discovery_engine", None) if self.runtime_state else None
            if engine:
                explorer = engine.get_explorer("files")
                if explorer and hasattr(explorer, "registry") and explorer.registry:
                    registry = explorer.registry
            if registry is None:
                return uris
            for asset in assets:
                try:
                    uris[asset.target_id] = registry.register_asset(asset, scheme="outputs")
                except Exception:
                    continue
        except Exception:
            pass
        return uris

    def load_tools_from_payload(self, tools_payload: List[Dict]) -> None:
        for warning in lint_target_payload(tools_payload):
            Logger.warning(f"[ToolsManager] target lint: {warning}")
        for tool_def in tools_payload:
            name = tool_def.get("name")
            if not name:
                continue
            self.register_tool(
                name=name,
                role=tool_def.get("role", "Action_Matérielle"),
                description=tool_def.get("description", ""),
                parameters_schema=tool_def.get("parameters", {}),
                source=tool_def.get("source", "external"),
                kind=tool_def.get("kind", "action"),
                returns=tool_def.get("returns"),
                effects=tool_def.get("effects"),
                effects_timeout_ms=tool_def.get("effects_timeout_ms"),
                target_contract=tool_def.get("target_contract"),
                changing_effects=tool_def.get("changing_effects"),
            )

    def _augment_target_consumers(self, tools: List[Dict]) -> List[Dict]:
        """Marque les arguments consommateurs des contrats effectifs."""
        augmented: List[Dict] = []
        for tool in tools:
            if not isinstance(tool, dict):
                augmented.append(tool)
                continue
            contract = self._target_contracts.get(str(tool.get("name") or ""))
            params = tool.get("parameters")
            consumer_params = (
                contract.consumer_param_names()
                if contract is not None and contract.is_effective
                else set()
            )
            if not consumer_params or not isinstance(params, dict):
                augmented.append(tool)
                continue
            properties = params.get("properties")
            if not isinstance(properties, dict):
                augmented.append(tool)
                continue
            cloned_properties = {}
            for name, spec in properties.items():
                if name in consumer_params and isinstance(spec, dict):
                    spec = dict(spec)
                    description = str(spec.get("description") or "").strip()
                    if "[target]" not in description:
                        spec["description"] = (
                            f"{description} [target]" if description else "[target]"
                        )
                cloned_properties[name] = spec
            cloned_params = dict(params)
            cloned_params["properties"] = cloned_properties
            cloned_tool = dict(tool)
            cloned_tool["parameters"] = cloned_params
            augmented.append(cloned_tool)
        return augmented

    async def get_tools_view(self, goal_query: str = None) -> List[Dict]:
        """Retourne la vue unifiée de TOUS les outils (externes + internes)."""
        external_tools = list(self._tools.values())
        internal_tools = self._get_internal_tools_view()
        return self._augment_target_consumers(external_tools) + internal_tools

    def perception_tool_names(self) -> set:
        """Outils EXTERNES qui lisent le monde (kind=perception).

        Le planner ne doit jamais les appeler en direct : uniquement via
        l'outil de lecture `perceive_understand` (gate déterministe).
        """
        return {
            name for name, t in self._tools.items()
            if isinstance(t, dict) and t.get("source", "external") == "external"
            and (t.get("kind") or "action") == "perception"
        }

    def uncertain_tool_names(self) -> set:
        """Outils EXTERNES d'action à effet incertain (voir docs/ALIGNMENT.md).

        Explicite `effects: deterministic` > défaut prudent (`[action]` =
        incertain). Perception/utilitaires exclus. Pur hormis la lecture.
        """
        from core.alignment import uncertain_names
        return uncertain_names([
            t for t in (self._tools or {}).values() if isinstance(t, dict)
        ])

    def known_tool_names(self) -> set:
        """Noms d'outils connus (externes + internes + manifeste), sans valider les args.

        Sert au gate déterministe de validation des plans (fail-fast).
        """
        self._sync_scope_router_tool()
        names = set(self._tools.keys())
        names.update(self._internal_tool_handlers.keys())
        try:
            names.update(self._internal_tools_metadata.keys())
        except AttributeError:
            pass
        names.update(("tool_manager", "analyze_data", "load_literal_data", "execute_skill"))
        manifest = self._host_manifest
        if manifest is None and self.runtime_state:
            manifest = getattr(self.runtime_state, "host_manifest", None)
        if manifest:
            for t in getattr(manifest, "tools", []) or []:
                if isinstance(t, dict) and t.get("name"):
                    names.add(t["name"])
            for c in getattr(manifest, "capabilities", []) or []:
                if isinstance(c, str) and c:
                    names.add(c)
        return {n for n in names if n}

    def validate_tool_call(self, tool_name: str, arguments: dict) -> bool:
        """
        Valide un appel d'outil de manière strictement agnostique.
        Vérifie auprès des outils déclarés dynamiquement par l'hôte et des outils internes.
        Applique les valeurs par défaut issues du schéma JSON de l'outil si disponibles.
        """
        if not tool_name:
            return False

        if arguments is None:
            arguments = {}

        # 1. Vérification dans le dictionnaire des outils externes déclarés par l'hôte
        tool = self._tools.get(tool_name)
        if tool:
            params_schema = tool.get("parameters", {})
            properties = params_schema.get("properties", {}) if isinstance(params_schema, dict) else {}
            required = params_schema.get("required", []) if isinstance(params_schema, dict) else []

            # Application agnostique des valeurs par défaut déclarées dans le schéma
            for param in required:
                if param not in arguments and param in properties:
                    prop_def = properties.get(param, {})
                    if isinstance(prop_def, dict) and "default" in prop_def:
                        arguments[param] = prop_def["default"]

            for param in required:
                if param not in arguments:
                    error_msg = f"Paramètre requis '{param}' manquant pour l'outil '{tool_name}' (fournis: {list(arguments.keys())})"
                    Logger.error(f"[ToolsManager] {error_msg}")
                    raise ValueError(error_msg)
            return True

        # 2. Vérification dans les handlers d'outils internes génériques
        if tool_name in self._internal_tool_handlers or tool_name in self._internal_tools_metadata:
            return True

        # 3. Outils internes de base connus
        if tool_name in ("tool_manager", "analyze_data", "load_literal_data", "execute_skill"):
            return True

        # 4. Vérification dynamique via le HostManifest (capabilities / tools déclarés)
        manifest = self._host_manifest
        if manifest is None and self.runtime_state:
            manifest = getattr(self.runtime_state, "host_manifest", None)

        if manifest:
            # Vérification dans la liste d'outils déclarée par le manifeste
            if any(isinstance(t, dict) and t.get("name") == tool_name for t in getattr(manifest, "tools", [])):
                return True
            # Vérification dans les capacités déclarées
            if tool_name in getattr(manifest, "capabilities", []):
                return True

        Logger.warning(f"[ToolsManager] Outil non reconnu dans le registre : {tool_name}")
        return False

    # =====================================================
    # EXÉCUTION DES OUTILS (point d'entrée unique)
    # =====================================================

    async def execute_tool(self, tool_name: str, arguments: dict, llm: Optional[Llm] = None) -> str:
        """
        Point d'entrée unique pour tous les outils.
        """
        self._sync_scope_router_tool()
        # 1. Outil spécial "tool_manager" / "analyze_data" : analyse par LLM
        if tool_name in ("tool_manager", "analyze_data"):
            request = arguments.get("request", "")
            if not request:
                return json.dumps({"result": False, "data": None, "message": "Requête vide."})
            result = await self.analyze_request(request, arguments, llm=llm)
            return json.dumps(result)
            
        # 1.5 Outil spécial "load_literal_data" : injection brute
        if tool_name == "load_literal_data":
            value = arguments.get("value", "")
            return json.dumps({"result": True, "data": value, "message": "Données chargées avec succès."})

        # 2. Outil interne (handler Python) – en principe, seul tool_manager les appelle, mais on laisse au cas où
        if tool_name in self._internal_tool_handlers:
            handler = self._internal_tool_handlers[tool_name]
            try:
                result = await handler(arguments, self.runtime_state)
                return json.dumps(result, default=str)
            except Exception as e:
                Logger.error(f"[ToolsManager] Erreur outil interne '{tool_name}' : {e}")
                return json.dumps({"result": False, "data": None, "message": str(e)})

        # 3. Outil externe (C++ / frontend) → délégation à l'Orchestrateur
        if hasattr(self.runtime_state, 'orchestrator'):
            result_str = await self.runtime_state.orchestrator._execute_external_tool(tool_name, arguments)
            return result_str
        else:
            return json.dumps({"result": False, "data": None, "message": f"Outil externe '{tool_name}' non géré."})

    async def _execute_external_tool(self, tool_name: str, arguments: dict) -> str:
        """
        Méthode appelée par l'Orchestrateur pour exécuter un outil externe.
        (Cette méthode est en fait dans l'Orchestrateur, mais on la garde ici pour référence)
        """
        # Cette méthode est déléguée à l'Orchestrateur. On ne l'implémente pas ici.
        # La logique externe est dans Orchestrator._execute_external_tool.
        pass

    # =====================================================
    # MOTEUR D'EXÉCUTION DE FLUX DE SKILLS (execute_flow)
    # =====================================================

    def _extract_from_context(self, path: str, context: Dict[str, Any], default: Any = None) -> Any:
        """Extrait une variable du contexte, avec support des objets, dotted paths et variable_registry dicts."""
        if path in context:
            val = context[path]
            if isinstance(val, dict) and "value" in val and "description" in val:
                return val["value"]
            return val
        
        # Découpage dotted path (ex: steps.node_1.output.path)
        parts = path.split(".")
        curr: Any = context
        for part in parts:
            if isinstance(curr, dict) and part in curr:
                curr = curr[part]
            elif hasattr(curr, part):
                curr = getattr(curr, part)
            else:
                return default
        if isinstance(curr, dict) and "value" in curr and "description" in curr:
            return curr["value"]
        return curr

    def _resolve_node_arguments(self, args_template: Any, context: Dict[str, Any]) -> Any:
        """
        Résout récursivement les arguments dynamiques du méta-plan de façon agnostique.
        Prend en charge $@_params_<nom>, @$_param_<nom>, $@params.<nom>, $@steps.<step_id>.<attr>, {{var}}, etc.
        """
        if isinstance(args_template, dict):
            return {k: self._resolve_node_arguments(v, context) for k, v in args_template.items()}
        elif isinstance(args_template, list):
            return [self._resolve_node_arguments(item, context) for item in args_template]
        elif isinstance(args_template, str):
            val = args_template.strip()
            # 1. Résolution de placeholders directs
            if val.startswith("$@_params_"):
                key = val[len("$@_params_"):]
                return self._extract_from_context(key, context, self._extract_from_context(f"params_{key}", context, val))
            elif val.startswith("@$_param_"):
                key = val[len("@$_param_"):]
                return self._extract_from_context(key, context, self._extract_from_context(f"params_{key}", context, val))
            elif val.startswith("$@_param_"):
                key = val[len("$@_param_"):]
                return self._extract_from_context(key, context, self._extract_from_context(f"params_{key}", context, val))
            elif val.startswith("$@params."):
                key = val[len("$@params."):]
                return self._extract_from_context(key, context, val)
            elif val.startswith("$@"):
                key = val[2:]
                if key.startswith("_"):
                    key = key[1:]
                return self._extract_from_context(key, context, val)
            elif val.startswith("@$"):
                key = val[2:]
                if key.startswith("_"):
                    key = key[1:]
                return self._extract_from_context(key, context, val)
            
            # 2. Remplacement de tokens {{var}} ou {var} dans les chaînes composites
            if "{{" in val and "}}" in val:
                def _replace_mustache(match):
                    var_name = match.group(1).strip()
                    resolved = self._extract_from_context(var_name, context, match.group(0))
                    return str(resolved)
                return re.sub(r'\{\{\s*([^{}]+)\s*\}\}', _replace_mustache, val)
                
            return args_template
        return args_template

    async def execute_flow(
        self,
        payload_or_ref: Any = None,
        parameters: Optional[Dict[str, Any]] = None,
        skill_id: Optional[str] = None,
        version: Optional[int] = None,
        mission_id: Optional[str] = None,
        step_id: Optional[str] = None,
        meta_plan: Optional[List[Dict[str, Any]]] = None,
        dynamic_params: Optional[Dict[str, Any]] = None,
        breakout_on_failure: bool = True
    ) -> Any:
        """
        Exécute le méta-plan d'un skill étape par étape en appelant les outils réels de l'hôte.
        Gère la résolution dynamique des paramètres, l'émission des événements IPC (substeps),
        le monitoring des checkpoints et la génération de BreakoutReport en cas d'erreur.
        """
        # 1. Résolution du méta-plan
        plan = meta_plan
        if plan is None:
            if isinstance(payload_or_ref, dict):
                plan = payload_or_ref.get("meta_plan", [])
            elif isinstance(payload_or_ref, str):
                # Tentative de désérialisation directe si c'est une chaîne JSON
                try:
                    loaded = json.loads(payload_or_ref)
                    if isinstance(loaded, dict):
                        plan = loaded.get("meta_plan", [])
                except Exception:
                    pass

                # Si non résolu, tenter via le SkillRegistry (par skill_id ou payload_or_ref)
                if plan is None:
                    reg = getattr(self.runtime_state, "skill_registry", None)
                    if not reg:
                        from core.skills.registry import SkillRegistry
                        reg = SkillRegistry()
                    
                    target_sid = skill_id or payload_or_ref
                    flow_data = reg.get_flow_payload(target_sid, version=version)
                    if not flow_data and skill_id:
                        flow_data = reg.get_flow_payload(payload_or_ref, version=version)
                    
                    if isinstance(flow_data, dict):
                        plan = flow_data.get("meta_plan", [])
                    elif not flow_data and os.path.exists(payload_or_ref):
                        try:
                            with open(payload_or_ref, "r", encoding="utf-8") as f:
                                file_data = json.load(f)
                                if isinstance(file_data, dict):
                                    plan = file_data.get("meta_plan", [])
                        except Exception as fe:
                            Logger.debug(f"[ToolsManager] Impossible de lire le fichier de flow '{payload_or_ref}': {fe}")

        if not plan:
            plan = []

        # 2. Contexte dynamique unifié
        resolved_context = dict(parameters or {})
        if dynamic_params:
            resolved_context.update(dynamic_params)

        executed_steps = []
        passed_checkpoints = []
        target_skill_id = skill_id or (payload_or_ref if isinstance(payload_or_ref, str) else "unknown_skill")

        for idx, node in enumerate(plan):
            node_step_id = node.get("step_id", f"substep_{idx + 1}")
            tool_name = node.get("tool_name") or node.get("action")
            
            # Support des différentes clés d'arguments (tool_args, args, arguments, tool_args_json)
            raw_args = node.get("tool_args")
            if raw_args is None:
                raw_args = node.get("args")
            if raw_args is None:
                raw_args = node.get("arguments")
            if raw_args is None and "tool_args_json" in node:
                t_json = node.get("tool_args_json")
                if isinstance(t_json, str) and t_json.strip():
                    try:
                        raw_args = json.loads(t_json)
                    except Exception:
                        raw_args = {}
                elif isinstance(t_json, dict):
                    raw_args = t_json
            
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {"action": raw_args}

            args_template = dict(raw_args) if isinstance(raw_args, dict) else {}
            node_desc = node.get("description", f"Action {tool_name}")

            # Résolution agnostique et dynamique basée sur le schéma de l'outil et les clés du nœud
            tool_meta = self._tools.get(tool_name) or self._internal_tools_metadata.get(tool_name) or {}
            params_schema = tool_meta.get("parameters") if isinstance(tool_meta, dict) else {}
            properties = params_schema.get("properties", {}) if isinstance(params_schema, dict) else {}
            required_keys = params_schema.get("required", []) if isinstance(params_schema, dict) else []

            # 1. Backfill depuis le nœud pour toutes les propriétés déclarées ou requises dans le schéma
            for prop_key in list(properties.keys()) + list(required_keys):
                if prop_key in node and prop_key not in args_template:
                    args_template[prop_key] = node[prop_key]

            # 2. Backfill de toute clé utile présente au niveau racine du nœud (hors métadonnées structurelles)
            structural_keys = {
                "step_id", "node_id", "description", "tool_name", "status", "result",
                "tool_args", "arguments", "args", "tool_args_json", "checkpoint_id",
                "expected_result", "target_os", "timestamp", "duration_ms", "duration"
            }
            for k, v in node.items():
                if k not in structural_keys and k not in args_template and v is not None:
                    args_template[k] = v

            # 3. Si le schéma attend 'action' et que le nœud a une sous-action atomique valide
            if "action" in properties or "action" in required_keys:
                if "action" not in args_template:
                    action_cand = node.get("action")
                    if action_cand and action_cand != tool_name and " " not in str(action_cand) and len(str(action_cand)) < 50:
                        args_template["action"] = action_cand

            # 4. Application des valeurs par défaut déclarées dans le schéma JSON
            for prop_name, prop_def in properties.items():
                if prop_name not in args_template and isinstance(prop_def, dict) and "default" in prop_def:
                    args_template[prop_name] = prop_def["default"]

            # Résolution des arguments
            resolved_args = self._resolve_node_arguments(args_template, resolved_context)

            # Émission événement de début de sous-étape
            if hasattr(self.runtime_state, "propagate_event") and callable(self.runtime_state.propagate_event):
                try:
                    await self.runtime_state.propagate_event("skill_substep_start", {
                        "mission_id": mission_id,
                        "skill_id": target_skill_id,
                        "parent_step_id": step_id,
                        "node_index": idx,
                        "total_nodes": len(plan),
                        "substep_id": node_step_id,
                        "tool_name": tool_name,
                        "description": node_desc
                    })
                except Exception as e:
                    Logger.debug(f"[ToolsManager] Non-blocking event emit error: {e}")

            # Exécution de l'action réelle
            start_t = time.time()
            is_step_success = True
            error_reason = None
            step_output = None

            try:
                exec_callable = self.execute_tool
                if inspect.iscoroutinefunction(exec_callable):
                    tool_res = await exec_callable(tool_name, resolved_args)
                else:
                    tool_res = exec_callable(tool_name, resolved_args)
                    if inspect.isawaitable(tool_res):
                        tool_res = await tool_res
                
                # Interprétation robuste et dynamique du résultat (JSON, dict, string ou booléen)
                if isinstance(tool_res, str):
                    try:
                        parsed = json.loads(tool_res)
                        if isinstance(parsed, dict):
                            # Déballage si le retour est un JSON imbriqué sous la clé 'result'
                            nested_res = parsed.get("result")
                            if isinstance(nested_res, str) and nested_res.strip().startswith("{") and nested_res.strip().endswith("}"):
                                try:
                                    nested_parsed = json.loads(nested_res)
                                    if isinstance(nested_parsed, dict):
                                        parsed = {**parsed, **nested_parsed}
                                except Exception:
                                    pass
                            
                            res_val = parsed.get("result")
                            succ_val = parsed.get("success")
                            stat_val = str(parsed.get("status", "")).lower()

                            # Échec uniquement si explicitement faux ou en erreur
                            if res_val is False or succ_val is False or str(res_val).lower() == "false" or str(succ_val).lower() == "false" or stat_val in ("error", "failed", "failure"):
                                is_step_success = False
                                error_reason = parsed.get("error_reason") or parsed.get("message") or parsed.get("error") or "Tool execution failed"
                            else:
                                is_step_success = True
                            step_output = parsed
                        else:
                            step_output = {"data": parsed}
                            is_step_success = parsed is not False
                    except Exception:
                        step_output = {"data": tool_res}
                        is_step_success = True
                elif isinstance(tool_res, dict):
                    res_val = tool_res.get("result")
                    succ_val = tool_res.get("success")
                    stat_val = str(tool_res.get("status", "")).lower()
                    if res_val is False or succ_val is False or str(res_val).lower() == "false" or str(succ_val).lower() == "false" or stat_val in ("error", "failed", "failure"):
                        is_step_success = False
                        error_reason = tool_res.get("error_reason") or tool_res.get("message") or tool_res.get("error") or "Tool execution failed"
                    else:
                        is_step_success = True
                    step_output = tool_res
                elif isinstance(tool_res, bool):
                    is_step_success = tool_res
                    step_output = {"result": tool_res}
                else:
                    step_output = {"data": tool_res}
                    is_step_success = True

            except Exception as exc:
                is_step_success = False
                error_reason = str(exc)
                step_output = {"error": error_reason}

            duration = round(time.time() - start_t, 3)

            executed_steps.append({
                "index": idx,
                "step_id": node_step_id,
                "tool": tool_name,
                "args": resolved_args,
                "output": step_output,
                "duration": duration,
                "success": is_step_success,
                "error": error_reason
            })

            # Checkpoint si défini
            cp_id = node.get("checkpoint_id") or node_step_id
            if is_step_success:
                passed_checkpoints.append(cp_id)
                # Propagation des variables de sortie dans le contexte
                if isinstance(step_output, dict):
                    resolved_context[f"steps.{node_step_id}.output"] = step_output
                    data_val = step_output.get("data")
                    if data_val is not None:
                        resolved_context[f"steps.{node_step_id}.data"] = data_val

                if hasattr(self.runtime_state, "propagate_event") and callable(self.runtime_state.propagate_event):
                    try:
                        await self.runtime_state.propagate_event("skill_substep_end", {
                            "mission_id": mission_id,
                            "skill_id": target_skill_id,
                            "substep_id": node_step_id,
                            "status": "success",
                            "duration": duration
                        })
                    except Exception:
                        pass
            else:
                # ÉCHEC / RUPTURE DU SKILL (Breakout)
                if hasattr(self.runtime_state, "propagate_event") and callable(self.runtime_state.propagate_event):
                    try:
                        await self.runtime_state.propagate_event("skill_substep_failed", {
                            "mission_id": mission_id,
                            "skill_id": target_skill_id,
                            "node_index": idx,
                            "substep_id": node_step_id,
                            "reason": error_reason
                        })
                    except Exception:
                        pass

                from core.skills.models import BreakoutReport, FailureClass
                breakout_rep = BreakoutReport(
                    skill_id=target_skill_id,
                    version=1,
                    failed_checkpoint_id=cp_id,
                    completed_checkpoints=passed_checkpoints,
                    failure_class=FailureClass.SKILL_LOGIC_ERROR,
                    error_message=error_reason or f"Échec à l'étape #{idx + 1} ({tool_name})",
                    recoverability="HIGH" if len(passed_checkpoints) > 0 else "MEDIUM",
                    resume_context={
                        "failed_step_index": idx,
                        "failed_tool": tool_name,
                        "resolved_args": resolved_args,
                        "partial_context": resolved_context
                    }
                )
                breakout_rep.step_failed_index = idx
                breakout_rep.reason = error_reason

                res_dict = {
                    "success": False,
                    "breakout": breakout_rep if breakout_on_failure else True,
                    "breakout_report": breakout_rep,
                    "failed_step_index": idx,
                    "failed_tool": tool_name,
                    "error": error_reason,
                    "error_message": error_reason,
                    "executed_steps": executed_steps,
                    "passed_checkpoints": passed_checkpoints,
                    "output": step_output
                }
                
                class SkillExecutionResult(dict):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.__dict__ = self

                return SkillExecutionResult(res_dict)

        # Succès complet de toutes les étapes du plan
        res_dict = {
            "success": True,
            "breakout": None,
            "breakout_report": None,
            "executed_steps": executed_steps,
            "passed_checkpoints": passed_checkpoints,
            "output": resolved_context,
            "final_output": resolved_context
        }

        class SkillExecutionResult(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.__dict__ = self

        return SkillExecutionResult(res_dict)

    # =====================================================
    # ANALYSE PAR LLM (requête en langage naturel)
    # =====================================================

    async def analyze_request(self, request: str, context: dict, llm: Optional[Llm] = None) -> Dict[str, Any]:
        effective_llm = llm or self.llm
        if not effective_llm:
            return {"result": False, "data": None, "message": _("Aucun LLM disponible.")}

        # Récupération des champs de contexte pour le rattachement
        exec_ctx = getattr(self.runtime_state, 'execution_context', {})
        solver_id = exec_ctx.get("solver_id")
        attempt_number = exec_ctx.get("attempt_number")
        step_id = exec_ctx.get("step_id")
        # mission_id lu depuis le contexte scopé, pas depuis l'ancien attribut
        # global `current_mission_id` (jamais remis à None après une mission,
        # cf. le correctif fait sur le Discovery Framework — même cause,
        # même remède : voir execution_context.py / logger.py).
        mission_id = exec_ctx.get("mission_id")
        span_id = exec_ctx.get("span_id")

        # Construction de la vue métadonnées du registre (uniquement depuis le temporaire)
        registry_metadata_str = _("Aucune variable disponible dans le registre.")
        temp_registry = getattr(self.runtime_state, "_solver_registry_for_tools", None)
        if temp_registry:
            var_registry = temp_registry
            Logger.debug(f"[ToolsManager] Utilisation du registre temporaire avec {len(var_registry)} variables.")
            if var_registry:
                lines = []
                for name, info in var_registry.items():
                    var_type = info.get("type", "unknown")
                    desc = info.get("description", _("Pas de description"))
                    lines.append(f"- `$@_{name}` : {desc} (type: {var_type})")
                registry_metadata_str = "\n".join(lines)
        else:
            Logger.warning("[ToolsManager] Aucun registre temporaire trouvé.")

        internal_tools_description = self._get_internal_tools_description()
        external_tools_description = self._get_external_tools_description()

        prompt = self._prompt_loader.load(
            "tools_manager_analysis.md",
            lang=getattr(self.runtime_state, "language", "fr"),
            request=request,
            context=context,
            internal_tools_description=internal_tools_description,
            external_tools_description=external_tools_description,
            registry_metadata=registry_metadata_str
        )

        try:
            decision: ToolDecision = await effective_llm.generate_structured(
                prompt=prompt,
                schema=ToolDecision,
                tag="tools_manager_decision"
            )

            # Parser tool_args_json
            tool_args = {}
            if decision.success:
                try:
                    if decision.tool_args_json and decision.tool_args_json.strip():
                        tool_args = json.loads(decision.tool_args_json)
                    else:
                        # tool_args_json vide alors que success=True => échec
                        return {
                            "result": False,
                            "data": None,
                            "error_reason": _("La décision a indiqué un succès mais tool_args_json est vide.")
                        }
                except json.JSONDecodeError as e:
                    Logger.error(f"[ToolsManager] JSON invalide dans tool_args_json : {decision.tool_args_json} ({e})")
                    return {
                        "result": False,
                        "data": None,
                        "error_reason": _("tool_args_json n'est pas un JSON valide.")
                    }

            # Émission de l'événement de décision
            Logger.event(
                Events.TOOLS_MANAGER_DECISION,
                request=request,
                decision_success=decision.success,
                tool_name=decision.tool_name if decision.success else None,
                tool_args=tool_args if decision.success else {},
                rejection_reason=decision.rejection_reason if not decision.success else None,
                mission_id=mission_id,
                span_id=span_id,
                solver_id=solver_id,
                attempt_number=attempt_number,
                step_id=step_id
            )

            if not decision.success:
                return {
                    "result": False,
                    "data": None,
                    "error_reason": decision.rejection_reason or _("Aucun outil interne ne correspond à la requête.")
                }

            if decision.tool_name not in self._internal_tool_handlers:
                return {
                    "result": False,
                    "data": None,
                    "error_reason": _("L'outil '{tool_name}' n'existe pas.").format(tool_name=decision.tool_name)
                }

            handler = self._internal_tool_handlers[decision.tool_name]

            Logger.event(
                Events.TOOLS_MANAGER_EXECUTION,
                tool_name=decision.tool_name,
                tool_args=tool_args,
                mission_id=mission_id,
                span_id=span_id,
                solver_id=solver_id,
                attempt_number=attempt_number,
                step_id=step_id
            )

            # --- PASSER LE LLM AU HANDLER ---
            self.runtime_state._tools_llm = effective_llm
            try:
                result = await handler(tool_args, self.runtime_state)
            finally:
                self.runtime_state._tools_llm = None
            # --------------------------------

            Logger.event(
                Events.TOOLS_MANAGER_RESULT,
                tool_name=decision.tool_name,
                result=result.get("result"),
                data=result.get("data"),
                message=result.get("message"),
                mission_id=mission_id,
                span_id=span_id,
                solver_id=solver_id,
                attempt_number=attempt_number,
                step_id=step_id
            )
            result["error_reason"] = result.get('error_reason', '') or result.get('message', '')
            return result

        except Exception as e:
            Logger.error(f"[ToolsManager] Erreur lors de l'analyse LLM ({type(e).__name__}): {e}", exc_info=True)
            return {
                "result": False,
                "data": None,
                "error_reason": _("Erreur système lors de l'analyse : {error}").format(error=str(e)),
                "is_system_error": True,
                "error_type": type(e).__name__
            }

    # =====================================================
    # MÉTHODES ABSTRAITES DE Entity
    # =====================================================

    async def process(self, *args, **kwargs) -> Any:
        request = kwargs.get("request", args[0] if args else "")
        if not request:
            return {"result": False, "message": "Aucune requête fournie."}
        llm = kwargs.get("llm")
        return await self.analyze_request(request, kwargs.get("context", {}), llm=llm)

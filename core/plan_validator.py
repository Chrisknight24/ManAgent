"""
core/plan_validator.py
=======================
Validation finale d'un plan proposé par un Solver, avant exécution
("LLM Judge" évoqué en commentaire dans Orchestrator.validate_plan).

Volontairement extrait d'Orchestrator dans sa propre classe — comme
Retriever/SignatureExtractor/MissionCompactor le sont déjà pour Solver —
pour rester testable sans avoir à instancier tout l'Orchestrateur (session
store, mission store, embeddings, event bus...). Orchestrator.validate_plan
construit un PlanValidator avec ce dont il a besoin et lui délègue le
jugement.

Trois responsabilités, dans cet ordre :
1. Détection de motifs récursifs (code déterministe, pas de LLM) : le plan
   proposé a-t-il EXACTEMENT la même structure qu'une tentative précédente
   déjà en échec, pour ce même Solver ?
2. Jugement de conformité par LLM structuré (PlanValidationDecision), qui
   reçoit le signal du point 1 comme un FAIT injecté dans le prompt plutôt
   que de devoir le redécouvrir lui-même à chaque appel.
3. Si le plan est conforme mais jugé nécessiter une confirmation humaine :
   délégation à un callback fourni par l'appelant (Orchestrator branchera
   ça sur le mécanisme Future/call_id déjà utilisé pour les outils externes).
   Sans canal de confirmation disponible, on refuse PAR PRUDENCE — jamais de
   passage silencieux.
"""

from __future__ import annotations

import re
from typing import List, Optional, Callable, Awaitable, Any, Dict, Set, Tuple
from core.plan_models import Plan, PlanValidationDecision, RiskLevel, DepthEscalationDecision, StepType
from core.plan_models import parse_tool_args_json as _tolerant_parse_args
from core.execution_models import PlanAttempt
from core.i18n import _
from utils.logger import Logger


def _normalize_text(text: str) -> str:
    """Normalise un texte pour comparaison sémantique simple (minuscules, sans ponctuation)."""
    if not text:
        return ""
    t = text.lower().strip()
    t = re.sub(r'[\W_]+', ' ', t).strip()
    return t


def _parse_step_args(raw: Any) -> Dict[str, Any]:
    """Arguments d'étape en dict (jamais d'exception, jamais de secret filtré ici).

    P-B (GO 03/11) : source unique = le parseur tolérant de plan_models
    (`parse_tool_args_json`). Un str vide / indéfini reste {} ; un texte
    illisible reste {} ici (aide, pas refus).
    """
    try:
        parsed = _tolerant_parse_args(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _short_value(value: Any, limit: int = 40) -> str:
    """Valeur tronquée pour affichage (anti-fuite de longs secrets/texte)."""
    try:
        text = value if isinstance(value, str) else __import__("json").dumps(value, ensure_ascii=False)
    except Exception:
        text = str(value)
    text = str(text).replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def compare_plan_novelty(plan: Any, previous_attempts: Optional[List[Any]] = None,
                         max_shown: int = 3) -> Optional[str]:
    """Dit SI le plan est nouveau, et OÙ (structure ? arguments ? textes ?).

    Le juge LLM ne voit que des noms d'étapes : sans ce calcul, un plan qui
    corrige juste un argument (ex : touche `lwin` → `WIN`) ressemble à une
    redite et se fait refuser à tort. Fonction pure, sans LLM, testée vite.
    Retourne un bloc texte injecté dans le prompt, ou None (premier plan).
    """
    failed = [a for a in (previous_attempts or [])
              if getattr(a, "outcome", None) in ("failed", "rejected")
              and getattr(a, "proposed_plan", None)]
    if not failed:
        return None

    current_steps = list(getattr(plan, "steps", []) or [])
    current_sig = PlanValidator._plan_step_signature(current_steps)
    current_args = [_parse_step_args(getattr(s, "tool_args_json", "{}")) for s in current_steps]
    current_descs = [_normalize_text(getattr(s, "description", "")) for s in current_steps]

    blocks: List[str] = []
    for attempt in failed[-max_shown:]:
        proposed = getattr(attempt, "proposed_plan", None) or {}
        past_steps = proposed.get("steps", []) if isinstance(proposed, dict) else []
        past_sig = PlanValidator._plan_step_signature(past_steps)
        att_num = getattr(attempt, "attempt_number", "?")

        if past_sig != current_sig:
            blocks.append(
                _("Tentative {n} : STRUCTURE NOUVELLE (outils/types différents) — jugez sur le fond, pas de redite.")
                .format(n=att_num)
            )
            continue

        changes: List[str] = []
        for idx, past in enumerate(past_steps):
            past_id = past.get("id", f"step_{idx + 1}") if isinstance(past, dict) else f"step_{idx + 1}"
            past_args = _parse_step_args(past.get("tool_args_json") if isinstance(past, dict) else {})
            cur_args = current_args[idx] if idx < len(current_args) else {}
            for key in sorted(set(past_args) | set(cur_args)):
                old, new = past_args.get(key), cur_args.get(key)
                if old != new:
                    if key not in past_args:
                        changes.append(f"{past_id}: +{key}={_short_value(new)}")
                    elif key not in cur_args:
                        changes.append(f"{past_id}: -{key} (valait {_short_value(old)})")
                    else:
                        changes.append(f"{past_id}: {key} {_short_value(old)}→{_short_value(new)}")
            past_desc = _normalize_text(past.get("description", "") if isinstance(past, dict) else "")
            if idx < len(current_descs) and past_desc != current_descs[idx]:
                changes.append(_("{sid} : texte d'étape reformulé").format(sid=past_id))

        if not changes:
            blocks.append(
                _("Tentative {n} : IDENTIQUE (même structure, mêmes arguments, mêmes textes) — à examiner avec vigilance ; refusez seulement si aucun changement ne répond à la cause observée.")
                .format(n=att_num)
            )
        else:
            shown = "; ".join(changes[:6])
            blocks.append(
                _("Tentative {n} : MÊME STRUCTURE mais ARGUMENTS MODIFIÉS ({changes}) — ces changements peuvent répondre à la cause. Validez s'ils la traitent, refusez s'ils semblent sans rapport.")
                .format(n=att_num, changes=shown)
            )

    return "\n".join(blocks) if blocks else None


def find_unknown_plan_tools(plan: Any, known_tool_names=None,
                            production_skill_ids=None) -> List[str]:
    """Gate déterministe (fail-fast) : outils/skills du plan qui N'EXISTENT PAS.

    - Étapes `tool_call` avec `tool_name` hors `known_tool_names` → "tool:<nom>".
    - `execute_skill` avec `skill_id` hors `production_skill_ids` → "skill:<id>".
    - Si les référentiels sont None → pas de vérification (rétro-compat).
    Fonction pure, sans LLM, testable vite.
    """
    if known_tool_names is None and production_skill_ids is None:
        return []
    known = set(known_tool_names or [])
    prod = set(production_skill_ids or [])
    unknown: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if not tname or tname not in known:
            unknown.append(f"tool:{tname or '?'}")
            continue
        if tname == "execute_skill" and production_skill_ids is not None:
            sid = ""
            try:
                args = _tolerant_parse_args(getattr(step, "tool_args_json", "{}") or "{}")
                sid = str((args or {}).get("skill_id", "") or "").strip()
            except Exception:
                sid = ""
            if not sid or sid not in prod:
                unknown.append(f"skill:{sid or '?'}")
    return unknown


def _malformed_step_args_details(plan: Any) -> List[Tuple[str, str, str]]:
    """Détails des args d'étape réellement illisibles (P-A/B, GO 03/11).

    Un args est illisible s'il ne parse pas MÊME avec le parseur tolérant
    `parse_tool_args_json` (Cause 1 confirmée : fences, traîne, virgule
    finale, échappements). Retourne une liste de tuples
    `(step_id, erreur_rawjson, snippet_texte_fautif ≤ 80 chars)`
    sans doublon d'id (ordre de première apparition). Fonction pure.
    """
    details: List[Tuple[str, str, str]] = []
    seen: Set[str] = set()
    import json as _json
    for step in getattr(plan, "steps", []) or []:
        raw = getattr(step, "tool_args_json", None)
        if raw is None or (isinstance(raw, str) and raw.strip() in ("", "{}")):
            continue
        if isinstance(raw, dict):
            continue
        parsed = _tolerant_parse_args(raw)
        if isinstance(parsed, dict):
            continue
        sid = str(getattr(step, "id", "") or "?")
        if sid in seen:
            continue
        seen.add(sid)
        err = ""
        _snippet = str(raw).strip() if not isinstance(raw, str) else raw.strip()
        if isinstance(raw, str) and raw.strip():
            try:
                _json.loads(raw)
            except Exception as _e:
                err = str(_e)
        if len(_snippet) > 80:
            _snippet = _snippet[:80] + "…"
        details.append((sid, err, _snippet))
    return details


def find_malformed_step_args(plan: Any) -> List[str]:
    """Gate déterministe (fail-fast) : `tool_args_json` qui ne parse pas.

    P-B (GO 03/11) : la lisibilité est désormais jugée par le parseur
    tolérant `parse_tool_args_json` — un JSON récupérable (fence de code,
    commentaire qui traîne…) n'est PLUS un refus. Seul l'irrécupérable
    refuse.

    Retourne les ids d'étapes fautives, **sans doublon** (un id répété ne doit
    pas produire N lignes identiques dans le message de rejet). Un JSON
    d'args malformé (clés dupliquées, traîne) tuait l'executor avant tout
    appel hôte (Mission-1). Fonction pure, sans LLM, testée vite.
    """
    return [sid for sid, _err, _snip in _malformed_step_args_details(plan)]


def find_duplicate_step_ids(plan: Any) -> List[str]:
    """Ids d'étapes apparaissant plus d'une fois (ordre de première apparition).

    Deux étapes `step_1` écrasent silencieusement `bool_step_1` /
    `data_step_1` dans le registre : la seconde lecture remplace la première.
    Aucun hôte ne peut rattraper ça, donc c'est un refus déterministe.
    Fonction pure.
    """
    counts: Dict[str, int] = {}
    order: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        sid = str(getattr(step, "id", "") or "").strip()
        if not sid:
            continue
        if sid not in counts:
            order.append(sid)
        counts[sid] = counts.get(sid, 0) + 1
    return [sid for sid in order if counts[sid] > 1]


# Outils réservés au validateur/superviseur : le planner ne doit jamais
# les émettre en tool_call (ils contourneraient la politique HITL).
# `force_user_options` RESTE un outil normal (décision Christian).
RESERVED_PLANNER_TOOLS = frozenset({"human_validation"})


def find_reserved_plan_tools(plan: Any) -> List[str]:
    """Étapes tool_call utilisant un outil réservé. Gate déterministe."""
    bad: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname in RESERVED_PLANNER_TOOLS:
            bad.append(str(getattr(step, "id", "?")))
    return bad


# Outils qui ne changent pas le monde : lire, analyser, extraire, charger,
# enquêter. Un plan qui ne contient QUE ceux-là ne peut pas prouver un but
# d'action. Signal NON bloquant (warning), jamais un refus.
_READ_ONLY_PLAN_TOOLS = frozenset({
    "perceive_understand",
    "llm_analyze_data",
    "llm_analyze_multi_data",
    "extract_json_value",
    "load_literal_data",
    "investigate",
    "tool_manager",
})


def find_plan_without_action(plan: Any, read_only_tools=None) -> bool:
    """True si le plan ne contient AUCUNE action matérielle.

    Un plan fait uniquement de lectures/analyses/réponses ne peut pas
    prouver un but d'action : le monde n'a pas changé. Fonction pure, sans
    LLM. Ne juge jamais la validité du plan — seulement un signal.
    """
    steps = list(getattr(plan, "steps", []) or [])
    if not steps:
        return False
    allowed = (
        _READ_ONLY_PLAN_TOOLS if read_only_tools is None else set(read_only_tools)
    )
    for step in steps:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname and tname not in allowed:
            return False
    return True


def _plan_declared_ref_names(steps: Any, upto_index: int) -> set:
    """Noms `$@_...` résolubles à l'exécution au step d'index donné.

    L'executor résout séquentiellement : une référence est légitime si elle
    vise la sortie auto d'un step (`$@_bool_<id>` / `$@_data_<id>`) ou une
    `output_variable_name` déclarée par un step ANTÉRIEUR (même règle de
    préfixes que le registre : `bool_`/`data_` + nom nu + nom brut).
    Fonction pure.
    """
    names: set = set()
    for s in list(steps or [])[:max(0, upto_index)]:
        sid = str(getattr(s, "id", "") or "").strip()
        if sid:
            names.add(f"$@_bool_{sid}")
            names.add(f"$@_data_{sid}")
        raw = getattr(s, "output_variable_name", None)
        if raw and str(raw).strip():
            r = str(raw).strip()
            clean = re.sub(r"^(bool_|data_)+", "", r)
            names.add(f"$@_bool_{clean}")
            names.add(f"$@_data_{clean}")
            names.add(f"$@_{r}")
        target_name = getattr(s, "output_target_name", None)
        if target_name and str(target_name).strip():
            names.add(f"$@_{str(target_name).strip()}")
    return names


_TARGET_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TARGET_REF_RE = re.compile(r"(\$@_|@\$_)([A-Za-z0-9_-]+)")
_META_TARGET_TOOLS = {"perceive_understand", "perceive_action"}
_MISSING = object()


def _target_contract(tools_mgr: Any, tool_name: str) -> Any:
    if tools_mgr is None or not tool_name:
        return None
    getter = getattr(tools_mgr, "get_target_contract", None)
    if not callable(getter):
        return None
    try:
        return getter(tool_name)
    except Exception:
        return None


def _target_producer_modes(contract: Any) -> Set[str]:
    if contract is None:
        return set()
    return {str(producer.mode) for producer in getattr(contract, "producers", ())}


def _active_target_contracts(tools_mgr: Any) -> List[Any]:
    if tools_mgr is None:
        return []
    names: List[str] = []
    names_getter = getattr(tools_mgr, "target_contract_names", None)
    if callable(names_getter):
        try:
            names = list(names_getter())
        except Exception:
            names = []
    if not names:
        contracts = getattr(tools_mgr, "_target_contracts", {}) or {}
        names = list(contracts)
    found = []
    for name in names:
        contract = _target_contract(tools_mgr, name)
        if contract is not None and getattr(contract, "is_effective", False):
            found.append(contract)
    return found


def _step_tool_name(step: Any) -> str:
    return str(getattr(step, "tool_name", "") or "").strip()


def _meta_source_tool(step: Any, args: Dict[str, Any]) -> str:
    if _step_tool_name(step) not in _META_TARGET_TOOLS:
        return ""
    value = args.get("source_tool")
    return str(value).strip() if isinstance(value, str) else ""


def _meta_producer_tool(step: Any, args: Dict[str, Any]) -> str:
    """Outil qui produit réellement la cible d'un méta-outil.

    `target_producer` prime : c'est le producteur final (contrat `produces`).
    Sinon on retombe sur `source_tool` (contrat qui produit en lisant).
    """
    tool_name = _step_tool_name(step)
    if tool_name not in _META_TARGET_TOOLS:
        return ""
    producer = args.get("target_producer")
    if isinstance(producer, str) and producer.strip():
        return producer.strip()
    return _meta_source_tool(step, args)


def _step_target_producer_modes(step: Any, args: Dict[str, Any], tools_mgr: Any) -> Set[str]:
    tool_name = _step_tool_name(step)
    if tool_name in _META_TARGET_TOOLS:
        return _target_producer_modes(
            _target_contract(tools_mgr, _meta_producer_tool(step, args))
        )
    return _target_producer_modes(_target_contract(tools_mgr, tool_name))


def _step_consumer_specs(step: Any, args: Dict[str, Any], tools_mgr: Any) -> Dict[str, Any]:
    specs: Dict[str, Any] = {}
    tool_name = _step_tool_name(step)
    if tool_name in _META_TARGET_TOOLS:
        source = _target_contract(tools_mgr, _meta_source_tool(step, args))
        if source is not None:
            for consumer in getattr(source, "consumers", ()):
                specs[f"source_args.{consumer.param}"] = consumer
        producer_name = args.get("target_producer")
        producer_name = (
            producer_name.strip() if isinstance(producer_name, str) else ""
        )
        if producer_name:
            producer = _target_contract(tools_mgr, producer_name)
            if producer is not None:
                for consumer in getattr(producer, "consumers", ()):
                    specs[f"target_args.{consumer.param}"] = consumer
        if tool_name == "perceive_action":
            action_name = args.get("action_tool")
            action_name = str(action_name).strip() if isinstance(action_name, str) else ""
            action = _target_contract(tools_mgr, action_name)
            if action is not None:
                for consumer in getattr(action, "consumers", ()):
                    specs[f"action_args.{consumer.param}"] = consumer
        return specs
    contract = _target_contract(tools_mgr, tool_name)
    if contract is not None:
        for consumer in getattr(contract, "consumers", ()):
            specs[consumer.param] = consumer
    return specs


def _read_arg_path(args: Any, path: str) -> Any:
    current = args
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def find_target_plan_problems(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Gate deterministe des cibles : contrat, alias et def-use parametre-aware."""
    steps = list(getattr(plan, "steps", []) or [])
    if not steps or tools_mgr is None:
        return []
    active = _active_target_contracts(tools_mgr)
    has_active = bool(active)
    hits: List[str] = []

    aliases: Dict[str, int] = {}
    declared_vars = set()
    for step in steps:
        alias = getattr(step, "output_target_name", None)
        alias = str(alias).strip() if alias else ""
        if alias:
            aliases[alias] = aliases.get(alias, 0) + 1
        raw = getattr(step, "output_variable_name", None)
        if raw and str(raw).strip():
            value = str(raw).strip()
            declared_vars.add(value)
            declared_vars.add(re.sub(r"^(bool_|data_)+", "", value))

    seen_aliases: Set[str] = set()
    for step in steps:
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        step_id = str(getattr(step, "id", "?"))
        tool_name = _step_tool_name(step)
        modes = _step_target_producer_modes(step, args, tools_mgr)
        producer_ok = False

        if tool_name in _META_TARGET_TOOLS:
            # `target_producer` EST la voie d'ancrage : un producteur single
            # ou candidates y est légitime, c'est lui qui lie le nom local.
            # Via `source_tool` seul, on garde la règle historique (un
            # producteur single se consomme directement).
            _declared_producer = str(args.get("target_producer") or "").strip()
            producer_ok = ("candidates" in modes) or bool(
                _declared_producer and modes
            )
            if "single" in modes and not _declared_producer:
                hits.append(
                    f"{step_id}: producteur 'single' enveloppe dans "
                    f"'{tool_name}' (appelez-le directement)"
                )
            # Flux composite (phase 2b) : source de candidates + producteur
            # consommateur. Les DEUX déclarations sont exigées ; sans elles,
            # l'ancrage ne peut pas être frais et le plan serait un pari.
            _declared_source = _meta_source_tool(step, args)
            if _declared_producer and _declared_source:
                _source_contract = _target_contract(tools_mgr, _declared_source)
                if _source_contract is None or not getattr(
                    _source_contract, "producers", ()
                ):
                    hits.append(
                        f"{step_id}: source '{_declared_source}' ne déclare pas "
                        "de candidates (produces) pour le flux composite"
                    )
                _producer_decl = _target_contract(tools_mgr, _declared_producer)
                if _producer_decl is None or not getattr(
                    _producer_decl, "consumers", ()
                ):
                    hits.append(
                        f"{step_id}: producteur '{_declared_producer}' ne déclare "
                        "aucun consommateur (consumes) pour le flux composite"
                    )
        else:
            # Un appel direct a un producteur de candidates n'est plus un refus :
            # la perception directe est autorisee. Si sa sortie n'est pas
            # consommee, elle devient un avertissement pour la convergence
            # (voir find_unconsumed_perception_outputs). La validation des
            # cibles (alias, def-use, collisions) reste, elle, bloquante.
            producer_ok = "single" in modes

        raw_alias = getattr(step, "output_target_name", None)
        raw_alias = str(raw_alias) if raw_alias else ""
        alias = raw_alias.strip()
        if alias:
            if not has_active:
                hits.append(
                    f"{step_id}: output_target_name exige un target_contract actif"
                )
            if raw_alias != alias:
                hits.append(
                    f"{step_id}: output_target_name ne doit pas contenir d'espaces"
                )
            if not _TARGET_ALIAS_RE.fullmatch(alias):
                hits.append(f"{step_id}: output_target_name invalide {alias!r}")
            if alias.startswith(("data_", "bool_")):
                hits.append(
                    f"{step_id}: output_target_name ne prend pas de prefixe data_/bool_"
                )
            if aliases.get(alias, 0) > 1:
                hits.append(f"{step_id}: collision de cible {alias!r}")
            if alias in declared_vars:
                hits.append(
                    f"{step_id}: collision entre cible et variable {alias!r}"
                )
            if not producer_ok:
                hits.append(
                    f"{step_id}: output_target_name interdit sur '{tool_name}' "
                    "(producteur de cibles ou meta-outil de selection requis)"
                )

        consumer_specs = _step_consumer_specs(step, args, tools_mgr)
        future_aliases = {
            name
            for name, count in aliases.items()
            if count and name not in seen_aliases
        }

        def _scan(value: Any, path: str) -> None:
            if isinstance(value, dict):
                for key, sub in value.items():
                    _scan(sub, f"{path}.{key}" if path else str(key))
                return
            if isinstance(value, list):
                for item_index, sub in enumerate(value):
                    _scan(sub, f"{path}[{item_index}]")
                return
            if not isinstance(value, str):
                return
            stripped = value.strip()
            for match in _TARGET_REF_RE.finditer(stripped):
                name = match.group(2)
                full = match.group(0)
                consumer = consumer_specs.get(path)
                if name in seen_aliases:
                    if consumer is None:
                        hits.append(
                            f"{step_id}: {path} utilise le nom de cible "
                            f"{full} hors argument consommateur"
                        )
                    elif stripped != full:
                        hits.append(
                            f"{step_id}: {path} doit contenir exactement le nom "
                            f"de cible {full}"
                        )
                elif name in future_aliases:
                    hits.append(
                        f"{step_id}: {path} utilise {full} avant sa production"
                    )

        _scan(args, "")

        for path, consumer in consumer_specs.items():
            value = _read_arg_path(args, path)
            if value is _MISSING:
                if getattr(consumer, "required", True):
                    hits.append(
                        f"{step_id}: {path} exige un nom local de cible "
                        "($@_<nom>) produit avant l'action"
                    )
                continue
            if getattr(consumer, "raw_allow", False):
                continue
            if not isinstance(value, str) or not value.strip():
                if getattr(consumer, "required", True):
                    hits.append(
                        f"{step_id}: {path} exige un nom local de cible "
                        "($@_<nom>) produit avant l'action"
                    )
                continue
            stripped = value.strip()
            if stripped == "$TARGET" and tool_name == "perceive_action":
                continue
            if _TARGET_REF_RE.fullmatch(stripped):
                continue
            hits.append(
                f"{step_id}: {path} doit utiliser un nom local de cible "
                f"($@_...), pas {_short_value(stripped)}. "
                "Produisez d'abord cette cible dans une étape antérieure "
                "(outil producteur, ou méta-outil de sélection avec "
                "source_tool/target_producer + output_target_name), puis "
                "passez $@_<nom> ici."
            )

        if alias:
            seen_aliases.add(alias)

    return hits


def find_unresolved_plan_refs(plan: Any, target_consumers: Optional[Dict[str, Any]] = None, extra_names: Optional[Any] = None) -> List[str]:
    """Références devinées dans les args (gate anti-devinettes, 100% générique).

    Refuse, quel que soit l'outil ou le nom d'argument :
    - la valeur littérale "null" (toute casse, valeur entière) : aucun hôte
      ne peut agir sur "null", c'est toujours une devinette ;
    - les refs avec joker (`*`) ou nom vide (`$@_data_`, `$@__`) : syntaxe
      invalide, jamais résoluble à l'exécution ;
    - les refs bien formées vers un nom inconnu : ni sortie auto d'un step
      (`$@_bool_<id>` / `$@_data_<id>`), ni `output_variable_name` déclarée
      par un step ANTÉRIEUR du même plan (résolution séquentielle : une
      sortie n'existe qu'après l'exécution de son step).
    Chaînes vides "" restent autorisées (défauts légitimes). Fonction pure.
    `target_consumers` ({outil: {paramètres}}) oriente le message vers
    `output_target_name` quand la référence non résolue alimente un
    paramètre consommateur de cible.
    `extra_names` : noms DÉJÀ connus du runtime (registre de cibles, monde
    observé). Un nom qui y figure ne peut pas être une devinette — le refuser
    coûtait une tentative et des tokens pour rien. Accepte un itérable ou un
    callable sans argument (résolution paresseuse).
    Retourne ["step_id: chemin.argument=valeur", ...].
    """
    hits: List[str] = []
    steps = list(getattr(plan, "steps", []) or [])
    _targets = target_consumers if isinstance(target_consumers, dict) else {}
    _extra: set = set()
    try:
        _resolved = extra_names() if callable(extra_names) else extra_names
        for name in _resolved or ():
            text = str(name or "").strip()
            if not text:
                continue
            _extra.add(text if text.startswith("$@_") else f"$@_{text}")
    except Exception:
        _extra = set()

    def _scan(value: Any, path: str, step_id: str, allowed: set, target_params: set) -> None:
        if isinstance(value, dict):
            for key, sub in value.items():
                _scan(sub, f"{path}.{key}" if path else str(key), step_id, allowed, target_params)
        elif isinstance(value, list):
            for idx, sub in enumerate(value):
                _scan(sub, f"{path}[{idx}]", step_id, allowed, target_params)
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped.lower() == "null":
                hits.append(f"{step_id}: {path}=null")
            elif "*" in stripped and ("$@_" in stripped or "@$_" in stripped):
                hits.append(f"{step_id}: {path}={_short_value(stripped)}")
            elif stripped.startswith("$@_") or stripped.startswith("@$_"):
                core = stripped[3:] if stripped.startswith("$@_") else stripped[3:]
                if not core.strip("_"):
                    hits.append(f"{step_id}: {path}={_short_value(stripped)}")
                elif f"$@_{core}" in allowed:
                    pass
                else:
                    _leaf = path.rsplit(".", 1)[-1]
                    if _leaf in target_params:
                        _hint = _(
                            "inconnu : déclarez ce nom via output_target_name "
                            "sur l'outil producteur de cible (step antérieur)"
                        )
                    else:
                        _hint = _(
                            "inconnu : déclarez via output_variable_name "
                            "d'un step antérieur"
                        )
                    hits.append(
                        f"{step_id}: {path}={_short_value(stripped)} ({_hint})"
                    )

    for idx, step in enumerate(steps):
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        _tool = str(getattr(step, "tool_name", "") or "")
        _target_params = set(_targets.get(_tool) or ())
        _scan(
            args,
            "",
            str(getattr(step, "id", "?")),
            set(_plan_declared_ref_names(steps, idx)) | _extra,
            _target_params,
        )
    return hits


def find_skill_missing_params(plan: Any, skill_required_params: Optional[Dict[str, List[str]]] = None) -> Dict[str, List[str]]:
    """Étapes execute_skill dont des paramètres requis manquent (avertissement, jamais rejet).

    skill_required_params : {skill_id: [noms requis]}. Retourne {step_id: [noms manquants]}.
    Manquant = absent, vide, ou placeholder non résolu (@$_param_... / $@_...).
    Sans référentiel (None) : rien à dire (rétro-compat). Fonction pure, testée vite.
    """
    if not skill_required_params:
        return {}
    missing: Dict[str, List[str]] = {}
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        if (getattr(step, "tool_name", None) or "").strip() != "execute_skill":
            continue
        try:
            args = _tolerant_parse_args(getattr(step, "tool_args_json", "{}") or "{}")
        except Exception:
            continue
        if not isinstance(args, dict):
            continue
        sid = str((args.get("skill_id", "") or "")).strip()
        required = skill_required_params.get(sid) or []
        if not required:
            continue
        params = args.get("parameters") or {}
        if not isinstance(params, dict):
            params = {}
        lacking = []
        for name in required:
            val = params.get(name)
            if val is None or (isinstance(val, str) and not val.strip()):
                lacking.append(name)
            elif isinstance(val, str) and ("@$_param_" in val or "$@_" in val):
                lacking.append(name)
        if lacking:
            missing[str(getattr(step, "id", "?"))] = lacking
    return missing


def find_declared_unused_outputs(plan: Any) -> List[str]:
    """Sorties déclarées jamais réutilisées (signal de confusion, JAMAIS un refus).

    Une `output_variable_name` déclarée mais jamais référencée par un step
    postérieur (args, réponse, contexte, condition) sent la confusion du
    planner (deux schémas de nommage mélangés, cf. M5 `data_address_bar_cell`
    vs auto). On signale (event), on ne bloque pas : la mission peut réussir
    sans réutiliser une sortie. Fonction pure.
    Retourne ["step_id: nom", ...].
    """
    try:
        steps = list(getattr(plan, "steps", []) or [])
        declared: List[tuple] = []
        for idx, step in enumerate(steps):
            raw = getattr(step, "output_variable_name", None)
            if raw and str(raw).strip():
                declared.append((idx, str(getattr(step, "id", "?")), str(raw).strip()))
        if not declared:
            return []
        unused: List[str] = []
        for idx, sid, name in declared:
            clean = re.sub(r"^(bool_|data_)+", "", name)
            needles = {f"$@_bool_{clean}", f"$@_data_{clean}", f"$@_{name}", clean}
            used = False
            for later in steps[idx + 1:]:
                hay = " ".join([
                    str(getattr(later, "tool_args_json", "") or ""),
                    str(getattr(later, "response_text", "") or ""),
                    str(getattr(later, "step_context", "") or ""),
                    str(getattr(later, "execute_if", "") or ""),
                    str(getattr(later, "description", "") or ""),
                ])
                if any(n in hay for n in needles):
                    used = True
                    break
            if not used:
                unused.append(f"{sid}: {name}")
        return unused
    except Exception:
        return []


def _is_wait_step(step: Any, args: Optional[Dict[str, Any]] = None) -> bool:
    """True si l'étape est une attente/contrôle, pas une lecture à interpréter."""
    if args is None:
        try:
            args = _tolerant_parse_args(getattr(step, "tool_args_json", "{}") or "{}")
        except Exception:
            args = {}
    if isinstance(args, dict):
        if str(args.get("mode") or "").strip().lower() == "wait":
            return True
        if args.get("wait_mode"):
            return True
    try:
        _args_txt = str(getattr(step, "tool_args_json", "") or "")
    except Exception:
        _args_txt = ""
    return bool(re.search(r'"mode"\s*:\s*"wait"|wait_mode|"wait"', _args_txt))


def _perception_step_needles(step: Any) -> Set[str]:
    sid = str(getattr(step, "id", "?"))
    needles = {f"$@_bool_{sid}", f"$@_data_{sid}"}
    raw = getattr(step, "output_variable_name", None)
    if raw and str(raw).strip():
        r = str(raw).strip()
        clean = re.sub(r"^(bool_|data_)+", "", r)
        needles.update({f"$@_bool_{clean}", f"$@_data_{clean}", f"$@_{r}"})
    # Une cible produite est une sortie à part entière : la consommer via
    # `$@_<output_target_name>` est un usage légitime.
    target_name = getattr(step, "output_target_name", None)
    if target_name and str(target_name).strip():
        needles.add(f"$@_{str(target_name).strip()}")
    return needles


def _perception_step_is_consumed(step: Any, steps: List[Any], idx: int) -> bool:
    """True si une étape postérieure référence la sortie de cette perception."""
    needles = _perception_step_needles(step)
    later_text = " ".join(
        " ".join([
            str(getattr(later, "tool_args_json", "") or ""),
            str(getattr(later, "response_text", "") or ""),
            str(getattr(later, "step_context", "") or ""),
            str(getattr(later, "execute_if", "") or ""),
            str(getattr(later, "description", "") or ""),
            str(getattr(later, "result_context", "") or ""),
        ])
        for later in steps[idx + 1:]
    )
    if any(n in later_text for n in needles):
        return True
    if re.search(r'"wait"|wait_mode|WAIT', later_text):
        return True
    return False


def find_unconsumed_perception_steps(
    plan: Any,
    perception_tools: Any = None,
    tools_mgr: Any = None,
) -> List[Tuple[str, str, str]]:
    """Perceptions dont la sortie n'est lue par aucune étape postérieure.

    Retourne `[(step_id, tool_name, output_variable_name), ...]`. Fonction pure.
    Exemptions : wait/settling (rien à consommer) et flux de ciblage réel
    (`_tool_feeds_target_flow`) : si la réparation proactive a sciemment
    laissé l'étape intacte parce qu'un consommateur aval utilise ses
    candidates, l'avertissement ne doit pas la traiter comme morte. Sans
    `tools_mgr`, on conserve l'ancien comportement (aucune exemption de flux).
    """
    try:
        perc = set(perception_tools or []) | {"perceive_understand", "perceive_action"}
        steps = list(getattr(plan, "steps", []) or [])
        hits: List[Tuple[str, str, str]] = []
        for idx, step in enumerate(steps):
            stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
            if stype != "tool_call":
                continue
            tname = (getattr(step, "tool_name", None) or "").strip()
            if tname not in perc:
                continue
            if _is_wait_step(step):
                continue
            if _perception_step_is_consumed(step, steps, idx):
                continue
            if tools_mgr is not None and _tool_feeds_target_flow(step, steps, idx, tools_mgr):
                continue
            sid = str(getattr(step, "id", "?"))
            var = str(getattr(step, "output_variable_name", "") or "").strip()
            hits.append((sid, tname, var))
        return hits
    except Exception:
        return []


def find_unconsumed_perception_outputs(
    plan: Any,
    perception_tools: Any = None,
    tools_mgr: Any = None,
) -> List[str]:
    """Version texte (planner/plan) de `find_unconsumed_perception_steps`.

    Un step de perception dont AUCUNE sortie n'est référencée par un step
    postérieur est signalé : la gate laisse passer, la convergence finale
    tranche avec prudence. Fonction pure.
    """
    hits: List[str] = []
    for sid, _tname, _var in find_unconsumed_perception_steps(
        plan, perception_tools, tools_mgr=tools_mgr
    ):
        hits.append(
            f"{sid} : sortie non lue après (ex $@_data_{sid}) — branchez dessus ou supprimez. "
            f"Exemple : ajoutez un step avec execute_if: \"$@_bool_{sid} == True\" (oui/non), "
            f"ou passez $@_data_{sid} en argument d'un step suivant."
        )
    return hits


def find_unconsumed_any_outputs(plan: Any, perception_tools: Any = None) -> List[str]:
    """Sorties `expected_result: "any"` jamais consommées (avertissement, jamais refus).

    `any` sert à brancher sur une valeur : si aucune étape postérieure ne
    référence la sortie (auto `$@_bool/data_<id>` ou nommée), le plan capture
    une valeur qu'il n'exploite pas. On le signale à la convergence finale,
    sans bloquer : la mission peut réussir sans réutiliser cette sortie.
    Les étapes de perception sont exclues : `find_unconsumed_perception_outputs`
    couvre déjà ce cas (pas de double avertissement).
    Fonction pure. Retourne ["step_id: motif", ...].
    """
    try:
        perc = set(perception_tools or []) | {"perceive_understand", "perceive_action"}
        steps = list(getattr(plan, "steps", []) or [])
        hits: List[str] = []
        for idx, step in enumerate(steps):
            stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
            if stype != "tool_call":
                continue
            expected = str(getattr(step, "expected_result", "") or "").strip().lower()
            if expected != "any":
                continue
            tname = (getattr(step, "tool_name", None) or "").strip()
            if tname in perc:
                continue
            args_txt = str(getattr(step, "tool_args_json", "") or "")
            if re.search(r'"mode"\s*:\s*"wait"|wait_mode|"wait"', args_txt):
                continue
            sid = str(getattr(step, "id", "?"))
            needles = {f"$@_bool_{sid}", f"$@_data_{sid}"}
            raw = getattr(step, "output_variable_name", None)
            if raw and str(raw).strip():
                r = str(raw).strip()
                clean = re.sub(r"^(bool_|data_)+", "", r)
                needles.update({f"$@_bool_{clean}", f"$@_data_{clean}", f"$@_{r}"})
            # Une cible produite est une sortie à part entière : la consommer
            # via `$@_<output_target_name>` est un usage légitime (mission
            # YouTube : step_4/step_7 étaient signalés à tort).
            target_name = getattr(step, "output_target_name", None)
            if target_name and str(target_name).strip():
                needles.add(f"$@_{str(target_name).strip()}")
            later_text = " ".join(
                " ".join([
                    str(getattr(later, "tool_args_json", "") or ""),
                    str(getattr(later, "response_text", "") or ""),
                    str(getattr(later, "step_context", "") or ""),
                    str(getattr(later, "execute_if", "") or ""),
                    str(getattr(later, "description", "") or ""),
                    str(getattr(later, "result_context", "") or ""),
                ])
                for later in steps[idx + 1:]
            )
            if any(n in later_text for n in needles):
                continue
            hits.append(
                f"{sid} : sortie 'any' non lue — branchez dessus "
                f"(ex : execute_if: \"$@_bool_{sid} == false\") ou retirez 'any'. "
                f"Ce n'est pas un échec : la valeur n'est simplement pas exploitée."
            )
        return hits
    except Exception:
        return []


def _tool_parameters(tools_mgr: Any, tool_name: str) -> Dict[str, Any]:
    """Schéma de paramètres d'un outil, ou {} si indisponible (pur)."""
    if tools_mgr is None or not tool_name:
        return {}
    tools = getattr(tools_mgr, "_tools", None)
    if isinstance(tools, dict):
        meta = tools.get(tool_name)
        if isinstance(meta, dict):
            params = meta.get("parameters")
            if isinstance(params, dict):
                return params
    getter = getattr(tools_mgr, "get_tool_parameters", None)
    if callable(getter):
        try:
            params = getter(tool_name)
        except Exception:
            return {}
        return params if isinstance(params, dict) else {}
    return {}


def _missing_required_names(params: Any, args: Any) -> List[str]:
    """Noms requis absents (ou vides) pour un schéma et des args donnés.

    Un `default` déclaré par le schéma rend l'absence légitime : l'exécution
    l'appliquera. Aucune conclusion si le schéma ne déclare pas `required`.
    """
    required = params.get("required") if isinstance(params, dict) else None
    if not isinstance(required, list) or not required:
        return []
    if not isinstance(args, dict):
        args = {}
    properties = params.get("properties") if isinstance(params, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    missing: List[str] = []
    for name in required:
        if not isinstance(name, str) or not name.strip():
            continue
        value = args.get(name)
        if value is not None and str(value).strip() != "":
            continue
        prop = properties.get(name)
        if isinstance(prop, dict) and "default" in prop:
            continue
        missing.append(name)
    return missing


def _nested_source_args(step: Any, args: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Sous-appel réel d'un méta-outil de perception/cible (source_tool)."""
    if _step_tool_name(step) not in _META_TARGET_TOOLS or not isinstance(args, dict):
        return []
    source_tool = args.get("source_tool")
    if not isinstance(source_tool, str) or not source_tool.strip():
        return []
    source_tool = source_tool.strip()
    raw = args.get("source_args")
    if isinstance(raw, dict):
        source_args = raw
    elif isinstance(raw, str):
        source_args = _parse_step_args(raw)
    else:
        source_args = {}
    return [(source_tool, source_args)]


def find_missing_required_args(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Refuse un appel qui omet un argument déclaré `required` par le schéma.

    Un refus de l'hôte APRÈS dispatch coûte une tentative entière (mission 2 :
    `vision` sans `mode`, 08:42:59 — le plan suivant a dû être régénéré). Le
    schéma de l'outil le dit AVANT : autant le dire avant, sans appeler le
    juge ni l'hôte.

    Les méta-outils `perceive_understand` / `perceive_action` délèguent à
    `source_tool` : leurs `source_args` sont validés contre le schéma de CET
    outil, pas contre celui du méta-outil. Le plan `perceive_understand`
    `source_tool="vision"` + `source_args={}` échouait ainsi à l'exécution
    (« Paramètre requis 'mode' manquant »).

    Structurel : aucune liste d'outils, aucun nom d'argument. Si le schéma ne
    déclare pas `required` (cas d'un hôte qui omet ce champ), aucune
    conclusion : le harnais ne devine pas. Fonction pure.
    """
    hits: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tool_name = str(getattr(step, "tool_name", "") or "")
        if not tool_name:
            continue
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        if not isinstance(args, dict):
            continue
        sid = str(getattr(step, "id", "?"))
        params = _tool_parameters(tools_mgr, tool_name)
        missing = _missing_required_names(params, args)
        if missing:
            hits.append(
                f"{sid}: argument(s) requis absent(s) "
                f"pour '{tool_name}' : {', '.join(missing)}"
            )
        for source_tool, source_args in _nested_source_args(step, args):
            source_missing = _missing_required_names(
                _tool_parameters(tools_mgr, source_tool), source_args
            )
            if source_missing:
                hits.append(
                    f"{sid}: source_args de '{tool_name}' -> '{source_tool}' : "
                    f"argument(s) requis absent(s) : {', '.join(source_missing)}"
                )
    return hits


def _is_keyboard_like(tools_mgr: Any, tool_name: str) -> bool:
    """Signature d'un clavier : le schéma déclare `key` ou `hotkey`."""
    params = _tool_parameters(tools_mgr, tool_name)
    properties = params.get("properties") if isinstance(params, dict) else None
    return isinstance(properties, dict) and (
        "key" in properties or "hotkey" in properties
    )


def _single_char_text(args: Any) -> str:
    """Caractère unique envoyé via un argument texte, sinon "" (pur)."""
    if not isinstance(args, dict):
        return ""
    mode = str(args.get("mode") or "").strip().lower()
    text = args.get("text")
    if mode and mode != "text":
        return ""
    if not isinstance(text, str):
        return ""
    candidate = text.strip()
    if len(candidate) != 1 or candidate.isspace():
        return ""
    return candidate


def find_blind_keystroke_runs(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Refuse une **marche de frappes** : 3+ caractères isolés d'affilée.

    Un caractère unique envoyé à un clavier est ambigu : il peut être une
    saisie légitime ou un accélérateur deviné (menu contextuel). Une séquence
    de trois frappes d'un caractère, sur le même outil, sans aucune étape
    d'observation intercalée, n'est jamais une saisie : c'est une supposition
    sur des raccourcis (mission bureau : `"o"`, `"n"`, `"b"` — l'un d'eux
    ouvrait un programme).

    Détection structurelle : aucune liste de touches, aucun nom d'outil. Une
    saisie réelle dépasse un caractère ; un enchaînement de trois n'est
    accepté que s'il est entrecoupé d'observation ou de cible nommée.
    Fonction pure.
    """
    steps = [
        step
        for step in (getattr(plan, "steps", []) or [])
        if str(
            getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        )
        == "tool_call"
    ]
    hits: List[str] = []
    # Une marche = 3 frappes d'un caractère consécutives sur le même outil.
    # Toute autre étape (observation, action sur cible) remet le compteur à 0 :
    # c'est l'absence de preuve intercalée qui est fautive, pas la frappe.
    run: List[str] = []
    run_tool = ""
    for step in steps:
        tool_name = str(getattr(step, "tool_name", "") or "")
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        char = _single_char_text(args) if _is_keyboard_like(tools_mgr, tool_name) else ""
        sid = str(getattr(step, "id", "?"))
        if char and (not run or tool_name == run_tool):
            run.append(char)
            run_tool = tool_name
            if len(run) == 3:
                hits.append(
                    f"{sid}: trois frappes d'un caractère d'affilée "
                    f"({', '.join(repr(c) for c in run)}) sur '{tool_name}' sans "
                    "observation intercalée — ce sont des raccourcis supposés, "
                    "pas une saisie. Ouvrez d'abord le menu dans une étape "
                    "prouvée, puis agissez sur une cible nommée."
                )
            continue
        if char:
            run = [char]
            run_tool = tool_name
        else:
            run = []
            run_tool = ""
    return hits


def find_unguarded_keystroke_warnings(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Signale (sans refuser) une frappe d'un caractère unique.

    Une saisie d'un caractère est légitime (champ de recherche, lettre de
    conduite). On ne la refuse pas : on rappelle au juge du plan qu'un
    accélérateur n'est prouvé que par une observation, jamais par le texte de
    l'étape. Fonction pure.
    """
    out: List[str] = []
    for step in (getattr(plan, "steps", []) or []):
        stype = str(
            getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        )
        if stype != "tool_call":
            continue
        tool_name = str(getattr(step, "tool_name", "") or "")
        if not _is_keyboard_like(tools_mgr, tool_name):
            continue
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        char = _single_char_text(args)
        if not char:
            continue
        out.append(
            _(
                "Étape {sid} : frappe du caractère unique {char!r}. Un "
                "raccourci n'est prouvé que si le menu est ouvert par une "
                "étape et si l'élément visé est nommé dans une observation ; "
                "sinon préférez une cible nommée."
            ).format(sid=str(getattr(step, "id", "?")), char=char)
        )
    return out


def find_target_kind_mismatches(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Refuse un consommateur qui exige un type de cible non prouvé.

    Agnostique : le vocabulaire (`ui`, `img`, ...) et le nom du paramètre de
    type (`kind_param`) viennent du manifeste de l'hôte. On ne vérifie que
    lorsque le consommateur déclare `accepts` ET que le producteur fixe
    explicitement un type incompatible. Sans déclaration : aucune conclusion
    (rétro-compatibilité totale).

    Mission YouTube : `target` produisait `kind=auto` (résolu en image) puis
    `keyboard` le consommait — refus hôte APRÈS 4 étapes exécutées.
    """
    if tools_mgr is None:
        return []
    steps = list(getattr(plan, "steps", []) or [])
    if not steps:
        return []

    produced: Dict[str, Dict[str, Any]] = {}
    for step in steps:
        alias = str(getattr(step, "output_target_name", "") or "").strip()
        if not alias:
            continue
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        if not isinstance(args, dict):
            args = {}
        tool_name = _step_tool_name(step)
        if tool_name in _META_TARGET_TOOLS:
            producer_name = _meta_producer_tool(step, args)
            raw_target_args = args.get("target_args")
            target_args = raw_target_args if isinstance(raw_target_args, dict) else {}
        else:
            producer_name = tool_name
            target_args = args
        contract = _target_contract(tools_mgr, producer_name)
        kind_param = None
        if contract is not None:
            for producer in getattr(contract, "producers", ()):
                if getattr(producer, "kind_param", None):
                    kind_param = str(producer.kind_param)
                    break
        kind_param = kind_param or "kind"
        explicit_kind = target_args.get(kind_param) if isinstance(target_args, dict) else None
        produced[alias] = {
            "step": step,
            "kind_param": kind_param,
            "kind": str(explicit_kind).strip() if explicit_kind is not None else "",
        }

    hits: List[str] = []
    for step in steps:
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        if not isinstance(args, dict):
            continue
        step_id = str(getattr(step, "id", "?"))
        specs = _step_consumer_specs(step, args, tools_mgr)
        for path, consumer in specs.items():
            accepts = tuple(getattr(consumer, "accepts", ()) or ())
            if not accepts:
                continue
            value = _read_arg_path(args, path)
            if not isinstance(value, str):
                continue
            match = _TARGET_REF_RE.fullmatch(value.strip())
            if not match:
                continue
            alias = match.group(2)
            info = produced.get(alias)
            if info is None:
                continue
            kind = info["kind"]
            if not kind:
                continue
            if kind not in accepts:
                hits.append(
                    f"{step_id}: {path} exige un type de cible {list(accepts)} ; "
                    f"'{alias}' est produit avec {info['kind_param']}='{kind}' "
                    f"(step {getattr(info['step'], 'id', '?')}) — fixez un type "
                    "compatible ou changez de consommateur"
                )
    return hits


_ENTER_HINT_RE = re.compile(r"\b(entr[ée]e?|enter|return)\b", re.IGNORECASE)
_ENTER_STEP_RE = re.compile(
    r'"key"\s*:\s*"enter"|"hotkey"\s*:\s*"[^"]*\benter\b', re.IGNORECASE
)


def find_strategy_step_gaps(plan: Any, strategy: Any = None) -> List[str]:
    """Signale une stratégie explicite qu'aucun step n'implémente.

    Cas réel : le recul du 06/11 disait « valider avec la touche Entrée » dès
    12:33:18, mais la tentative 3 a encodé `\\n` dans `text`. Un signal de
    validation (avertissement, jamais refus) rend l'oubli visible.
    """
    text = str(strategy or "")
    if not _ENTER_HINT_RE.search(text):
        return []
    for step in getattr(plan, "steps", []) or []:
        args_txt = str(getattr(step, "tool_args_json", "") or "")
        if _ENTER_STEP_RE.search(args_txt):
            return []
    return [
        "la stratégie demandée mentionne explicitement Entrée, mais aucun step "
        "ne frappe `enter` (mode=key/hotkey) — la validation de saisie risque "
        "d'être oubliée"
    ]


def find_invalid_perceive_sources(plan: Any, known_tool_names=None) -> List[str]:
    """Sources de `perceive_understand` inconnues (gate anti-nom-en-dur).

    Agnostique (indépendant de l'hôte) : jamais de nom en dur ici.
    On refuse seulement une source qui n'est ni au manifeste connu
    ni une variable déjà disponible (source_data).
    Sans référentiel (None) : pas de vérification (rétro-compat).
    Fonction pure, testable vite.
    Retourne ["step_id: source_tool=X", ...].
    """
    if known_tool_names is None:
        return []
    known = set(known_tool_names or [])
    bad: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname != "perceive_understand":
            continue
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        src_tool = str(args.get("source_tool") or "").strip()
        src_data = str(args.get("source_data") or "").strip()
        producer = str(args.get("target_producer") or "").strip()
        if src_data:
            continue
        if producer and producer not in known:
            bad.append(f"{getattr(step, 'id', '?')}: target_producer={producer}")
            continue
        if not src_tool:
            continue  # déjà refusé par Pydantic (source requise)
        if src_tool not in known:
            bad.append(f"{getattr(step, 'id', '?')}: source_tool={src_tool}")
    return bad


def find_mechanical_perception_criteria(plan: Any, perception_tool_names=None) -> List[str]:
    """BUG-4/6 : critère mécanique (true/false/any) sur une étape de PERCEPTION.

    Un `expected_result` mécanique ne prouve rien : l'outil peut avoir rendu un
    cadre SANS la cible et l'étape passerait quand même. Signal de qualité de
    plan (jamais un refus) pour pousser vers un critère qui engage le monde.
    Fonction pure, testable vite.
    Retourne ["step_id: expected_result='true' (perceive_understand)", ...].
    """
    perception = {"perceive_understand", "perceive_action"}
    perception |= set(perception_tool_names or set())
    out: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname not in perception:
            continue
        exp = str(getattr(step, "expected_result", "") or "").strip().lower()
        if exp in ("true", "false", "any"):
            out.append(f"{getattr(step, 'id', '?')}: expected_result='{exp}' ({tname})")
    return out


def find_direct_perception_calls(plan: Any, perception_tool_names=None, tool_returns=None) -> List[str]:
    """Étapes tool_call directes vers un outil de perception externe.

    Ce n'est plus une gate : un appel direct est autorisé. Cette fonction
    sert à les signaler au juge du plan et à cibler la réparation proactive
    des perceptions non consommées (`repair_direct_perception_calls`).
    Sans référentiel (None) : pas de vérification (rétro-compat).

    Doctrine « outil hôte = source de données brutes » : `perceive_understand`
    reste la voie d'interprétation recommandée, mais un appel direct dont la
    sortie est exploitée n'est pas une faute. `tool_returns` reste accepté
    pour la compatibilité des appelants.
    """
    if not perception_tool_names:
        return []
    targets = set(perception_tool_names)
    bad: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname in targets:
            bad.append(str(getattr(step, "id", "?")))
    return bad


def _observation_question(step: Any, mission_goal: str = "") -> str:
    """Question par défaut d'un `perceive_understand` issu d'une réparation.

    Priorité : question déjà portée par l'appel (peu probable pour un outil
    hôte, mais on ne l'écrase pas) > discours générique d'observation. Le
    discours générique demande aussi des conseils d'action : c'est la seule
    consigne « orientée action » du dispositif, et elle vit ici, dans la
    question du perceive réparé — jamais dans le warning de convergence.
    """
    try:
        args = _tolerant_parse_args(getattr(step, "tool_args_json", "{}") or "{}")
    except Exception:
        args = {}
    if isinstance(args, dict):
        existing = str(args.get("question") or "").strip()
        if existing:
            return existing
    subject = str(mission_goal or "").strip()
    if not subject:
        subject = str(getattr(step, "description", "") or "").strip()
    if not subject:
        subject = _("la mission en cours")
    return _(
        "Décris ce que tu observes, en lien avec l'objectif : {subject}. "
        "Indique aussi quelles actions permettraient d'atteindre cet objectif."
    ).format(subject=subject)


def _tool_feeds_target_flow(step: Any, steps: List[Any], idx: int, tools_mgr: Any) -> bool:
    """True si réparer cette étape casserait un flux de ciblage en aval.

    Un outil qui produit des cibles et qu'une étape postérieure consomme
    RÉELLEMENT ne doit pas être transformé en lecture texte : le consommateur
    attend une cible structurée ou les candidates de cette perception.

    « Réellement » est important : la version précédente bloquait dès qu'une
    étape postérieure avait des consommateurs de cible, même quand elle ne
    touchait pas la sortie de cette perception (cas vécu plan-00095 : vision
    puis `target {"cell": "c5"}` ; la vision était morte mais le garde-fou
    sautait la réparation). On ne bloque donc plus que sur deux signaux
    précis :

    - un méta-outil postérieur qui déclare cette perception comme source
      (`source_tool` / `target_producer`) ;
    - une étape postérieure qui passe une valeur BRUTE dans un paramètre
      consommant un scope que cette perception produit (`preset` tN pour une
      perception de candidates, par exemple). Une référence `$@_...` est déjà
      couverte par `_perception_step_is_consumed`.
    """
    if tools_mgr is None:
        return False
    tool_name = _step_tool_name(step)
    contract = _target_contract(tools_mgr, tool_name)
    if contract is None or not list(getattr(contract, "producers", ()) or ()):
        return False
    producer_scopes = {
        str(getattr(producer, "scope", "") or "").strip()
        for producer in getattr(contract, "producers", ()) or ()
    }
    producer_scopes.discard("")

    for later in steps[idx + 1:]:
        later_name = _step_tool_name(later)
        try:
            later_args = _tolerant_parse_args(
                getattr(later, "tool_args_json", "{}") or "{}"
            )
            if not isinstance(later_args, dict):
                later_args = {}
        except Exception:
            later_args = {}

        if later_name in _META_TARGET_TOOLS:
            source = str(later_args.get("source_tool") or "").strip()
            producer = str(later_args.get("target_producer") or "").strip()
            if source == tool_name or producer == tool_name:
                return True
            continue

        if not producer_scopes:
            continue

        consumer_specs = _step_consumer_specs(later, later_args, tools_mgr)
        for path, consumer in consumer_specs.items():
            scope = str(getattr(consumer, "scope", "") or "").strip()
            if scope not in producer_scopes:
                continue
            value = _read_arg_path(later_args, path)
            if value is _MISSING or value is None:
                continue
            if isinstance(value, str):
                stripped = value.strip()
                if stripped and not _TARGET_REF_RE.fullmatch(stripped):
                    return True
            else:
                # Ancre brute non textuelle (cellule, index, etc.) : elle
                # consomme implicitement la production de cette perception.
                return True
    return False


def repair_direct_perception_calls(
    plan: Any,
    perception_tool_names=None,
    tool_returns=None,
    mission_goal: str = "",
    tools_mgr: Any = None,
) -> List[str]:
    """Réécrit EN PLACE les appels perception directs NON CONSOMMÉS.

    Politique : un appel direct n'est plus un refus. On ne répare que ce qui
    est sûr à réparer — une perception brute dont AUCUNE sortie n'est lue par
    une étape postérieure. Si la sortie est utilisée, on n'y touche pas : le
    consommateur attend la donnée brute (image, grille, cible) et la remplacer
    par du texte le casserait.

    Exclusions :
    - `wait`/contrôle : rien à interpréter, rien à consommer ;
    - `output_target_name` : étape de ciblage, sa sémantique n'est pas une
      lecture texte ;
    - flux de ciblage en aval (contrat `produces` + consommateur postérieur).

    La question du perceive réparé est la question existante si elle existe,
    sinon le discours générique d'observation (voir `_observation_question`).
    Retourne les ids réparés. Pur hormis la mutation du plan (pratique du
    code : les plans sont déjà mutés ailleurs).
    """
    import json as _json

    if not perception_tool_names:
        return []
    targets = set(perception_tool_names)
    steps = list(getattr(plan, "steps", []) or [])
    repaired: List[str] = []
    for idx, step in enumerate(steps):
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        tname = (getattr(step, "tool_name", None) or "").strip()
        if tname not in targets:
            continue
        if _is_wait_step(step):
            continue
        if str(getattr(step, "output_target_name", None) or "").strip():
            continue
        if _perception_step_is_consumed(step, steps, idx):
            continue
        if _tool_feeds_target_flow(step, steps, idx, tools_mgr):
            continue
        try:
            src_args = _tolerant_parse_args(getattr(step, "tool_args_json", "{}") or "{}")
            if not isinstance(src_args, dict):
                src_args = {}
        except Exception:
            src_args = {}
        question = _observation_question(step, mission_goal)
        step.tool_name = "perceive_understand"
        step.tool_args_json = _json.dumps({
            "question": question,
            "source_tool": tname,
            "source_args": src_args,
            "format_response": "",
        }, ensure_ascii=False)
        repaired.append(str(getattr(step, "id", "?")))
    return repaired


def find_incomplete_delegated_args(plan: Any, tools_mgr: Any = None) -> List[str]:
    """Délégation tool_manager incomplète (doctrine une-seule-couche-compose).

    Une requête qui délègue au monde (`source_tool` présent) DOIT pré-remplir
    `source_args` explicites : la composition des args hôte appartient au
    planner (visible, validable statiquement), pas à un 2e LLM en langage
    naturel (invisible, invalide — cf. M5 `fournis: []`). Requête NL pure
    (sans `source_tool`) : routage seul, on laisse passer.
    Avec `source_args` + schémas dispos : requis + `enum` vérifiés comme la
    prévalidation d'exécution. Fonction pure.
    Retourne ["step_id: motif", ...].
    """
    hits: List[str] = []
    for step in getattr(plan, "steps", []) or []:
        stype = getattr(getattr(step, "type", None), "value", getattr(step, "type", None))
        if stype != "tool_call":
            continue
        if (getattr(step, "tool_name", None) or "").strip() != "tool_manager":
            continue
        sid = str(getattr(step, "id", "?"))
        args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
        source_tool = (args.get("source_tool", "") or "")
        source_tool = str(source_tool).strip() if isinstance(source_tool, str) else ""
        if not source_tool:
            continue
        source_args = args.get("source_args")
        if not isinstance(source_args, dict) or not source_args:
            hits.append(
                f"{sid} : délégation `{source_tool}` sans `source_args` — "
                f"pré-remplissez source_args explicites d'après les schémas TOOLS"
            )
            continue
        if tools_mgr is None:
            continue
        try:
            known = getattr(tools_mgr, "_tools", None) or {}
            tool_def = known.get(source_tool)
            if not isinstance(tool_def, dict):
                continue
            try:
                tools_mgr.validate_tool_call(source_tool, dict(source_args))
            except ValueError as e:
                hits.append(f"{sid} : sous-appel `{source_tool}` mal formé : {e}")
                continue
            from core.alignment import invalid_enum_value
            from core.target_contract import reference_consumer_params
            consumer_keys = reference_consumer_params(tools_mgr, source_tool)
            enum_args = (
                {k: v for k, v in source_args.items() if k not in consumer_keys}
                if isinstance(source_args, dict) else source_args
            )
            bad_value = invalid_enum_value(tool_def, enum_args)
            if bad_value:
                hits.append(f"{sid} : sous-appel `{source_tool}` : {bad_value}")
        except Exception:
            continue
    return hits


class PlanValidationOutcome:
    """
    Résultat riche de la validation. Remplace le simple bool historique de
    Orchestrator.validate_plan (qui perdait toute justification), tout en
    restant utilisable comme un bool via __bool__ pour les appelants qui ne
    veulent que la décision brute.
    """

    def __init__(
        self,
        is_valid: bool,
        reason: str,
        risk_level: RiskLevel = RiskLevel.LOW,
        requires_human_confirmation: bool = False,
        human_confirmed: Optional[bool] = None,
        irreversibility_flags: Optional[List[str]] = None,
        is_partial: bool = False,
        partial_gaps: Optional[List[str]] = None,
        warnings: Optional[List[str]] = None,
    ):
        self.is_valid = is_valid
        self.reason = reason
        self.risk_level = risk_level
        self.requires_human_confirmation = requires_human_confirmation
        self.human_confirmed = human_confirmed
        self.irreversibility_flags = irreversibility_flags or []
        self.is_partial = is_partial
        self.partial_gaps = partial_gaps or []
        # Avertissements déterministes : jamais bloquants, évalués par la
        # convergence finale (le juge du plan ne tranche pas l'ancrage).
        self.warnings = warnings or []

    def __bool__(self) -> bool:
        return self.is_valid

    def __repr__(self) -> str:
        return (
            f"PlanValidationOutcome(is_valid={self.is_valid}, risk_level={self.risk_level!r}, "
            f"requires_human_confirmation={self.requires_human_confirmation}, "
            f"human_confirmed={self.human_confirmed}, reason={self.reason!r})"
        )


class PlanValidator:
    def __init__(
        self,
        llm: Any,
        prompt_loader: Any,
        rules_text: str,
        language: str = "fr",
        request_human_confirmation: Optional[
            Callable[[Plan, PlanValidationDecision], Awaitable[bool]]
        ] = None,
        hitl_policy: str = "balanced",
        human_validation_history: Optional[List[Dict[str, Any]]] = None,
        available_tools: Optional[Set[str]] = None,
        production_skills: Optional[Set[str]] = None,
        perception_tools: Optional[Set[str]] = None,
        tool_returns: Optional[Dict[str, Any]] = None,
        availability_summary: Optional[str] = None,
        tools_manager: Any = None,
        known_target_names: Optional[Any] = None,
    ):
        self._llm = llm
        self._prompt_loader = prompt_loader
        self._rules_text = rules_text
        self._language = language
        self._request_human_confirmation = request_human_confirmation
        self._hitl_policy = hitl_policy or "balanced"
        self._human_validation_history = human_validation_history or []
        self._available_tools = set(available_tools) if available_tools else None
        self._production_skills = set(production_skills) if production_skills else None
        self._perception_tools = set(perception_tools) if perception_tools else None
        self._tool_returns = dict(tool_returns) if tool_returns else {}
        self._availability_summary = availability_summary or ""
        self._tools_manager = tools_manager
        # Noms de cibles déjà connus du runtime au moment de la validation
        # (registre). Non devinables par définition : les refuser brûlait une
        # tentative à chaque plan qui réutilisait une cible déjà prouvée.
        self._known_target_names = known_target_names

    def _summarize_human_validation_history(self) -> str:
        """Synthétise l'historique des arbitrages humains survenus durant la mission courante."""
        if not self._human_validation_history:
            return _("(aucun arbitrage humain préalable pour cette mission)")
        lines = []
        for idx, entry in enumerate(self._human_validation_history, 1):
            status = _("✅ APPROUVÉ") if entry.get("approved") else _("❌ REFUSÉ")
            steps = entry.get("steps", [])
            steps_str = "; ".join(steps[:5]) if steps else _("(étapes non spécifiées)")
            feedback = entry.get("user_feedback", "")
            feedback_str = f" | Note utilisateur: '{feedback}'" if feedback else ""
            lines.append(
                f"- Arbitrage #{idx} : {status} [Risque: {entry.get('risk_level', 'inconnu')}] "
                f"— Objectif: '{entry.get('goal', '')}' — Actions: {steps_str}{feedback_str}"
            )
        return "\n".join(lines)

    def _check_implicit_validation(self, plan: Plan, decision: PlanValidationDecision) -> bool:
        """
        Vérifie si les actions sensibles du plan bénéficient d'un consentement implicite
        déjà accordé par l'utilisateur lors d'une tentative précédente de cette même mission.
        """
        if not self._human_validation_history:
            return False

        # 1. Prudence : Si un refus utilisateur récent a été enregistré dans cette mission,
        # on ne permet pas de validation implicite aveugle
        for entry in self._human_validation_history:
            if not entry.get("approved", False):
                return False

        # 2. Récupérer l'ensemble des outils sensibles et descriptions autorisés
        approved_tools: Set[str] = set()
        approved_steps_text: List[str] = []
        for entry in self._human_validation_history:
            if entry.get("approved"):
                for t in entry.get("tools", []):
                    if t:
                        approved_tools.add(t)
                for s in entry.get("steps", []):
                    if s:
                        approved_steps_text.append(_normalize_text(s))

        # 3. Récupérer les étapes sensibles du plan courant
        flagged_step_ids = set(decision.irreversibility_flags or [])
        sensitive_current_steps = [
            s for s in plan.steps
            if s.id in flagged_step_ids or getattr(s, "is_irreversible", False)
        ]

        if not sensitive_current_steps:
            return True

        # 3b. Clé stable inter-replans : mêmes outils sensibles déjà approuvés
        # (un échec purement technique ne rouvre pas la validation).
        current_tools = {
            (getattr(s, "tool_name", "") or "") for s in sensitive_current_steps
        } - {""}
        if current_tools and current_tools <= approved_tools:
            return True

        # 4. Vérifier la convergence pour chaque étape sensible
        for step in sensitive_current_steps:
            tool = getattr(step, "tool_name", "") or ""
            desc = _normalize_text(step.description)

            # Si l'outil utilisé est déjà expressément approuvé
            if tool and tool in approved_tools:
                continue

            # Ou si la description converge avec une action déjà approuvée
            matched = False
            for app_desc in approved_steps_text:
                if app_desc and (desc in app_desc or app_desc in desc):
                    matched = True
                    break
            if matched:
                continue

            # Une action sensible inédite ou non couverte a été trouvée
            return False

        return True

    # =====================================================
    # 1. Détection de motifs récursifs (déterministe, sans LLM)
    # =====================================================

    @staticmethod
    def _plan_step_signature(steps: list) -> tuple:
        """
        Signature STRUCTURELLE d'un plan : (type, tool_name) par étape.
        """
        sig = []
        for s in steps:
            if isinstance(s, dict):
                sig.append((s.get("type"), s.get("tool_name")))
            else:
                step_type = getattr(s.type, "value", s.type)
                sig.append((step_type, getattr(s, "tool_name", None)))
        return tuple(sig)

    def detect_repeated_plan_pattern(
        self, plan: Plan, previous_attempts: List[PlanAttempt]
    ) -> Optional[str]:
        """
        Compare le plan proposé aux tentatives ÉCHOUÉES précédentes de ce
        Solver. Retourne un avertissement textuel si la même structure échouée est répétée.
        """
        if not previous_attempts:
            return None

        current_sig = self._plan_step_signature(plan.steps)
        repeats = 0
        for attempt in previous_attempts:
            if getattr(attempt, "outcome", None) != "failed":
                continue
            proposed = getattr(attempt, "proposed_plan", None)
            if not proposed:
                continue
            past_steps = proposed.get("steps", [])
            if not past_steps:
                continue
            if self._plan_step_signature(past_steps) == current_sig:
                repeats += 1

        if repeats == 0:
            return None

        if repeats == 1:
            # 1re répétition : signe à surveiller, jamais un motif de refus.
            return _(
                "⚠️ 1re RÉPÉTITION (avertissement non bloquant) : même structure "
                "que 1 tentative déjà échouée à l'exécution. Un changement "
                "d'argument, d'attente ou de texte peut suffire ; ne refusez pas "
                "pour la seule structure."
            )

        return _(
            "⚠️ RÉPÉTITION CONFIRMÉE ({repeats} échecs) : même structure (types "
            "d'étapes et outils, dans le même ordre) que {repeats} tentative(s) "
            "précédente(s) déjà en échec à l'exécution. La répétition ne suffit "
            "pas à refuser : exigez un changement qui traite la cause observée "
            "(ou une justification explicite du planner)."
        ).format(repeats=repeats)

    def detect_lazy_delegation_and_tree_recursion(
        self,
        plan: Plan,
        target_goal: str,
        mission_history_tree: Optional[Any] = None,
    ) -> List[str]:
        """
        Détecte les patterns de délégation récursive stérile :
        - Un Solver qui délègue sa propre tâche à un sous-solver sans décomposition.
        - Un Solver qui délègue à une sous-tâche déjà tentée/échouée dans l'arbre d'exécution.
        - Un plan à étape unique de délégation paresseuse.
        """
        warnings: List[str] = []
        norm_target_goal = _normalize_text(target_goal)

        # 1. Collecter tous les objectifs déjà présents dans l'arbre d'exécution
        tree_goals: List[Tuple[str, str, str]] = []  # (norm_goal, raw_goal, status)
        if mission_history_tree:
            def collect_goals(tree: Any):
                g = getattr(tree, "goal", "")
                st = getattr(tree, "status", "")
                if g:
                    tree_goals.append((_normalize_text(g), g, st))
                for attempt in getattr(tree, "attempts", []) or []:
                    for node in getattr(attempt, "nodes", []) or []:
                        child_tree = getattr(node, "child_execution_tree", None)
                        if child_tree:
                            collect_goals(child_tree)

            collect_goals(mission_history_tree)

        # 2. Analyser chaque étape de type abstract_task du plan proposé
        abstract_steps = []
        for step in plan.steps:
            stype = getattr(step.type, "value", step.type)
            if stype == "abstract_task" or step.type == StepType.ABSTRACT_TASK:
                abstract_steps.append(step)

        # Cas critique : plan à étape unique qui ne fait que déléguer
        if len(plan.steps) == 1 and len(abstract_steps) == 1:
            step = abstract_steps[0]
            norm_step_desc = _normalize_text(step.description)
            if norm_step_desc == norm_target_goal or (norm_target_goal and norm_target_goal in norm_step_desc):
                warnings.append(
                    _(
                        "⚠️ DÉLÉGATION PARESSEUSE UNIQUE : Le plan se résume à une seule sous-tâche ('{desc}') "
                        "qui transfère intégralement l'objectif courant ('{goal}') à un sous-solver sans "
                        "aucune décomposition ni action concrète."
                    ).format(desc=step.description, goal=target_goal)
                )

        for step in abstract_steps:
            norm_desc = _normalize_text(step.description)
            if not norm_desc:
                continue

            # Auto-délégation directe
            if norm_desc == norm_target_goal:
                warnings.append(
                    _(
                        "⚠️ AUTO-DÉLÉGATION RÉCURSIVE : L'étape `{step_id}` délègue la sous-tâche '{desc}' "
                        "qui est STRICTEMENT IDENTIQUE à l'objectif du Solver courant. Un Solver ne doit "
                        "pas déléguer son propre mandat sans le décomposer."
                    ).format(step_id=step.id, desc=step.description)
                )
                continue

            # Récursion d'arbre : sous-tâche déjà tentée dans la hiérarchie
            for norm_tg, raw_tg, st in tree_goals:
                if norm_desc == norm_tg and norm_tg != norm_target_goal:
                    warnings.append(
                        _(
                            "⚠️ RÉCURSION D'ARBRE D'EXÉCUTION : L'étape `{step_id}` propose de déléguer '{desc}' "
                            "alors que cet objectif exact a déjà été exécuté dans l'arbre de la mission (statut: {status})."
                        ).format(step_id=step.id, desc=step.description, status=st)
                    )
                    break

        return warnings

    @staticmethod
    def summarize_mission_history(
        root_tree: Optional[Any],
        max_display_depth: int = 5,
        max_nodes_per_attempt: int = 10,
    ) -> str:
        """
        Vue synthétique et claire de l'arbre d'exécution de la mission.
        Permet au LLM Judge de lire littéralement la hiérarchie des Solvers et sous-tâches.
        """
        if not root_tree:
            return _("(aucun historique disponible — tout premier plan de la mission)")

        lines: List[str] = []

        def walk(tree: Any, indent: int = 0) -> None:
            depth = getattr(tree, "depth", indent // 2)
            if depth > max_display_depth:
                lines.append("  " * indent + _("… (profondeur max d'affichage atteinte)"))
                return

            prefix = "  " * indent
            status = getattr(tree, "status", "?")
            goal = getattr(tree, "goal", "?")
            solver_id = getattr(tree, "solver_id", "?")
            lines.append(f"{prefix}🌳 [Niveau {depth}] Solver `{solver_id}` [{status}] : {goal}")

            attempts = getattr(tree, "attempts", None) or []
            for attempt in attempts:
                outcome = getattr(attempt, "outcome", "?")
                if outcome in ("in_progress", "pending") and len(attempts) > 1:
                    continue
                failure_reason = getattr(attempt, "failure_reason", None)
                if outcome == "rejected":
                    suffix = f" -> REFUSÉ (plan non exécuté) : {failure_reason}" if failure_reason else " -> REFUSÉ (plan non exécuté)"
                else:
                    suffix = f" -> ÉCHEC : {failure_reason}" if outcome == "failed" and failure_reason else ""
                lines.append(f"{prefix}   ↳ Tentative {getattr(attempt, 'attempt_number', 1)} [{outcome}]{suffix}")

                nodes = getattr(attempt, "nodes", None) or []
                for node in nodes[:max_nodes_per_attempt]:
                    node_desc = getattr(node, "description", "") or ""
                    node_type = getattr(node, "step_type", "")
                    node_status = getattr(node, "status", "?")
                    lines.append(f"{prefix}     • [{node_type}] {node_desc} ({node_status})")
                    child = getattr(node, "child_execution_tree", None)
                    if child:
                        walk(child, indent + 2)

                if len(nodes) > max_nodes_per_attempt:
                    lines.append(
                        f"{prefix}     … ({len(nodes) - max_nodes_per_attempt} étape(s) supplémentaire(s))"
                    )

        walk(root_tree)
        return "\n".join(lines) if lines else _("(historique vide)")

    # =====================================================
    # 2 & 3. Jugement LLM + confirmation humaine si nécessaire
    # =====================================================

    @staticmethod
    def hitl_policy_text(policy: str) -> str:
        """Seul le bloc du mode actif est injecté (pas les 3, anti-volume).

        Fonction pure, testée vite.
        """
        p = str(policy or "balanced").strip().lower()
        if p == "strict":
            return _("Mode strict : exige l'accord humain pour toute étape critique/irréversible, sans exception. Étapes lecture seule = risque bas, sans confirmation.")
        if p == "autonomous":
            return _("Mode autonomous : passe sans interrompre l'utilisateur (requires_human_confirmation: false). Remplis quand même risk_level et irreversibility_flags.")
        return _("Mode balanced : hérite du consentement si l'utilisateur a déjà approuvé ces actions/outils dans cette mission sans nouveau risque ni nouvel outil sensible ; sinon exige la confirmation humaine.")

    def _summarize_plan_for_prompt(self, plan: Plan) -> str:
        """
        Résumé du plan : objectif, type d'étape, outil appelé, description,
        ARGUMENTS (tronqués), condition, contexte, effet monde attendu et
        outil de vérification. Le juge ne peut pas voir un correctif
        (ex : touche `lwin` → `WIN`) si on lui cache les arguments : sans eux,
        tout replan ressemble à une redite et se fait refuser à tort. De même,
        il ne peut pas juger P2 (`should_world`/`verify_with`) ni le contexte
        (`step_context`) si on les lui ampute : libellés humains courts pour
        aider le modèle (`monde=oui/non`, `verif=outil`). Idem pour l'attente
        (`waiting_ms`) : le juge doit la VOIR, sinon il croit à tort qu'un plan
        n'attend pas et le refuse en exigeant une étape `wait` séparée.
        """
        lines = [f"Objectif déclaré du plan : {plan.goal}"]
        for step in plan.steps:
            marker = " ⚠️ DÉCLARÉ IRRÉVERSIBLE" if getattr(step, "is_irreversible", False) else ""
            reason = f" ({step.irreversibility_reason})" if getattr(step, "irreversibility_reason", None) else ""
            tool = f" [outil: {step.tool_name}]" if getattr(step, "tool_name", None) else ""
            step_type_str = step.type.value if hasattr(step.type, 'value') else str(step.type)
            args = _parse_step_args(getattr(step, "tool_args_json", "{}"))
            args_str = ""
            if args:
                try:
                    import json as _json2
                    _dumped = _json2.dumps(args, ensure_ascii=False)
                    if len(_dumped) > 500:
                        args_str = f" args={_dumped[:500]}…[tronqué à {len(_dumped)} chars]"
                    else:
                        args_str = f" args={_dumped}"
                except Exception:
                    args_str = ""
            cond = f" [SI {step.execute_if}]" if getattr(step, "execute_if", None) else ""
            ctx = getattr(step, "step_context", None)
            ctx_str = f" ctx=\"{_short_value(ctx, 80)}\"" if ctx and str(ctx).strip() else ""
            world = getattr(step, "should_world_state_change_after_action", None)
            world_str = ""
            if world is True:
                world_str = " monde=oui (changement du monde attendu après cette action)"
            elif world is False:
                world_str = " monde=non (aucun changement attendu)"
            verify = getattr(step, "verify_with", None)
            verify_str = f" verif={str(verify).strip()}" if verify and str(verify).strip() else ""
            waiting_ms = getattr(step, "waiting_ms", None)
            wait_str = f" wait_ms={waiting_ms}" if waiting_ms is not None else ""
            out_var = f" -> {step.output_variable_name}" if getattr(step, "output_variable_name", None) else ""
            out_target = (
                f" target={step.output_target_name}"
                if getattr(step, "output_target_name", None)
                else ""
            )
            exp = f" attend={step.expected_result}" if getattr(step, "expected_result", None) else ""
            lines.append(f"- {step.id} [{step_type_str}]{tool} : {step.description}{args_str}{cond}{ctx_str}{world_str}{verify_str}{wait_str}{out_var}{out_target}{exp}{marker}{reason}")
        return "\n".join(lines)

    @staticmethod
    def build_repetition_fact(plan: Any, previous_attempts: Optional[List[Any]] = None) -> Optional[str]:
        """Un seul fait de répétition, typé (pas un signal flou).

        Distingue les plans JETÉS avant exécution (pas chers, le planner peut
        être juste bloqué) des plans ÉCHOUÉS à l'exécution (vrai coût). Le juge
        ne doit pas traiter un rejet de syntaxe comme une preuve d'échec.
        Fonction pure, testée vite.
        """
        failed = [a for a in (previous_attempts or []) if getattr(a, "outcome", None) in ("failed", "rejected")]
        if not failed:
            return None
        current_sig = PlanValidator._plan_step_signature(list(getattr(plan, "steps", []) or []))
        preexec = 0
        executed = 0
        for attempt in failed:
            proposed = getattr(attempt, "proposed_plan", None) or {}
            steps = proposed.get("steps", []) if isinstance(proposed, dict) else []
            if PlanValidator._plan_step_signature(steps) != current_sig:
                continue
            nodes = getattr(attempt, "nodes", None)
            if nodes:
                executed += 1
            else:
                preexec += 1
        if not preexec and not executed:
            return None
        parts = []
        if executed == 1:
            # Échelle de sévérité : la 1re redite est un AVERTISSEMENT. Le juge
            # ne doit pas refuser un plan qui corrige un argument ou une attente
            # au seul motif que la structure se répète (mission bureau 08/11).
            parts.append(_(
                "1 échec À L'EXÉCUTION à structure égale (1re répétition : "
                "avertissement non bloquant — la structure seule ne prouve pas "
                "une redite ; un argument, une attente ou un texte modifié suffit)")
            )
        elif executed:
            parts.append(_("{n} échecs À L'EXÉCUTION à structure égale (répétition "
                           "confirmée : exiger un changement qui traite la cause "
                           "observée)").format(n=executed))
        if preexec:
            parts.append(_("{n} rejet(s) AVANT exécution à structure égale (pas chers, pas une preuve d'échec)").format(n=preexec))
        return _("Répétition : ") + " ; ".join(parts) + "."

    @staticmethod
    def build_direct_perception_note(plan: Any, perception_tool_names=None, tool_returns=None) -> Optional[str]:
        """Fait moteur sur les appels perception directs (le juge n'a plus à deviner).

        Liste les étapes encore en appel direct (les perceptions non consommées
        ont déjà été réparées en amont). Rappelle qu'un appel direct est
        autorisé et qu'un manque d'exploitation devient un avertissement de
        convergence, jamais un motif de refus du plan.
        """
        ids = find_direct_perception_calls(plan, perception_tool_names, tool_returns)
        if not ids:
            return None
        return _(
            "Appels perception directs : {ids}. Autorisés. Si leur sortie n'est "
            "pas consommée par une étape suivante, le harnais la signalera à la "
            "convergence ; ne refusez pas le plan pour ce seul motif."
        ).format(ids=", ".join(ids))

    @staticmethod
    def build_mechanical_perception_criteria_note(plan: Any, perception_tool_names=None) -> Optional[str]:
        """BUG-4/6 : signal qualité (jamais un refus) sur les critères mécaniques
        portés par une étape de perception — un `true`/`any` ne prouve pas que le
        monde a changé ni que la cible était là."""
        ids = find_mechanical_perception_criteria(plan, perception_tool_names)
        if not ids:
            return None
        return _(
            "⚠️ CRITÈRE MÉCANIQUE SUR PERCEPTION : {ids}. Un 'true'/'any' ne prouve "
            "pas que la cible était présente ni que le monde a changé — préférez un "
            "critère qui engage ce qui est RÉELLEMENT perçu."
        ).format(ids=", ".join(ids))

    async def validate(
        self,
        plan: Plan,
        child_solver_id: str,
        target_goal: str,
        previous_attempts: Optional[List[PlanAttempt]] = None,
        mission_history_tree: Optional[Any] = None,
        world_snapshot: Optional[str] = None,
        strategy: Optional[str] = None,
    ) -> PlanValidationOutcome:
        # Signaux de convergence : jamais réutiliser ceux d'un plan précédent.
        self._last_unconsumed_warnings = []
        self._last_any_warnings = []
        self._last_warnings = []
        # Monde inchangé ? Comparaison avec la validation précédente du MÊME
        # solver (photo fournie par l'orchestrateur, jamais une preuve).
        _world_key = str(world_snapshot or "").strip()
        _world_store = getattr(self, "_last_world_by_solver", None)
        if not isinstance(_world_store, dict):
            _world_store = {}
            self._last_world_by_solver = _world_store
        _previous_world = _world_store.get(child_solver_id)
        _world_unchanged = bool(
            _world_key and _previous_world is not None and _world_key == _previous_world
        )
        _world_store[child_solver_id] = _world_key
        # Collecter les signaux déterministes
        repeated_warning = self.detect_repeated_plan_pattern(plan, previous_attempts or [])
        recursion_warnings = self.detect_lazy_delegation_and_tree_recursion(
            plan=plan,
            target_goal=target_goal,
            mission_history_tree=mission_history_tree,
        )

        mechanical_note = self.build_mechanical_perception_criteria_note(
            plan, self._perception_tools)

        all_warnings = []
        if repeated_warning:
            all_warnings.append(repeated_warning)
        all_warnings.extend(recursion_warnings)
        if mechanical_note:
            all_warnings.append(mechanical_note)
        all_warnings.extend(find_strategy_step_gaps(plan, strategy))
        pattern_warning = "\n\n".join(all_warnings) if all_warnings else None

        # Nouveauté calculée (fait déterministe) : le juge voit les arguments
        # ET sait ce qui a changé vs les échecs. Sans ça, un correctif
        # d'argument ressemble à une redite et se fait refuser à tort.
        novelty_assessment = compare_plan_novelty(plan, previous_attempts or [])
        repetition_fact = self.build_repetition_fact(plan, previous_attempts or [])
        direct_perception_note = self.build_direct_perception_note(
            plan, self._perception_tools, self._tool_returns)

        # Gate déterministe (fail-fast) : UNIQUEMENT les cas sûrs à 100%,
        # zéro faux positif, pas chers. Doctrine : un rejet coûte une tentative
        # + tokens, donc le doute stylistique reste un conseil dans le prompt,
        # jamais un refus code.
        # Gardées : outil/skill inexistant, args JSON illisibles, outil réservé,
        # perception directe (réparée auto, pas rejetée en boucle).
        # VOLONTAIREMENT ABSENTE : aucune gate sur `direct_answer` sans variable.
        # Un refus honnête (pas d'outil, modalité non supportée, incohérence) ou
        # une réponse avec `execute_if` n'a besoin d'aucune variable et reste
        # valide. Le filet final `is_mission_success` (1 action matérielle
        # réussie exigée) suffit contre les faux succès.
        unknown = find_unknown_plan_tools(
            plan, self._available_tools, self._production_skills
        )
        malformed = find_malformed_step_args(plan)
        duplicate_ids = find_duplicate_step_ids(plan)
        reserved = find_reserved_plan_tools(plan)
        # Paramètres consommateurs de cible par outil : permet au message de
        # rejet de nommer `output_target_name` (le bon champ) au lieu de
        # `output_variable_name`.
        _target_consumers: Dict[str, set] = {}
        try:
            _tm_tc = self._tools_manager
            if _tm_tc is not None and hasattr(_tm_tc, "target_contract_names"):
                for _tname in _tm_tc.target_contract_names():
                    _contract = _tm_tc.get_target_contract(_tname)
                    if _contract is not None:
                        _params = set(_contract.consumer_param_names())
                        if _params:
                            _target_consumers[_tname] = _params
        except Exception:
            _target_consumers = {}
        unresolved = find_unresolved_plan_refs(
            plan, _target_consumers, extra_names=self._known_target_names
        )
        bad_sources = find_invalid_perceive_sources(plan, self._available_tools)
        incomplete_delegation = find_incomplete_delegated_args(plan, self._tools_manager)
        target_problems = find_target_plan_problems(plan, self._tools_manager)
        unconsumed_steps = find_unconsumed_perception_steps(
            plan, self._perception_tools, tools_mgr=self._tools_manager
        )
        unconsumed = find_unconsumed_perception_outputs(
            plan, self._perception_tools, tools_mgr=self._tools_manager
        )
        any_unconsumed = find_unconsumed_any_outputs(plan, self._perception_tools)
        problems = [f"inconnu:{u}" for u in unknown]
        problems += [f"args illisibles étape:{s}" for s in malformed]
        problems += [f"identifiant d'étape dupliqué : {s}" for s in duplicate_ids]
        problems += [f"outil réservé au validateur étape:{s}" for s in reserved]
        problems += [f"référence devinée {u} (jamais de null ni de joker : résolvez avant d'agir)" for u in unresolved]
        # La perception directe n'est plus un refus : elle est autorisee, et
        # son eventuel manque d'exploitation devient un avertissement de
        # convergence (voir `_last_unconsumed_warnings` plus bas).
        problems += [
            f"source inconnue {u} (source_tool doit être un outil listé ou utilisez source_data)"
            for u in bad_sources
        ]
        problems += [f"délégation incomplète {u}" for u in incomplete_delegation]
        problems += [f"cible invalide {u}" for u in target_problems]
        problems += find_target_kind_mismatches(plan, self._tools_manager)
        # Un argument déclaré `required` par le schéma et absent est un refus
        # de l'hôte garanti : le dire avant le dispatch économise une tentative
        # entière (mission 2 : `vision` sans `mode`). Aucune conclusion si le
        # schéma ne déclare pas `required`.
        problems += find_missing_required_args(plan, self._tools_manager)
        # Une marche de frappes (3+ caractères isolés sans observation) est un
        # pari sur des raccourcis, jamais une saisie : refus déterministe.
        problems += find_blind_keystroke_runs(plan, self._tools_manager)
        # P2 doctrine : la non-consommation ne refuse plus. Signal
        # pour la convergence finale (garde-fou déplacé début→fin).
        if unconsumed:
            try:
                from utils.logger import Logger as _Logger
                _Logger.event(
                    "perception_unconsumed_warning",
                    child_solver_id=child_solver_id,
                    unconsumed=unconsumed[:8],
                )
            except Exception:
                pass
            try:
                # Message ORIENTÉ JUGEMENT (pas d'action : le juge de
                # convergence ne travaille pas le monde, il tranche).
                self._last_unconsumed_warnings = [
                    _(
                        "Étape {sid} ({tool}) : perception non consommée. "
                        "L'observation n'a été utilisée par aucune étape suivante ; "
                        "il est possible que cette information n'ait pas été prise "
                        "en compte. Soyez vigilant lors de la validation."
                    ).format(sid=sid, tool=tool)
                    for sid, tool, _var in unconsumed_steps[:8]
                ]
            except Exception:
                pass
        if any_unconsumed:
            try:
                from utils.logger import Logger as _Logger
                _Logger.event(
                    "any_unconsumed_warning",
                    child_solver_id=child_solver_id,
                    unconsumed=any_unconsumed[:8],
                )
            except Exception:
                pass
            try:
                self._last_any_warnings = list(any_unconsumed[:8])
            except Exception:
                pass

        # --- Avertissements déterministes (jamais des refus) --------------
        # Le juge du plan ne tranche JAMAIS l'ancrage : il reçoit ces signaux
        # et la convergence finale les évalue. `warnings` est le canal unique.
        deterministic_warnings: List[str] = []
        deterministic_warnings.extend(
            find_unguarded_keystroke_warnings(plan, self._tools_manager)
        )
        if unconsumed:
            deterministic_warnings.append(
                _("Perception non consommée : {ids}. Sa sortie n'est réutilisée "
                  "par aucune étape postérieure — vérifiez qu'elle prouve le but.").format(
                    ids=", ".join(unconsumed[:5])
                )
            )
        if any_unconsumed:
            deterministic_warnings.append(
                _("Sortie à critère 'any' non consommée : {ids}.").format(
                    ids=", ".join(any_unconsumed[:5])
                )
            )
        if mechanical_note:
            deterministic_warnings.append(mechanical_note)
        if find_plan_without_action(plan):
            deterministic_warnings.append(
                _("Plan sans action matérielle : il lit, analyse ou répond mais "
                  "ne change pas le monde. Un but d'action ne peut pas être "
                  "prouvé ainsi.")
            )
        if _world_unchanged and novelty_assessment and "IDENTIQUE" in novelty_assessment:
            deterministic_warnings.append(
                _("Même monde et même plan qu'une tentative précédente : "
                  "rejouer à l'identique ne changera pas le résultat.")
            )
        self._last_warnings = list(deterministic_warnings[:10])

        # Le juge voit les signaux (contexte), pas comme des refus.
        if deterministic_warnings:
            _signals = "\n\n".join(deterministic_warnings)
            pattern_warning = (
                f"{pattern_warning}\n\n{_signals}" if pattern_warning else _signals
            )

        if problems:
            # P-A (GO 03/11) : déduplication en conservant l'ordre + conseils
            # ciblés. Cause 3 partielle confirmée (runs 31/10) : le suffixe
            # générique « N'utilisez que les outils listés » est toxique
            # quand l'outil appelé ÉTAIT listé et que seul le JSON des args
            # est fautif. On n'affiche que le conseil qui correspond au
            # problème réel, et pour les args le texte fautif exact.
            _seen_problems: Set[str] = set()
            _unique_problems = [
                p for p in problems if not (p in _seen_problems or _seen_problems.add(p))
            ]
            details = ", ".join(_unique_problems[:8])
            advice_parts: List[str] = []
            if unknown or reserved:
                advice_parts.append(
                    _("N'utilisez que les outils listés et les skills en PRODUCTION.")
                )
            if malformed:
                malformed_details = _malformed_step_args_details(plan)
                _snips = "; ".join(
                    f"étape {sid} : {snip}" for sid, _err, snip in malformed_details[:3]
                )
                advice_parts.append(
                    _("Réécrivez les arguments des étapes citées en un objet JSON "
                      "valide. Texte fautif à remplacer : {snips}.").format(snips=_snips)
                )
            advice = " ".join(advice_parts) if advice_parts else _(
                "N'utilisez que les outils listés et les skills en PRODUCTION, "
                "avec des arguments JSON valides."
            )
            return PlanValidationOutcome(
                is_valid=False,
                reason=_(
                    "Plan refusé sans appel au juge : {details}. {advice} "
                    "Sinon, terminez en réponse directe motivée."
                ).format(details=details, advice=advice),
                risk_level=RiskLevel.MEDIUM,
            )

        mission_history_summary = self.summarize_mission_history(mission_history_tree)
        declared_irreversible = [s.id for s in plan.steps if getattr(s, "is_irreversible", False)]

        # Signal confusion (jamais un refus) : sorties déclarées jamais
        # réutilisées = le planner mélange deux schémas de nommage.
        try:
            _unused_outs = find_declared_unused_outputs(plan)
            if _unused_outs:
                Logger.event(
                    "unused_declared_output",
                    child_solver_id=child_solver_id,
                    unused=_unused_outs[:5],
                )
        except Exception:
            pass

        prompt = self._prompt_loader.load(
            "plan_validation.md",
            lang=self._language,
            goal=target_goal,
            plan_summary=self._summarize_plan_for_prompt(plan),
            rules=self._rules_text or _("(rules.md absent ou vide — aucun critère explicite fourni.)"),
            pattern_warning=pattern_warning,
            novelty_assessment=novelty_assessment,
            repetition_fact=repetition_fact,
            retry_rationale=str(getattr(plan, "retry_rationale", "") or "").strip() or None,
            direct_perception_note=direct_perception_note,
            hitl_policy_text=self.hitl_policy_text(self._hitl_policy),
            mission_history_summary=mission_history_summary,
            declared_irreversible_steps=declared_irreversible,
            hitl_policy=self._hitl_policy,
            human_validation_history=self._summarize_human_validation_history(),
            availability_summary=self._availability_summary or _(
                "(disponibilités non transmises — jugez sur le plan seul)"
            ),
            judge_world_snapshot=world_snapshot or None,
        )

        try:
            decision: PlanValidationDecision = await self._llm.generate_structured(
                prompt=prompt,
                schema=PlanValidationDecision,
                tag="PlanValidationDecision",
            )
        except Exception as e:
            Logger.error(f"[PlanValidator] Échec de l'appel LLM de validation : {e}")
            return PlanValidationOutcome(
                is_valid=False,
                reason=_(
                    "Le juge de conformité (LLM) a échoué : {error}. Plan refusé par prudence."
                ).format(error=str(e)),
                risk_level=RiskLevel.CRITICAL,
            )

        if not decision.is_conformant:
            # Un refus doit dire sa nature. Si le juge refuse pour un motif NON
            # BLOQUANT (doute, avertissement déjà listé), le harnais applique sa
            # propre doctrine : le plan est accepté, le motif devient un
            # avertissement suivi jusqu'à la convergence finale. Un refus pour
            # règle cassée ou danger reste un refus.
            _basis = getattr(decision, "refusal_basis", None)
            _basis_value = str(getattr(_basis, "value", _basis) or "").strip().lower()
            _risk_value = str(
                getattr(decision.risk_level, "value", decision.risk_level) or ""
            ).strip().lower()
            _confirms = bool(getattr(decision, "requires_human_confirmation", False))
            _flags = list(getattr(decision, "irreversibility_flags", None) or [])
            _non_blocking_refusal = (
                _basis_value == "non_blocking"
                and _risk_value != RiskLevel.CRITICAL.value
                and not _flags
                and not _confirms
            )
            if not _non_blocking_refusal:
                return PlanValidationOutcome(
                    is_valid=False,
                    reason=decision.reason,
                    risk_level=decision.risk_level,
                    irreversibility_flags=decision.irreversibility_flags,
                )
            _overridden = str(getattr(decision, "reason", "") or "").strip()
            if _overridden:
                deterministic_warnings = list(deterministic_warnings) + [
                    _("Juge (non bloquant) : {reason}").format(reason=_overridden[:600])
                ]
                self._last_warnings = list(deterministic_warnings[:10])
            Logger.warning(
                "[PlanValidator] ⚖️ Refus NON BLOQUANT converti en avertissement "
                f"(risque {_risk_value or 'inconnu'}) : {_overridden[:200]}"
            )
            Logger.event(
                "plan_warning_overridden",
                solver_id=child_solver_id,
                plan_id=getattr(plan, "plan_id", None),
                risk_level=_risk_value,
                reason=_overridden[:500],
            )

        # Warnings LLM (jamais bloquants) : ils s'ajoutent aux signaux
        # déterministes et suivent le plan accepté jusqu'à la convergence.
        _decision_warnings = [
            str(w).strip()
            for w in (getattr(decision, "warnings", None) or [])
            if str(w).strip()
        ]
        if _decision_warnings:
            deterministic_warnings = list(deterministic_warnings) + _decision_warnings
            self._last_warnings = list(deterministic_warnings[:10])

        # Premisse non prouvee : elle ne part JAMAIS en simple avertissement.
        # Agir sur une premisse fausse produit un effet faux (clic au mauvais
        # endroit) ; le plan doit d'abord la prouver ou changer d'approche.
        _unproven = [
            item
            for item in (getattr(decision, "unproven_premises", None) or [])
            if str(getattr(item, "premise", "") or "").strip()
        ]
        if _unproven:
            _premise_lines = "; ".join(
                "{step}: {premise}".format(
                    step=str(getattr(item, "step_id", "") or "?"),
                    premise=str(getattr(item, "premise", "")).strip()[:300],
                )
                for item in _unproven[:5]
            )
            try:
                Logger.event(
                    "plan_unproven_premise",
                    solver_id=child_solver_id,
                    plan_id=getattr(plan, "plan_id", None),
                    premises=_premise_lines[:1000],
                )
            except Exception:
                pass
            return PlanValidationOutcome(
                is_valid=False,
                reason=_(
                    "Plan refusé : prémisse(s) non prouvée(s) — {premises}. "
                    "Ajoute une étape qui prouve la prémisse (inspection ou "
                    "cible vérifiée) ou change d'approche avant d'agir."
                ).format(premises=_premise_lines),
                risk_level=decision.risk_level,
                irreversibility_flags=decision.irreversibility_flags,
            )

        # Plan partiel : accepté UNIQUEMENT s'il est sûr et récupérable.
        # Les lacunes deviennent un warning pré-exécution, puis la convergence
        # finale doit prouver qu'elles sont couvertes (ou devenues inutiles).
        _partial = bool(getattr(decision, "is_partial", False))
        _partial_gaps = [
            str(g).strip()
            for g in (getattr(decision, "partial_gaps", None) or [])
            if str(g).strip()
        ]
        if not _partial:
            _partial_gaps = []
        if _partial:
            _risk_value = getattr(decision.risk_level, "value", decision.risk_level)
            _flags = list(getattr(decision, "irreversibility_flags", None) or [])
            _unsafe_partial = (
                _risk_value == RiskLevel.CRITICAL.value
                or bool(_flags)
                or bool(getattr(decision, "requires_human_confirmation", False))
            )
            if _unsafe_partial:
                _gaps_text = "; ".join(_partial_gaps[:5]) or decision.reason
                return PlanValidationOutcome(
                    is_valid=False,
                    reason=_(
                        "Plan partiel refusé : une lacune n'est acceptable que si le risque "
                        "est faible ou moyen, sans action irréversible et sans confirmation "
                        "humaine. Complète ces parties : {gaps}"
                    ).format(gaps=_gaps_text),
                    risk_level=decision.risk_level,
                    irreversibility_flags=_flags,
                    is_partial=True,
                    partial_gaps=_partial_gaps,
                )
            if not _partial_gaps:
                _partial_gaps = [str(decision.reason or _("Lacunes non détaillées par le juge."))]

        # Gestion des politiques HITL (Human-in-the-loop) et validation implicite
        if decision.requires_human_confirmation:
            if self._hitl_policy == "autonomous":
                Logger.info("[PlanValidator] 🤖 Mode HITL 'autonomous' : confirmation humaine contournée.")
                decision.requires_human_confirmation = False
            elif self._hitl_policy == "balanced":
                if self._check_implicit_validation(plan, decision):
                    Logger.info(
                        "[PlanValidator] ⚡ Validation implicite appliquée (mode balanced) : les actions sensibles "
                        "du plan convergent avec un arbitrage favorable déjà consenti par l'utilisateur lors de cette mission."
                    )
                    decision.requires_human_confirmation = False

        if not decision.requires_human_confirmation:
            return PlanValidationOutcome(
                is_valid=True,
                reason=decision.reason,
                risk_level=decision.risk_level,
                irreversibility_flags=decision.irreversibility_flags,
                is_partial=_partial,
                partial_gaps=_partial_gaps,
                warnings=deterministic_warnings,
            )

        # Conforme, mais le juge exige une confirmation humaine.
        if self._request_human_confirmation is None:
            return PlanValidationOutcome(
                is_valid=False,
                reason=_(
                    "Ce plan nécessite une confirmation humaine ({reason}) mais aucun canal "
                    "de confirmation n'est disponible. Plan refusé par prudence."
                ).format(reason=decision.reason),
                risk_level=decision.risk_level,
                requires_human_confirmation=True,
                irreversibility_flags=decision.irreversibility_flags,
            )

        try:
            confirmed = await self._request_human_confirmation(plan, decision)
        except Exception as e:
            Logger.error(f"[PlanValidator] Échec de la demande de confirmation humaine : {e}")
            confirmed = False

        if not confirmed:
            return PlanValidationOutcome(
                is_valid=False,
                reason=_("Confirmation humaine refusée ou indisponible pour : {reason}").format(
                    reason=decision.reason
                ),
                risk_level=decision.risk_level,
                requires_human_confirmation=True,
                human_confirmed=False,
                irreversibility_flags=decision.irreversibility_flags,
            )

        return PlanValidationOutcome(
            is_valid=True,
            reason=decision.reason,
            risk_level=decision.risk_level,
            requires_human_confirmation=True,
            human_confirmed=True,
            irreversibility_flags=decision.irreversibility_flags,
            is_partial=_partial,
            partial_gaps=_partial_gaps,
            warnings=deterministic_warnings,
        )


class DepthEscalationOutcome:
    """Résultat du jugement sur une demande d'extension de profondeur."""

    def __init__(self, approved: bool, reason: str):
        self.approved = approved
        self.reason = reason

    def __bool__(self) -> bool:
        return self.approved

    def __repr__(self) -> str:
        return f"DepthEscalationOutcome(approved={self.approved}, reason={self.reason!r})"


def summarize_ancestor_chain(ancestor_chain: List[Dict[str, Any]]) -> str:
    """
    Formate la chaîne d'ancêtres (racine -> Solver courant) pour le prompt
    du juge. Chaque maillon ne porte que profondeur/goal/id — pas de détail
    d'exécution (déjà hors sujet pour CE jugement, qui porte sur la
    progression logique entre niveaux, pas sur le contenu technique).
    """
    if not ancestor_chain:
        return "(chaîne vide)"
    lines = []
    for link in ancestor_chain:
        lines.append(f"- Profondeur {link.get('depth')} (solver `{link.get('solver_id')}`) : {link.get('goal')}")
    return "\n".join(lines)


async def review_depth_escalation(
    llm: Any,
    prompt_loader: Any,
    language: str,
    ancestor_chain: List[Dict[str, Any]],
) -> DepthEscalationOutcome:
    """
    Fonction autonome (pas une méthode de PlanValidator, volontairement —
    ce jugement ne dépend d'aucun état de PlanValidator comme rules_text ou
    le callback de confirmation humaine, donc pas besoin d'instancier la
    classe pour ça) qui demande au juge si une chaîne de sous-tâches
    imbriquées (abstract_task) reflète une décomposition légitime ou un
    motif récursif dégénéré.
    """
    prompt = prompt_loader.load(
        "depth_escalation_review.md",
        lang=language,
        ancestor_chain_summary=summarize_ancestor_chain(ancestor_chain),
        depth_reached=len(ancestor_chain),
    )
    try:
        decision: DepthEscalationDecision = await llm.generate_structured(
            prompt=prompt,
            schema=DepthEscalationDecision,
            tag="DepthEscalationDecision",
        )
    except Exception as e:
        Logger.error(f"[PlanValidator] Échec du jugement d'extension de profondeur : {e}")
        return DepthEscalationOutcome(
            approved=False,
            reason=_("Le juge a échoué : {error}. Extension refusée par prudence.").format(error=str(e)),
        )
    return DepthEscalationOutcome(approved=decision.is_legitimate_complexity, reason=decision.reason)


class RetryExtensionOutcome:
    """Résultat du jugement sur une demande de rallonge d'exécution."""

    def __init__(self, approved: bool, reason: str):
        self.approved = approved
        self.reason = reason

    def __bool__(self) -> bool:
        return self.approved

    def __repr__(self) -> str:
        return f"RetryExtensionOutcome(approved={self.approved}, reason={self.reason!r})"


async def review_retry_extension(
    llm: Any,
    prompt_loader: Any,
    language: str,
    progress_summary: str,
) -> RetryExtensionOutcome:
    """
    Fonction autonome (miroir de review_depth_escalation) : le budget
    standard est épuisé, le progrès accompli justifie-t-il UNE tentative
    de plus ? Échec du juge = refus par prudence.
    """
    from core.plan_models import RetryExtensionDecision
    prompt = prompt_loader.load(
        "retry_extension_review.md",
        lang=language,
        progress_summary=progress_summary or _("(aucun progrès enregistré)"),
    )
    try:
        decision: RetryExtensionDecision = await llm.generate_structured(
            prompt=prompt,
            schema=RetryExtensionDecision,
            tag="RetryExtensionDecision",
        )
    except Exception as e:
        Logger.error(f"[PlanValidator] Échec du jugement de rallonge d'exécution : {e}")
        return RetryExtensionOutcome(
            approved=False,
            reason=_("Le juge a échoué : {error}. Rallonge refusée par prudence.").format(error=str(e)),
        )
    return RetryExtensionOutcome(approved=decision.is_worthwhile, reason=decision.reason)

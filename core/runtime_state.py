"""
runtime_state.py
================
Stockage central de l'état runtime. Évite les variables globales 
et permet la configuration dynamique depuis le frontend Qt.
"""
from core.i18n import _
import os
from typing import Dict, List, Optional, Any
from core.execution_context import ExecutionContext
from core.targets import TargetRegistry
from embeddings.manager import EmbeddingProviderManager
from utils.logger import Logger

class RuntimeState:
    """État central du runtime."""
    def __init__(self):
        self.system_prompt = _("You are a helpful AI assistant.")
        self.is_configured = False
        self.tools_manager = None
        self.cancel_requested: bool = False
        self.generation_epoch: int = 0
        self.language = "en"
        # D'où vient la langue courante : "default", "host_manifest" ou
        # "runtime.configure". Une langue explicite de configure est prioritaire
        # et ne doit pas être écrasée par un manifeste enregistré ensuite.
        self.language_source = "default"

        # --- PHASE 3 & 4 : Apprentissage et environnement ---
        self.learner = None
        self.environment: str = "simulated"  # 'simulated' ou 'real'
        self.host_manifest: Optional[Any] = None  # Instance de HostManifest annoncée dynamiquement par l'hôte
        self.session_memory = None
        self.presentator_detail_level = "brief"   # "brief" ou "detailed"
        self.current_signatures = []
        self.solver_registry: Dict[str, Dict] = {}
        self.target_registry = TargetRegistry()
        self.current_mission_id = None
        self.depth_extensions_granted: Dict[str, int] = {}
        self.retry_extensions_granted: Dict[str, int] = {}
        self.execution_context = ExecutionContext()
        self.embedding_manager = EmbeddingProviderManager()
        self.active_embedding_model: Optional[str] = None

        # Garde de ciblage : apres selection LLM, une re-verification bornee
        # confirme que la cible correspond a la question. Opt-in runtime pour
        # que les bancs de test sans LLM scripte gardent le comportement
        # historique (aucun appel supplementaire).
        self.target_verification_enabled = True
        # Gate de preuve post-producteur : une cible qui sera liee a une
        # variable de plan ou consommee par une action doit obtenir un verdict
        # `match`. `uncertain` ne suffit jamais pour agir.
        self.target_gate_enabled = True

        self.auto_learn_enabled = True

        # --- HITL (Human-In-The-Loop) POLICY & ACTIONS CACHE ---
        self.hitl_policy: str = "balanced"  # "strict", "balanced", "autonomous"
        self.approved_human_actions_by_mission: Dict[str, List[Dict[str, Any]]] = {}

        # Budget de lecture du monde (caracteres). None = defaut du cerveau
        # (2000). C'est une DEMANDE : le plafond declare par l'hote peut la
        # reduire, jamais l'elargir.
        self.world_snapshot_max_chars: Optional[int] = None

        self.execution_markers = {
            "execution_attempt": 0,
            "has_abstract_task": False,
            "plan_rejected": False,
            "is_novel": False,
        }
        self.perception_warnings_by_solver: Dict[str, List[str]] = {}
        self.plan_warnings_by_solver: Dict[str, List[str]] = {}
        # Doutes de ciblage non bloquants (verdict `uncertain`, fail-open).
        # Canal dedie : le planner et la convergence doivent les voir, mais ils
        # ne doivent jamais bloquer une execution saine.
        self.target_warnings_by_solver: Dict[str, List[str]] = {}
        # Avertissements de sortie non consommée (ex : `any` sans branche).
        # Canal distinct de `world_warnings` et de `plan_gaps` : jamais un refus.
        self.expected_warnings_by_solver: Dict[str, List[str]] = {}

        # --- DISCOVERY FRAMEWORK ---
        self.cache_manager = None
        self.discovery_llm = None
        self.discovery_engine = None

        # --- ROUTEUR DE SCOPE (P5, DETTE-3) ---
        # Désactivé par défaut : off => section PD strictement inchangée.
        # On => la PD est remplacée par l'outil `investigate` (langage naturel).
        # Activation SANS toucher l'hôte : `MANAGENT_SCOPE_ROUTER=1`
        # (même convention que `MANAGENT_EVENTS_SINK` / `MANAGENT_RECORD_PROMPTS`).
        self.enable_scope_router = os.environ.get("MANAGENT_SCOPE_ROUTER", "").strip() == "1"
        # Entité courante dont les DataProviders sont routés (posée par
        # l'Executor avant l'appel de `investigate`, remise à None après).
        self._scope_router_entity = None
        
        # --- SKILL & STORE MANAGEMENT (STACK INTEGRATION) ---
        self.skill_registry = None
        self.mission_store = None
        self.mission_profile_store = None
        self.lesson_store = None
        self.session_store = None
        self.usage_store = None  # Compteurs tokens persistants (SQLite, survit au redémarrage)
        self.host_skill_executor = None
        self.host_environment = None
        # Compteur de réponses LLM coupées (troncation sortie) : métrique
        # de vague (rouvrir le plafond si ça persiste malgré plans courts).
        self.truncation_count = 0
        
    def reset_execution_markers(self):
        """Réinitialise les marqueurs d'exécution pour une nouvelle mission."""
        self.execution_markers = {
            "execution_attempt": 0,
            "has_abstract_task": False,
            "plan_rejected": False,
            "is_novel": False,
        }
        try:
            self.perception_warnings_by_solver = {}
        except Exception:
            pass
        try:
            self.plan_warnings_by_solver = {}
        except Exception:
            pass
        try:
            self.target_warnings_by_solver = {}
        except Exception:
            pass
        try:
            self.expected_warnings_by_solver = {}
        except Exception:
            pass
        try:
            self._scope_router_entity = None
        except Exception:
            pass

    def reset_target_registry(self) -> None:
        """Purge les liaisons de cibles (configure, reset, manifest update)."""
        try:
            self.target_registry.purge(all=True)
        except Exception:
            self.target_registry = TargetRegistry()

    def reset_usage_counters(self) -> None:
        """Remet à zéro les compteurs RAM (tokens, troncatures, attentes).

        Appelé par la purge totale : SQLite est vidé séparément, mais sans
        ça `stats.get` ressusciterait les missions effacées jusqu'au
        prochain redémarrage. Ne touche à rien d'autre. Jamais d'exception.
        """
        try:
            self.llm_usage = {"by_mission": {}, "total": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}}
        except Exception:
            pass
        try:
            self.truncation_count = 0
        except Exception:
            pass
        try:
            self.waiting_stats = {}
        except Exception:
            pass

    def update_marker(self, key: str, value, mode='set'):
        """
        Met à jour un marqueur de manière cumulative.
        - 'execution_attempt' : prend le max
        - 'has_abstract_task', 'plan_rejected', 'is_novel' : OR logique
        - autre : assignation directe (fallback)
        """
        if key == 'execution_attempt':
            current = self.execution_markers.get(key, 0)
            self.execution_markers[key] = max(current, value)
        elif key in ('has_abstract_task', 'plan_rejected', 'is_novel'):
            if value:
                self.execution_markers[key] = True
        else:
            self.execution_markers[key] = value

        Logger.debug(f"[RuntimeState] update_marker: {key} = {value} (current: {self.execution_markers.get(key)})")

    def set_discovery_llm(self, llm):
        """Définit le LLM à utiliser pour les SemanticTools du Discovery Framework."""
        self.discovery_llm = llm

    def set_discovery_engine(self, engine):
        """Définit le DiscoveryEngine."""
        self.discovery_engine = engine

    @property
    def host_environment(self) -> Optional[Dict[str, Any]]:
        """
        Retourne l'environnement hôte sous forme de dictionnaire prêt pour le filtrage déterministe
        des compétences (Retriever / SkillRegistry).
        """
        if hasattr(self, "_host_environment_override") and self._host_environment_override is not None:
            return self._host_environment_override
        if self.host_manifest:
            if hasattr(self.host_manifest, "to_dict"):
                return self.host_manifest.to_dict()
            elif isinstance(self.host_manifest, dict):
                return self.host_manifest
        return None

    @host_environment.setter
    def host_environment(self, value: Optional[Dict[str, Any]]):
        self._host_environment_override = value


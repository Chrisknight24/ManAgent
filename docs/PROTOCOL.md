# PROTOCOL — Parler à ManAgent (v2, depuis le code réel)

> Document source de vérité, écrit depuis `core/orchestrator.py`.
> L'ancien `protocol.md` est périmé (voir `legacy/protocol.legacy.md`).
> Règle : une ligne = un JSON. Côté hôte, ne lire que les lignes qui commencent par `{`.

## 1. En 30 secondes

ManAgent est un programme à part (boîte noire). On le lance, on lui envoie des
demandes en JSON sur son entrée (stdin), il répond en JSON sur sa sortie (stdout).

```
Toi (hôte)                    ManAgent
   │                               │
   │── {"action":"runtime.configure",...} ──→ │  1. configurer (1 fois)
   │── {"action":"host.manifest.register",...} → │  2. se présenter (outils, OS)
   │── {"action":"chat.send",...} ──→        │  3. envoyer une mission
   │←── {"event":"response.chunk",...} ──    │  réponse petit à petit
   │←── {"response"...} ──                   │  réponse finale
```

## 2. Lancement

```
<python-ou-managent.exe> <chemin-vers-main.py-ou-rien>
```

- Premier message attendu : `{"type":"event","event":"runtime.ready","payload":{...}}`
  avec la carte d'identité (`managent_version`, `git_commit`, `dirty`, `frozen`).
  `dirty=true` = code non committé : pas de mission conjointe dessus.
- Pas de `runtime.ready` en 15 s → tuer et relancer.
- Avec l'exe, le dossier de travail doit contenir `rules.md` (sinon règles vides).

## 3. Les 4 formes de messages

**Demande (toi → ManAgent) :**
```json
{"id": "req_001", "type": "request", "action": "chat.send", "payload": {"content": "Bonjour"}}
```
`id` = ton numéro de suivi (optionnel). `action` = ce que tu veux (liste §5).

**Réponse finale (ManAgent → toi) :**
```json
{"id": "req_001", "type": "response", "status": "success", "payload": {...}}
```

**Événement temps réel (progression, observabilité) :**
```json
{"type": "event", "event": "response.chunk", "payload": {...}}
```

**Erreur :**
```json
{"type": "error", "message": "..."}
```

## 4. Séquence obligatoire

1. `runtime.configure` — clés API + modèles (1 fois au démarrage).
2. `host.manifest.register` — qui es-tu : nom, version, OS, outils, capacités.
3. `chat.send` — les missions. Écouter les events entre les deux.

## 5. Toutes les actions (testées contre le code)

### Démarrage
| Action | À quoi ça sert | Exemple `payload` |
|---|---|---|
| `runtime.configure` | clés + modèles + embeddings | voir §6 |
| `host.manifest.register` | présenter l'hôte | `{"host_manifest": {...}}` (ou champs à plat) |
| `system.warmup` | préchauffer (embeddings, cache, prompts) en arrière-plan | `{}` |

### Conversation / mission
| Action | À quoi ça sert | Exemple `payload` |
|---|---|---|
| `chat.send` | envoyer un message / mission. `forced_provider` + `forced_model` OPTIONNELS (auto-routage sinon). `hitl_policy` OPTIONNEL par tour (`strict`/`balanced`/`autonomous`, miroir du global) | `{"content": "Résume ce texte...", "session_id": "", "forced_provider": "gemini", "forced_model": "gemini-3.5-flash-lite"}` |
| `chat.stop` | arrêter d'urgence ce qui tourne | `{}` |
| `chat.reset` | tout arrêter + oublier la mission en cours | `{}` |
| `session.delete` | effacer une session (RAM + base) | `{"session_id": "..."}` |
| `tool.result` | renvoyer le résultat d'un outil exécuté côté hôte | `{"call_id": "...", "result": "..."}` (voir §7) |

### Modèles d'embedding (voir `docs/HOST_CONTRACT.md` §3b-3c)
| Action | À quoi ça sert | Exemple `payload` |
|---|---|---|
| `embeddings.catalog` | liste des modèles + installés ou pas | `{}` |
| `embeddings.prepare` | télécharger/précharger un modèle (avec progression). Pré-check espace disque avant ; erreur claire si insuffisant | `{"id": "sentence-transformers/all-MiniLM-L6-v2", "force": false, "set_default": false}` |
| `embeddings.cancel` | annuler un téléchargement (reprise auto au prochain prepare) | `{"id": "..."}` |
| `embeddings.set_default` | changer de modèle à chaud. Mémoire séparée par modèle (anciennes données préservées, non mélangées) | `{"id": "lite-hash"}` |

### Compétences (skills : brouillon → test → production → quarantaine)
| Action | À quoi ça sert | Exemple `payload` |
|---|---|---|
| `skill.list_request` | lister les skills | `{}` |
| `skill.payload_request` | lire le contenu d'un skill | `{"skill_id": "...", "version": 1}` |
| `skill.set_state` | changer d'état | `{"skill_id": "...", "state": "QUARANTINE", "version": 1}` (états : DRAFT, SHADOW, PRODUCTION, QUARANTINE) |
| `skill.repair` | réparer avec un LLM (en arrière-plan) | `{"skill_id": "...", "version": 1}` |
| `skill.export_package` | exporter pour partager | `{"skill_id": "..."}` |
| `skill.import_package` | importer un package | `{"package": {...}}` |

### Mémoire et maintenance
| Action | À quoi ça sert | Exemple `payload` |
|---|---|---|
| `learner.analyze` | ré-analyser les missions passées (leçons) | `{"force": false}` |
| `data.stats` | compter (épisodes, leçons, sessions, skills...) | `{}` |
| `data.export` | tout exporter (épisodes, leçons, skills) | `{}` |
| `data.purge` / `system.reset_data` | effacer. `target` : all, cache, episodes, lessons, skills, sessions... | `{"target": "all"}` (défaut : tout) |

Action inconnue → `{"type":"error","message":"Unknown action: ..."}`. Jamais de crash.

## 6. `runtime.configure` en détail (format réel)

```json
{
  "system_prompt": "You are a helpful assistant.",
  "language": "fr",
  "protocol_version": "1",
  "environment": "simulated",
  "hitl_policy": "balanced",
  "api_keys": {"gemini": "TA_CLÉ"},
  "models_registry": {"providers": {"gemini": {"models": [
    {"id": "gemini-3.5-flash-lite", "display_name": "Gemini 3.5 Flash-Lite", "capabilities": ["text"]}
  ]}}},
  "host_manifest": {...},
  "tools": [...],
  "embeddings": {"mode": "lite"},
  "embedding_catalog_extra": [...]
}
```
- `hitl_policy` : `strict` (confirmation à chaque risque), `balanced` (dispense si déjà approuvé dans la mission), `autonomous` (confirmations contournées). Lu à la racine OU dans `runtime_configuration` (racine prioritaire), renvoyé dans `runtime.configured`. Observable : fréquence des `human_validation` + refus par prudence.
- Secrets : écrivez `"env:NOM_VARIABLE"` au lieu de la clé en clair (ex : `"api_key": "env:MANAGENT_GEMINI_KEY"`). Listes acceptées pour la rotation multi-clés. Variable absente = chaîne vide + avertissement.
- `environment` : `simulated` = dev/tests, `real` = hôte production.
- `protocol_version` : version du langage ("1"). Renvoyée dans `runtime.configured`.
  Absente = accepté + avertissement (transition). Différente = erreur bruyante
  `protocol version mismatch`, pas de session. À monter à chaque changement incompatible.
- `capabilities` d'un modèle : `text`, `vision`, `tools`... (sert au routage).
- Réponse : `{"models_count": 1, "embeddings_mode": "lite", ...}`. Si `0`, le format des modèles est faux.

## 7. Boucle outils (l'hôte exécute, ManAgent décide)

ManAgent ne clique jamais lui-même. Quand il a besoin d'un outil hôte :
```
← {"event":"tool.requested","payload":{"call_id":"abc123","tool_name":"click","arguments":{...}}}
```
L'hôte exécute (vrai clic, vraie touche...) puis répond :
```json
{"action": "tool.result", "payload": {"call_id": "abc123", "result": "..."}}
```
`call_id` = le ticket de suivi. Mauvais ticket → erreur claire, pas de crash.

## 8. Événements à connaître (observabilité)

Santé : `runtime.ready`, `runtime.configured`, `runtime.error`, `heartbeat`.
Mission : `mission.started`, `plan.generated`, `step.status_changed`, `plan.abandoned`, `mission.failed` (échec), `execution.completed` (fin de mission, succès comme échec — l'hôte sort de son mode run dessus).
Streaming : `thinking.started`, `response.chunk`, `response.completed`, `thinking.finished`.
Outils : `tool.requested`, `executor.run_tool`, `tools_manager.decision/execution/result/error`.
Skills : `checkpoint.reached`, `breakout.occurred`, `execution.completed`, `skill.state_changed`.
Embeddings : `embedding.download_started/finished/error/cancelled`, `embedding.active_changed`, `host.manifest_updated`.
Séquence : l'hôte appelle `embeddings.catalog` juste après `runtime.configured` (attendre `runtime.ready` sinon).
Apprentissage : `learner.analyze_started/finished`, `discovery.session_start/step/session_end`.
Validation : `plan_validation_decision` (chaque validation : `solver_id`, `is_valid`, `reason`, `risk_level`, confirmations — portail + juge, stable). Le juge qualifie son refus (`refusal_basis` : `rule` / `danger` / `non_blocking`) ; un refus `non_blocking` ne bloque pas : le plan part avec le motif versé aux avertissements (`plan_warning_overridden`).
Fin honnête : `mission_honest_refusal` (réponse du modèle sans action après ≥ 2 échecs : la mission se clôt en échec avec le texte du modèle, sans brûler un plan de plus).
Convergence : `convergence.check` basse fréquence (fin de mission + échec : `verdict`, `detail` 1 phrase, `full` texte complet pour popup Détails, `mission_id` + `step_id` si échec en cours).
Compteurs : `stats.snapshot` en fin de mission (même contenu que `stats.get` global : tokens + troncatures).

Tous les events ci-dessus arrivent en paquets JSON sur stdout (`{"type":"event","event":...,"payload":{...}}`), pas seulement dans les logs : le front ne lit que les paquets. Le stderr ManAgent est du debug humain (résumés coupés à 300 caractères + marqueur `[tronqué stderr]`) : ne jamais le parser, lire les paquets ou le sink JSONL (intégraux). Fréquence `convergence.check` : chaque échec de convergence + verdict fin de mission (pas après chaque tâche en succès — le `pass` final couvre l'item Vérification).

## 9. Règles du jeu

1. Une ligne = un JSON. Le reste (logs `[INFO]`) s'ignore.
2. Toujours configurer avant de discuter.
3. On n'enlève jamais une action existante sans changer de version majeure.
4. `rules.md` (côté ManAgent) contraint les plans : confirmations humaines, rejets, risques.
5. Mission réussie = au moins une action matérielle réussie (les affirmations seules ne concluent jamais) ; vérification finale au root.
6. Découverte (PD) à la demande uniquement ; sans matière exploitable, réponse directe sans boucle.

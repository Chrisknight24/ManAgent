# HOST_CONTRACT — Comment utiliser ManAgent sans lire son code

> Langue : **Français** · [English](en/HOST_CONTRACT.md).
> Les deux versions suivent la même numérotation. La version française est la
> référence ; en cas d'écart, ce fichier gagne.

ManAgent est une boîte noire (black box = on l'utilise sans voir l'intérieur).
L'hôte (Qt, Web, CLI) ne touche JAMAIS aux `.py`. Il lance un processus, envoie du JSON sur stdin (entrée standard), lit du JSON sur stdout (sortie standard).

Référence complète : `docs/PROTOCOL.md`. Ce contrat est le résumé stable pour intégrateur.

## 1. Lancement (launch)

Commande :
```
<MANAGENT_PYTHON> <MANAGENT_PATH> 
# ex dev : C:/.../ManAgent/.venv/Scripts/python.exe C:/.../ManAgent/main.py
```

- `MANAGENT_PATH` (variable d'environnement = réglage externe) : chemin vers `main.py`.
- `MANAGENT_PYTHON` : python du `.venv` de ManAgent. Ne pas utiliser le python système.
- Dossier de travail (working dir) : le dossier ManAgent (pour `prompts/`, `rules.md`).
- Protocole : une ligne = un JSON. Pas de log texte sur stdout, que du JSON.
- Premier signal attendu : `{"type":"event","event":"runtime.ready","payload":{}}` (voir `main.py`, `core/constants.py:32`).
- Handshake de version : `runtime.configure` envoie `"protocol_version": "1"` (top-level) ; `runtime.configured` la renvoie. Mismatch = erreur bruyante, pas de session.
- Clés API : jamais en dur. Utilisez `"api_key": "env:MA_VARIABLE"` (une liste est acceptée pour la rotation). Variable absente = chaîne vide + avertissement, jamais de crash.

Santé (healthcheck) : si pas de `runtime.ready` en 15s → tuer le QProcess et relancer.

## 2. Paquets (packets)

Requête (hôte → ManAgent), voir `transport/packet_models.py:17` :
```json
{"id":"req_001","type":"request","action":"chat.send","payload":{"content":"Bonjour"}}
```

Réponse (ManAgent → hôte) :
```json
{"id":"req_001","type":"response","status":"success","payload":{}}
```

Événement temps réel (streaming, observabilité) :
```json
{"type":"event","event":"response.chunk","payload":{"text":"Bon..."}}
```

Erreur :
```json
{"type":"error","message":"Provider unavailable"}
```

Règle : `action` est toujours en minuscules avec un point (`runtime.configure`, `tool.result`).

## 3. Séquence obligatoire

1. `runtime.configure` — providers + clés + prompt système. À faire avant tout `chat.send`.
```json
{"type":"request","action":"runtime.configure","payload":{
  "system_prompt":"You are a helpful assistant.",
  "language":"en",
  "providers":[{"name":"groq","api_key":"gsk_xxx","model":"llama-3.3-70b-versatile"}]
}}
```
   `language` choisit les prompts `.md` : code court (`fr`, `en`) ou nom
   (`French`). Priorité : `runtime.configure.language` > manifeste
   (`language` / `langue` / `locale`, racine, `environment` ou `metadata`) >
   langue courante. Une langue sans dossier `prompts/<lang>` retombe sur
   `en`, jamais sur `base` (français) en silence.
   `system_prompt` est le **persona** de l'hôte. Il doit être écrit dans la
   langue choisie (ou rester neutre) : le harnais ne le traduit pas. Pour que
   la langue des réponses reste fiable même si le persona est dans une autre
   langue, le harnais ajoute à ce persona une directive de langue dérivée de
   `language` (`LANGUAGE RULE: always answer the user in <langue>`). Le
   persona n'est jamais remplacé, seule la langue des réponses est fixée.
2. `host.manifest.register` — déclarer l'hôte (exemple `docs/host.manifest.example.json`).
   Chaque outil déclare `kind` : `"perception"` (lit le monde sans le changer)
   ou `"action"` (le change). Sans `kind` = traité comme action (prudence).
   Vocabulaire ouvert : un robot déclare pareil (`lidar_scan` = perception...).
3. `chat.send` — envoyer missions.
4. Écouter `response.chunk` / `response.completed` + `plan.generated` / `execution.completed`.

## 3a. Lire le monde (méta-outil `perceive_understand`)

Règle : le planner n'appelle JAMAIS un outil `[perception]` en direct.
Pour voir avant de décider ou vérifier après avoir agi, il utilise :
```json
{"tool_name": "perceive_understand", "question": "où est la porte ?",
 "source_tool": "lidar_scan", "source_args": {},
 "format_response": "direction et distance en mètres"}
```
- `question` : que chercher, en langage naturel (obligatoire).
- `source_tool` + `source_args` : quel outil hôte appeler (ou `source_data` : variable déjà disponible).
- `format_response` : format strict attendu (vide = rapport libre).
Le système appelle la source, fait comprendre par LLM, renvoie la valeur.

## 3b. Embeddings (lite / local / remote)

L'hôte choisit le mode dans `runtime.configure` (simple pour l'utilisateur du setup) :
```json
{"type":"request","action":"runtime.configure","payload":{
  "system_prompt":"...",
  "providers":[...],
  "embeddings":{"mode":"lite"}
}}
```
- `"mode":"lite"` (défaut) : 0 Mo, offline, précision réduite. Suffit pour démarrer.
- `"mode":"local"` : `"model":"sentence-transformers/all-MiniLM-L6-v2"`. Précis, ~500 Mo + téléchargement au premier run dans `%APPDATA%/ManAgent/models`.
- `"mode":"remote"` : `"model":"text-embedding-3-small","api_key":"sk-...","base_url":"https://api.openai.com/v1"`. Précis, 0 Mo local, facturé à l'usage.
- Format avancé (legacy) : `"embedding_models":[{"type":"hash"|"sentence-transformer"|"remote",...}],"active_embedding_model":"..."`.

La réponse `runtime.configured` et l'événement associé renvoient `embeddings_mode` + `active_embedding_model`.
L'hôte peut déclarer ses capacités dans le manifest : `"capabilities":["mouse","keyboard","embeddings-local"]`.

## 3c. Gestion des modèles (UI setup — query, pas de dur)

Séquence recommandée pour l'écran modèles de l'hôte :
1. `{"action":"embeddings.catalog","payload":{}}` → `{"models":[{"id","display_name","type","languages","size_mb","dim","installed","size_bytes","active"}]}`. Remplir la liste + tailles + état installé. Jamais de modèle en dur côté hôte.
2. Bouton Télécharger → `{"action":"embeddings.prepare","payload":{"id":"..."}}` → events `embedding.download_started/finished/error` (+ progression `EMBEDDING_MODEL_LOADING/...` pour le local). Option `force:true` pour re-télécharger, `set_default:true` pour activer de suite.
3. Bouton Par défaut → `{"action":"embeddings.set_default","payload":{"id":"..."}}` → bascule à chaud (réponse + event `embedding.active_changed`). Erreur claire si non installé (« appelez embeddings.prepare d'abord »). Mémoire séparée par modèle : pas de mélange, anciennes données préservées.
4. Bouton Annuler (pendant un download) → `{"action":"embeddings.cancel","payload":{"id":"..."}}` (reprise auto au prochain prepare). Le prepare vérifie l'espace disque avant et refuse clairement si insuffisant.
4. Alternative en une fois : `runtime.configure {"embeddings":{"mode":"lite|local|remote",...}}` (voir §3b).

## 3d. Nom du monde (alias, optionnel)

La découverte d'état (`world`) affiche une cible fictive stable car le monde
n'a pas d'inventaire : `"this_world"` par défaut. Pour un nom métier
(ex : `"atelier"`, `"ligne-3"`), déclarez `"metadata": {"world_alias": "atelier"}`
dans le manifeste. Pas de nouveau champ : `metadata` est libre.

## 3e. Descriptions d'outils rigides (obligatoire, imposé par ManAgent)

Le cerveau ne voit que vos descriptions. Flou = hallucination mécanique,
pas mauvaise volonté. Règles absolues pour chaque outil déclaré :

1. **Provenance des refs** : tout param de type référence (IDs, fenêtres,
   cibles, cases) doit dire d'où vient la valeur (sortie d'un outil
   précédent, verbatim, jamais inventée) et nommer l'erreur de refus sinon.
   Ex : `target_id` vient d'une sortie `perceive` de cette mission, inventé
   = échec `STALE_REF`.
2. **Enchaînements** : si un outil en nécessite un autre avant lui
   (percevoir avant d'attendre, capturer avant de cliquer), écrivez-le.
3. **Danger explicite** : chaque interdit porte sa sanction
   (`Ne devine jamais : sans ID valide, échec TARGET_NOT_FOUND`).
   Une permission sans garde (`pas besoin de l'avoir perçu`) sera lue
   comme une autorisation d'inventer.
4. **Exemple d'usage si ambigu** : si un paramètre se comprend mal
   (format d'ID, guillemets, casse), ajoutez un exemple d'appel complet
   dans la description.
5. **Enum obligatoire sur vocabulaire fermé** : tout paramètre qui n'accepte
   qu'une liste finie de valeurs (ex : `mode`, `action`) DOIT déclarer
   `"enum": [...]` dans son schéma. Sans `enum`, la prévalidation cerveau
   est aveugle et vos propres refus deviennent la seule garde.
6. **Garde-fous d'adaptation** : vos outils doivent tolérer les données
   du cerveau (espaces, guillemets parasites, casse) et adapter en
   silence quand c'est sans risque, ou refuser avec le motif exact sinon.
   Le cerveau suit les descriptions au mieux ; si rien n'est clair, il
   devine — c'est mécanique.

## 3f. Effets des outils (optionnel)

Chaque outil peut déclarer `effects` : `"deterministic"` (le résultat
annoncé égale toujours l'effet réel) ou `"uncertain"` (les deux peuvent
différer). Défauts prudents : `[action]` = `"uncertain"`, `[perception]`
et utilitaires = rien. Un hôte déterministe déclare `"deterministic"`
une fois et ne paie aucune vérification en plus. Détail : `docs/ALIGNMENT.md`.
- `effects_timeout_ms` (optionnel, entier, millisecondes) : attente
  insérée par le cerveau après chaque appel réussi à cet outil. Absent
  = aucune attente.
- `changing_effects` (optionnel, liste ouverte) : events de changement
  que l'hôte sait détecter (`foreground_changed`, `focus_changed`,
  `screen_diff`, `app_loading`, `app_closing`…) + `max_wait_ms`
  par outil (défaut hôte sinon). L'hôte attend activement après une
  action marquée, retourne `false + no_world_change_detected` sinon.
  Le cerveau ne bloque jamais : timeout client = `max_wait_ms` + marge.

## 3g. État du monde (optionnel, recommandé pour les hôtes visuels)

Pour que le cerveau sache « où il est » sans deviner :
- Soit déclarez `world_snapshot: {source_tool, source_args, max_chars}` (metadata ou environment du manifeste) : source lue à la demande, texte capé.
- Soit exposez un outil nommé `get_world_state`, kind `[perception]`, sans param obligatoire : il sera appelé par défaut (texte court : fenêtre avant-plan, focus, état).
- Sinon rien : le cerveau continue sans photo (nécessite un redémarrage du raisonnement sans contexte).
- Points de lecture : avant faisabilité, avant chaque plan, avant chaque convergence (jamais jugé comme preuve, que du contexte).
- Convention `get_world_state` documentée ici : retour texte brut ou `{summary_text, full}` (résumé dans le prompt, détail via PD).
- `max_chars` est un **plafond**, pas une consigne de richesse : le cerveau
  demande son propre budget (2000 par défaut, réglable par
  `world_snapshot.max_chars` dans le payload d'exécution ou par
  `MANAGENT_WORLD_SNAPSHOT_CHARS`) et prend le **minimum** des deux. Un plafond
  hôte plus large n'élargit donc jamais la lecture. Si le plafond hôte coupe
  sous 1200 caractères, le cerveau émet `world_snapshot.budget_low` : c'est un
  signal, pas une plainte. L'événement `world_snapshot` porte `budget`, `chars`
  et `truncated`, pour attribuer un contexte pauvre à un réglage plutôt qu'à
  l'hôte.

### 3g.1 `get_world_state` déclare `produces: targets` (P2.2)

Un hôte qui expose des cibles opaques peut déclarer, dans le contrat de
`get_world_state`, les chemins qui produisent des cibles :

```json
{
  "get_world_state": {
    "kind": "perception",
    "produces": [
      {"path": "windows[].target", "scope": "ui_element"},
      {"path": "focus", "scope": "ui_element"}
    ]
  }
}
```

**Décision runtime (2026-10-31)** : la photo du monde reste **descriptive**.
`fetch_world_state_snapshot` projette les cibles (`project_target_payload`)
avec `register=False` : elle les nomme pour que le modèle comprenne l'état,
mais **ne les inscrit pas** au registre. Pour agir sur une cible vue dans la
photo, l'entité doit passer par une étape de perception/target normale
(`perceive_understand` / outil `produces`), qui l'inscrit explicitement.
Raison : une photo peut être périmée entre sa lecture et l'action ; le gate
déterministe doit refuser une référence que le plan n'a pas réellement
produite. Aucune « adoption implicite » n'est faite par le harnais.

### 3g.2 Outil auxiliaire `window_control` (P2.3, doc seulement)

Pour les hôtes qui veulent exposer le contrôle de fenêtres sans multiplier
les outils, convention optionnelle :

```json
{
  "window_control": {
    "kind": "action",
    "parameters": {
      "target": {"type": "string"},
      "action": {"type": "string", "enum": ["foreground", "hide", "close"]}
    },
    "consumes": [{"param": "target", "scope": "ui_element", "required": true}]
  }
}
```

Le cerveau ne code **rien** de spécifique : c'est un outil normal à contrat
de cibles (`target` consommateur, `action` à valeurs fermées). Un hôte qui ne
le déclare pas ne voit aucune différence.

## 3h. Attente active par appel (optionnel)

Pour les gestes dont l'effet met du temps (lancer une appli puis taper
dedans) : `await_change` (optionnel, booléen) par appel `mouse`/`keyboard`.
Après ce geste, l'hôte vérifie activement que le monde a bougé. Absent ou
`false` = chemin rapide actuel, strictement rien ne change.
- Signaux autorisés (pas chers) : fenêtre avant-plan, focus, pixels (moteur
  `vision wait` existant), curseur sablier. Interdits : CPU, RAM, processus
  (coûteux, faux positifs).
- Non bloquant : scrutation 100-150 ms, sortie précoce (100-300 ms typique),
  plafond `max_wait_ms` par outil (défaut hôte sinon). Le cerveau ne bloque
  jamais : timeout client = `max_wait_ms` + marge.
- Phase 1 (actuelle) : le constat est rapporté dans `data` (ex :
  `{"awaited": true, "signal": "foreground_changed"}`), `result` inchangé.
  Phase 2 : `false` si rien n'a bougé — seulement quand le cerveau prouve
  digérer les signaux (retest commun).
- Correspondance : un step plan `monde=oui` peut poser `await_change=true`
  sur l'appel hôte (couplage auto côté cerveau, à venir). Le planner ne
  l'écrit jamais lui-même.
- Exemple : `{"action": "text", "text": "12+34=", "await_change": true}`.

## 3i. Cibles opaques (`target_contract`, optionnel)

Un hôte visuel manipule souvent des références qu'il ne faut **jamais** montrer
au LLM : handle de fenêtre, index DOM, identifiant interne, coordonnée stable.
`target_contract` permet à l'hôte de déclarer, outil par outil :

- les paramètres qui **consomment** une cible (clic, saisie, focus...) ;
- les chemins de résultat qui **produisent** des cibles (scan, perception...).

Le runtime garde la référence opaque, donne au LLM un **nom local** stable
(`target_ui_element_ab12cd34`), puis la résout au dernier moment vers la
référence brute avant l'appel hôte. Sans `target_contract`, rien ne change :
aucun nom n'est créé, aucun prompt cible n'apparaît, le comportement est
identique à l'octet près. Un seul interrupteur : la présence du contrat.

### Déclaration dans le manifeste

`target_contract` est un champ de l'outil, au même niveau que `parameters`
(schéma : `docs/host.manifest.schema.json`, exemple complet :
`docs/host.manifest.example.json`) :

```json
{
  "name": "click_element",
  "kind": "action",
  "description": "Clique un élément déjà perçu.",
  "parameters": {
    "type": "object",
    "properties": {
      "target": {"type": "string", "description": "Nom local de la cible."}
    },
    "required": ["target"]
  },
  "target_contract": {
    "version": 1,
    "consumes": [
      {"param": "target", "scope": "ui_element", "required": true}
    ]
  }
}
```

```json
{
  "name": "scan_ui",
  "kind": "perception",
  "description": "Liste les éléments visibles.",
  "parameters": {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"]
  },
  "target_contract": {
    "version": 1,
    "produces": [
      {
        "path": "data.targets",
        "mode": "candidates",
        "scope": "ui_element",
        "fields": {
          "ref": "id",
          "description": "label",
          "correlation_id": "corr",
          "generation": "gen"
        }
      }
    ]
  }
}
```

Règles de validation (le contrat est tout ou rien) :

- `version` vaut `1` ; absent ou invalide = contrat refusé, outil utilisable
  mais **inerte** côté cibles (diagnostic dans les logs).
- `consumes[].param` doit exister dans `parameters.properties` et être unique.
  Un `enum` y est interdit **sauf** avec `raw: allow` : un consommateur
  ordinaire reçoit un nom local (un `enum` le contredirait), alors qu'un
  consommateur `raw: allow` accepte aussi un littéral hôte, et l'`enum` décrit
  exactement ce vocabulaire fermé — il est alors validé au plan, pas contredit.
  Sans cette exception, un hôte devrait choisir entre valider son vocabulaire et
  déclarer le paramètre comme consommateur.
- Contrat tout ou rien : une seule erreur rend le contrat **inactif** (aucune
  cible ancrable par cet outil) et le log le dit explicitement. Un contrat
  partiellement appliqué fabriquerait de fausses preuves.
- Paramètres réservés, interdits comme consommateur : `source`, `source_data`,
  `sources` (ils gardent leur sens de référence de variable).
- `produces[].path` est un chemin pointé **relatif au résultat complet** :
  `data.targets` désigne `result["data"]["targets"]`.
- `mode` : `single` (une seule cible, auto-sélectionnée) ou `candidates`
  (liste ; le LLM choisit une clé locale).
- `scope` XOR `fields.scope` : scope fixe déclaré, ou scope lu sur chaque item.
  Un item sans scope exploitable est ignoré (une sortie `single` devient `null`).
- `fields.ref` est obligatoire. Les autres rôles reconnus sont `description`,
  `scope`, `correlation_id`, `generation`, `attributes` ; les rôles inconnus
  sont ignorés avec un avertissement.
- `fields.attributes` (optionnel) déclare des champs libres visibles par le
  sélecteur : `{"nom_public": "chemin.de.lecture"}`. Les valeurs sont copiées
  dans l'entrée et exposées telles quelles (`role`, `rect`, `cells`, ...),
  jamais la référence. Sans cette déclaration, le sélecteur ne voit que
  `key`, `description` et `scope`.
- `usable_as` (optionnel) élargit les scopes consommables : une cible de ce
  scope peut remplir un slot de chaque scope listé. Défaut : `[scope]`.
  La relation n'est pas transitive.
- Entrée déjà fournie (flux composite) : si le plan renseigne un consommateur
  **déclaré** dont le `scope` n'est pas offert par la source (surface,
  rafraîchissement, case...), cette valeur ne peut pas désigner un candidat :
  la sélection est **sautée** (aucun appel de modèle, aucun `preset` injecté) et
  le producteur reçoit exactement les arguments du plan. Un `raw: allow` sur ce
  consommateur autorise un littéral hôte (ex. `surface=bureau`) : sans lui, la
  valeur est traitée comme un nom local et refusée si inconnue.
- `kind_param` (optionnel) nomme le paramètre du producteur qui choisit le
  **type de cible produite** (`kind` par convention s'il est présent). Le
  cerveau ne connaît aucun type : il transmet la valeur telle quelle.
- `kind_scopes` (optionnel) déclare la table
  `type produit -> scopes d'entrée acceptés`, par exemple
  `{"ui": ["ui_preset"], "image": []}`. Une liste vide est une déclaration
  **forte** : aucun candidat observé ne peut produire ce type. Table absente,
  ou muette pour ce type = **aucune conclusion** : le comportement est
  strictement inchangé et seule la trace `target.kind_compat` le signale. Un
  refus (`TARGET_KIND_MISMATCH`) n'est prononcé que sur déclaration explicite.
- `occlusion` (optionnel) déclare quels attributs **publiés** portent le fait
  d'occultation : `{"blocked_by": ["covered_by"], "covers": ["occludes"]}`.
  `blocked_by` non vide/non faux ⇒ refus déterministe (`mismatch`) sans appel
  de modèle ; `covers` ⇒ jamais `match` (`uncertain`). Chaque nom doit figurer
  dans `fields.attributes`, sinon la déclaration est inapplicable
  (avertissement). Le cerveau ne déduit **jamais** l'occultation d'une
  géométrie ou d'un nom de champ : l'hôte affirme, le cerveau applique.
- Aucun `enum` sur un paramètre consommateur, et aucun `targets` legacy sans
  `target_contract` : le lint le signale et les cibles restent inertes.

### Consommer une cible

1. Le plan choisit un **nom local** déjà présent dans le registre :
   `target: "$@_target_ui_element_ab12cd34"`.
2. Le runtime résout le nom, vérifie l'état et le scope, puis envoie à l'hôte
   la **référence brute** sous le même paramètre :
   `{"target": {"hwnd": 7, "index": 3}}`. La référence n'est jamais envoyée
   au LLM.
3. Si le contrat contient plusieurs consommateurs, la résolution est
   **tout ou rien** : un seul nom inconnu, inactif ou de mauvais scope annule
   l'appel complet. Aucun `tool.requested` n'est émis, aucun effet hôte.

Le `tool.requested` peut porter `arguments_display` : une copie des arguments
avec les **noms locaux** (pour l'UI/logs hôte), tandis que `arguments` contient
les références brutes. Il n'est ajouté que si au moins un consommateur `deny` a
été résolu ; un consommateur `"raw": "allow"` reste inchangé et n'ajoute rien.

`raw` (défaut `deny`) :

- `deny` : la valeur doit être un nom local de cible ; texte mixte, référence
  brute ou nom inconnu = refus avant dispatch.
- `allow` : échappatoire legacy explicite. La valeur est transmise telle quelle,
  sans résolution ni validation ; aucune entrée `arguments_display` n'est
  ajoutée pour ce consommateur. À réserver aux outils qui ne peuvent pas encore
  migrer.

### Produire des cibles

Quand un outil producteur répond, l'hôte renvoie ses références brutes dans le
chemin déclaré :

```json
{"result": true,
 "data": {"targets": [
   {"id": {"hwnd": 7, "index": 3}, "label": "Fermer", "corr": "scan-1", "gen": 4}
 ]}}
```

Le runtime :

- enregistre chaque item valide et remplace le chemin par sa forme publique :
  `{"key": "target_ui_element_ab12cd34", "description": "Fermer",
    "scope": "ui_element"}` ;
- supprime la référence brute, `correlation_id` et `generation` de la vue
  stockée et de tout artefact LLM-facing ;
- ignore un item sans `ref` exploitable (liste : item omis ; `single` : `null`) ;
- ne réutilise jamais silencieusement une cible ressemblante.

Identité et fraîcheur :

- **dédup** : d'abord `correlation_id`, sinon la référence canonique (JSON trié).
  Une même cible garde le même nom local.
- **génération** : une génération supérieure ou égale met à jour l'entrée ; une
  génération absente n'écrase jamais une génération présente ; une génération
  inférieure est ignorée. Les entiers négatifs sont invalides.
- **ABA** : une cible invalidée n'est jamais réutilisée sous le même nom pour
  une autre cible. Si l'hôte la retrouve avec le même `correlation_id`, elle
  peut être réactivée sous son ancien nom ; sinon un nouveau nom local est
  créé et l'ancien reste mort.
- une référence doit être non vide et sans `NaN`/`Infinity`, sinon
  `TARGET_SCHEMA_INVALID` (diagnostic, l'item est ignoré).
- les descriptions sont des **données non fiables**, plafonnées à 200
  caractères, jamais des instructions.

### Compatibilité de type et occultation (déclarées par l'hôte)

Ces deux déclarations sont **facultatives** et non cassantes. Elles servent un
principe unique : l'hôte affirme ce que son monde contient, le cerveau applique.
Le cerveau n'infère ni la sémantique d'un type de cible, ni une occultation à
partir de positions ou de noms de champs.

```json
"produces": [{
  "path": "data.candidates",
  "mode": "candidates",
  "scope": "ui_preset",
  "kind_param": "kind",
  "kind_scopes": {"ui": ["ui_preset"], "image": []},
  "fields": {
    "ref": "id",
    "description": "name",
    "attributes": {"covered_by": "covered_by", "occludes": "occludes"}
  },
  "occlusion": {"blocked_by": ["covered_by"], "covers": ["occludes"]}
}]
```

- `kind_scopes` est consulté **avant** tout appel de sélection : les candidats
  dont le scope n'est pas accepté par le type demandé sont écartés, et si plus
  aucun ne reste, la réponse est `TARGET_KIND_MISMATCH` avec les scopes
  observés et les types alternatifs déclarés. Aucun type n'est codé côté
  cerveau : changer de vocabulaire ne demande aucun changement de code.
- La table est portée par le producteur qui possède `kind_param`, mais elle est
  évaluée sur les **candidats offerts au sélecteur** : ceux de la source en flux
  composite, ceux du producteur seulement en flux simple (où il n'existe pas
  d'autre entrée). Elle ne s'évalue **jamais** sur le payload de sortie du
  producteur. Un refus anticipé n'est prononcé que si aucune autre entrée
  n'existe : une ancre **offerte** au sélecteur (`disclosure.anchors`, et non un
  simple consommateur `raw: allow`), ou un scope lu par item (`fields.scope`),
  laissent la sélection se dérouler. `kind_scopes` ne régit que les **scopes de
  cibles locales** ; les ancres brutes restent régies par `disclosure.anchors` et
  `consumes[].raw`.
- `occlusion.blocked_by` / `occlusion.covers` nomment des attributs **déjà
  publiés** via `fields.attributes`. Un attribut muet (`""`, `[]`, `false`,
  `0`) ne déclenche rien. Un attribut absent de `fields.attributes` rend la
  déclaration inapplicable et produit un avertissement de contrat.
- Sans ces clés, le comportement est celui de la version précédente : aucune
  régression, aucun refus nouveau.

### Inspections déclarées (`disclosure`) et ancres

Quand une lecture ne suffit pas (candidates ambiguës, zoom, fichier à
résoudre), l'hôte peut déclarer des **vues nommées**, des **types d'ancre
brute** et des **recettes d'inspection**. Le cerveau ne connaît aucun nom
d'outil ni aucun type de cible : il ne peut demander que ce qui est listé. Le
contrat reste en `version: 1` ; `disclosure` est optionnel et non cassant.

```json
"disclosure": {
  "version": 1,
  "reliability": "medium",
  "evidence": ["metadata"],
  "zoom_probe": "zoomer",
  "views": [
    {"name": "grid", "path": "data.grid", "description": "Grille de cellules"},
    {"name": "tree", "path": "data.tree", "description": "Arborescence"}
  ],
  "anchors": [
    {"kind": "cell", "param": "cell", "description": "Cellule brute", "reliability": "high"},
    {"kind": "file", "param": "path", "description": "Chemin de fichier"}
  ],
  "probes": [
    {
      "id": "elargir",
      "kind": "widen",
      "description": "Relit l'écran avec la question comme indice.",
      "tool": "lire_ecran",
      "args": {},
      "hint_param": "question",
      "produces": ["candidates", "grid"]
    },
    {
      "id": "inspecter_cellule",
      "kind": "inspect",
      "tool": "lire_ecran",
      "subject": {"kind": "cell", "param": "cell"},
      "produces": ["candidates"]
    },
    {
      "id": "zoomer",
      "kind": "zoom",
      "tool": "lire_ecran",
      "subject": {"kind": "local", "param": "target"},
      "produces": ["candidates"]
    }
  ]
}
```

- **Invariant de repère** : toute vue (`views`) et toute valeur d'ancre doivent
  décrire le même repère que celui dans lequel l'hôte résout les ancres — en
  pratique la frame active au moment de l'appel. Une vue issue d'un crop ou
  d'une frame non active doit être exposée sous un **autre nom** (ou omise),
  jamais sous le nom d'une vue d'ancrage : le cerveau ne peut pas deviner
  qu'une grille ne correspond pas au repère des `cell`. De même, les attributs
  dérivés d'une frame (par exemple des cellules) doivent être exprimés dans ce
  repère ou omis.
- `reliability` (optionnel) : `high` | `medium` | `low`, défaut `medium`.
  Profil **déclaré** de fiabilité des cibles. Il choisit la profondeur de
  vérification : `high` = légère, `medium` = standard, `low` = approfondie et
  zoom automatique. Surcharges possibles : `produces[].reliability` et
  `anchors[].reliability` (le plus spécifique gagne). Ces surcharges ne
  s'appliquent qu'aux **candidates projetées** (celles lues via `produces`) :
  une ancre brute choisie directement n'est pas vérifiée par le moteur actuel,
  donc sa surcharge `anchors[].reliability` est sans effet pour l'instant.
  Absent = comportement actuel, aucune régression.
- `evidence` (optionnel) : liste de types de preuve que l'hôte sait joindre à
  une candidate. Valeurs : `metadata` (défaut), `image`, `rect`,
  `nested_targets`, `invariants`. Ce ne sont **pas des noms d'outils** : le
  cerveau ne lit que les preuves réellement présentes. Les images passent par
  le canal média, jamais en base64 dans le prompt. `nested_targets` désigne
  les **autres candidates visibles du monde courant**, pas une structure
  imbriquée : selon l'hôte, elles peuvent être internes au conteneur choisi ou
  simplement présentes sur l'écran. L'hôte n'a donc rien de particulier à
  fournir pour ce type.
- `zoom_probe` (optionnel) : `id` d'une sonde de `probes[]` qui inspecte une
  **candidate locale** (`subject.kind = "local"`). Le harnais l'utilise pour un
  zoom implicite après un verdict `mismatch` : il réinterroge le sélecteur sur
  **l'ancienne candidate**, avec la proposition du vérificateur en contexte.
  Le vérificateur ne choisit jamais ; il oriente (`next`, `prefer_internal`).
  Borne stricte : **1 zoom + 1 re-sélection**.
- `probes[].preserves_references` (optionnel, défaut `false`) : vrai si la
  sonde ne réattribue jamais des références déjà émises. Le cerveau conserve
  alors les candidates du monde précédent à côté des nouvelles. Faux ou absent
  = seul le nouveau monde est visible (comportement historique). Une capture
  qui invalide les anciens ids doit laisser ce champ à `false`.

#### Verdict de vérification (interne)

Le vérificateur renvoie `verdict` (`match` | `mismatch` | `uncertain`),
`confidence` (`low` | `medium` | `high`), `next` (`accept` | `zoom` | `replan`)
et `prefer_internal` (clé locale d'une cible interne, **indicateur**).

- `uncertain` → la cible est **acceptée avec un avertissement partagé**
  (planner + convergence) : jamais de fallback silencieux ni de refus dur.
- `mismatch` moyen/haut → zoom si possible, sinon replanification
  (`TARGET_MISMATCH`).
- `match` → acceptation, aucune suite.

Ces champs restent **optionnels** : sans `disclosure`, le comportement
historique est conservé à l'identique.


- `views[]` : `name` libre (grille, arborescence, capteurs...) et `path`
  pointé relatif au résultat complet. La vue est montrée au sélecteur, jamais
  une référence brute.
- `anchors[]` : `kind` est un **vocabulaire hôte** (`cell`, `file`, `key`,
  `joint`, `symbol`...), `param` le consommateur qui reçoit la valeur brute.
  Une cible finale `anchor` n'est acceptée que si son `kind` est déclaré ici
  (ou dérivé d'un consommateur `raw: allow`).
- `probes[]` : `id` stable, `kind` **libre** (le cerveau ne lui donne aucune
  sémantique), `tool` hôte déclaré, `args` fixes, `hint_param` (reçoit la
  question si le paramètre est vide), `subject` optionnel et `produces` (ce
  que la sonde rafraîchit).
- `subject.kind = "local"` : sujet = clé du registre (nom local). Tout autre
  `kind` renvoie à une ancre déclarée et exige un paramètre `raw: allow`.
- Le LLM ne fournit que `id` et sujet via `discovery_request` ; il ne peut ni
  inventer un outil, ni changer un argument fixe, ni inventer un `kind`.
- Budget : **2 inspections maximum**. Une sonde répétée pour le même sujet est
  refusée (`TARGET_PROBE_LOOP`). Budget épuisé = décision finale exigée.
- Une sonde `local` utilise le **nom local** si le paramètre est un
  consommateur déclaré (la membrane egress le résout), sinon la référence
  brute. Une sonde d'ancre exige un paramètre `raw: allow`.
- Cible finale `anchor` : uniquement si l'hôte déclare ce `kind` et un
  consommateur `raw: allow` correspondant. Sinon refus honnête
  `TARGET_ANCHOR_UNSUPPORTED`, aucune devinette.
- Les charges médias déclarées dans `returns` sont transmises au sélecteur
  par le canal média : jamais de base64 dans le prompt.

### Mises à jour (`target_updates`)

Un résultat peut invalider des cibles connues :

```json
{"result": true, "data": {"ok": true},
 "target_updates": [{"correlation_id": "scan-1", "op": "invalidate", "generation": 4}]}
```

- seul `op: "invalidate"` existe en v1 ; `op` absent vaut `invalidate` ;
- la cible est trouvée par `correlation_id`, sinon par `ref` ;
- si l'entrée a une génération, l'update doit fournir une génération
  supérieure ou égale ; une génération absente n'invalide pas une entrée
  générationnée ;
- l'update est appliqué **au plus tard avec le résultat de l'action**, même si
  `result` vaut `false`, puis retiré du payload stocké. Le LLM ne voit ni
  l'update ni la référence.

### Erreurs et paquets

Refus **avant dispatch** (aucun effet hôte) :

```json
{"result": false, "data": null, "dispatched": false,
 "error": {"code": "TARGET_NOT_FOUND", "message": "..."},
 "message": "..."}
```

| Code | Sens |
|---|---|
| `TARGET_NOT_FOUND` | nom local inconnu, texte mixte, ou aucune cible résolue |
| `TARGET_INACTIVE` | cible connue mais invalidée |
| `TARGET_SCOPE_MISMATCH` | scope produit incompatible avec le scope consommé |
| `TARGET_SCHEMA_INVALID` | nom local vide/mal formé, référence ou entrée invalide |
| `TARGET_STALE_REF` | réservé à un refus de référence signalé par l'hôte ; le runtime ne l'invente jamais |
| `TARGET_ANCHOR_UNSUPPORTED` | aucune cible sûre (ou ancre choisie sans consommateur `raw: allow` du `kind` déclaré) : refus honnête, pas de devinette |
| `TARGET_PROBE_LOOP` | même sonde redemandée pour le même sujet : inspection répétée refusée |

`TARGET_REF_REJECTED` n'existe pas. Un refus émis par l'hôte reste un refus
hôte (`result.status: "rejected"` + son `error.code`), pas une réécriture
runtime.

Champs de résultat :

- `dispatched: true` est ajouté par le runtime à un résultat hôte effectivement
  reçu si le contrat est actif et si l'hôte ne l'a pas déjà fourni. Le runtime
  ne remplace jamais une valeur hôte.
- `dispatched: false` signifie « rien n'a été envoyé à l'hôte » (refus avant
  dispatch).
- Sans contrat, le résultat hôte est renvoyé **inchangé** : aucun `dispatched`,
  aucun `arguments_display`.

### Surface de prompts

Tout est piloté par le manifeste, jamais par une option cachée :

- sans `target_contract` effectif : prompts **byte-identiques** à la version
  sans cibles ; aucun jeton `target_contract`, `output_target_name`, `TARGET_`,
  `dispatched` ni `(target)` ;
- avec un contrat effectif : seuls les blocs cibles minimaux apparaissent
  (`(target)` dans la ligne de registre, note de sélection si un producteur
  `candidates` existe, grammaire `output_target_name`). Les paramètres
  consommateurs sont marqués `[target]` dans la description de l'outil ;
- jamais de référence brute, `correlation_id`, `generation` ni payload hôte
  dans un prompt ; les cibles inactives et les alias morts ne sont pas affichés ;
- un contrat invalide ou partiel laisse le prompt de base et produit un
  diagnostic, jamais une section partielle ;
- `manifest_updated` ou un reset recalcule la surface immédiatement ; retirer
  le contrat fait disparaître les blocs.

Budget : la surface cible reste petite (marqueur + quelques lignes, ~200 tokens
au plus). `targets` est indépendant de `world` : déclarer des cibles n'active
pas le snapshot monde, et inversement.

### Lois hôte (L1-L5)

- **L1** : « rejeter » = aucun effet (atomique).
- **L2** : une référence invalidée n'est jamais réutilisée pour une autre
  cible sans `generation`.
- **L3** : un update/invalidation causé par une action est livré au plus tard
  avec le résultat de cette action.
- **L4** : l'hôte n'agit jamais sur un substitut ressemblant.
- **L5** : les descriptions de cibles sont des données non fiables.

### Non-bridage

TargetRegistry n'ajoute aucun plafond de sortie et ne baisse pas
`LLM_STRUCTURED_MAX_OUTPUT_TOKENS`. Un échec de cible est honnête : pas de
retry local, pas de substitution automatique, remontée au Solver. La référence
opaque reste côté runtime ; seul le nom local circule vers le LLM.

## 3j. Politique d'appel LLM (optionnel, `metadata.llm_policy`)

Le cerveau applique des délais par **classe d'usage** : une sélection de cible
n'a pas le même droit au temps qu'un plan. Sans déclaration, ses défauts
s'appliquent (sélecteur 120 s, analyse 300 s, défaut 600 s) ; tout est
surchargeable, rien n'est obligatoire.

```json
{"metadata": {"llm_policy": {
   "on_stall": "abort",
   "stall_interval_s": 30,
   "stream_structured": true,
   "profiles": {
     "selector": 120,
     "analysis": {"total_s": 300, "thinking_level": "high"},
     "default": 600
   }}}}
```

- `profiles` : une entrée par classe d'usage connue (`selector`, `analysis`,
  `default`). Une valeur numérique = secondes ; un objet accepte `total_s`.
  Toute classe inconnue retombe sur `default`. Bornes : 30 s à 1800 s.
- `stall_interval_s` : **battement de vie**. Tant qu'un appel est en vol, le
  cerveau émet `llm_call.stall` à cet intervalle (`kind`, `tick`, `elapsed_s`,
  `budget_s`, mission/solver quand ils sont connus). Il n'interrompt rien et ne
  raccourcit **jamais** le budget : le profil reste la seule autorité. Défaut
  30 s, bornes 1 s à 300 s ; `0`, `false` ou `"off"` désactivent explicitement.
- `stream_structured` : lecture en **flux** des réponses structurées (défaut
  `true`). Le provider consomme son flux natif ; le cerveau publie
  `llm_call.first_byte_ms` (latence jusqu'au premier contenu réel), sans
  changer le contrat de sortie (toujours l'objet validé). Un provider qui ne
  sait pas lire en flux garde son chemin classique et n'annonce **aucun**
  `first_byte_ms` : on ne mesure pas ce qui n'a pas été observé. `false` coupe
  le flux partout — coupe-circuit si un fournisseur se comporte mal en flux.
- `on_stall` : seul `abort` est actif. Les autres modes (reprise, rotation,
  bascule de fournisseur) appartiennent à un chantier ultérieur : ils sont
  ignorés bruyamment plutôt qu'acceptés en silence.
- `thinking_level` et `reasoning_effort` (par profil) : indices de raisonnement
  dans un vocabulaire **neutre** — `minimal`, `low`, `medium`, `high`. Le
  cerveau les transmet au fournisseur, qui les traduit dans son vocabulaire
  natif s'il sait le faire. Un fournisseur sans traduction native les ignore
  **explicitement** : aucune valeur n'est inventée à la place d'une absence.
  Une valeur hors vocabulaire est ignorée (log), jamais devinée. Quand ils sont
  déclarés, ils apparaissent dans l'événement `llm_call` (`thinking_level`,
  `reasoning_effort`), pour qu'on sache ce qui a été demandé.
- Un manifeste invalide n'empêche jamais l'exécution : une clé illisible est
  ignorée, le défaut s'applique.
- Événements liés : `llm_call` (durée, issue), `llm_call.stall` (battement),
  `world_snapshot.budget_low` (contexte du monde coupé sous le seuil utile).

## 4. Actions supportées (voir `core/constants.py:8`)

| Action | Usage |
|---|---|
| `runtime.configure` | config providers, obligatoire en premier |
| `host.manifest.register` | déclare tools + capabilities de l'hôte |
| `chat.send` | mission utilisateur |
| `chat.stop` / `chat.reset` | stop / reset conversation |
| `tool.result` | l'hôte renvoie le résultat d'un outil physique exécuté côté C++ |
| `skill.list_request` / `skill.payload_request` | lister / lire un skill |
| `skill.set_state` / `skill.repair` | quarantaine / réparation |
| `skill.export_package` / `skill.import_package` | partage de skills |
| `learner.analyze` | analyse post-mission |
| `system.warmup` / `system.reset_data` / `data.*` | maintenance |
| `stats.get` | compteurs tokens : `{"mission_id":"..."}` → usage, ou sans filtre → total + par mission |
| `rules.get` / `rules.set` | lire / changer les règles à chaud : `{"rules_text":"..."}` |

## 5. Boucle outils (l'hôte exécute, ManAgent décide)

ManAgent ne fait jamais le travail lui-même. Il demande (event `tool.requested`) :
`{"type":"event","event":"tool.requested","payload":{"call_id":"...","tool_name":"...","arguments":{...}}}`
L'hôte fait le VRAI travail (pas du faux), puis répond TOUJOURS avec ce format :
```json
{"type":"request","action":"tool.result","payload":{"call_id":"...","result":"..."}}
```
Le champ `result` est lui-même du JSON en texte, avec 3 clés simples :
- `result` : `true` (ça a marché) ou `false` (raté). Comparé à ce que le plan attendait.
- `data` : le résultat utile (optionnel : texte, objet, liste, ce que tu veux).
- `error_reason` : pourquoi ça a raté, avec les mots (si raté). Long texte accepté.

Exemple succès — l'outil a additionné :
```json
{"call_id":"abc123","result":"{\"result\": true, \"data\": {\"total\": 42}}"}
```
Exemple échec honnête — l'élément n'existe pas :
```json
{"call_id":"abc123","result":"{\"result\": false, \"error_reason\": \"bouton introuvable à l'écran\"}"}
```
`call_id` = le ticket de suivi (obligatoire, tel quel). Mauvais ticket → erreur claire.
Grosse donnée (> ~3000 caractères) = rangée à part et paginée, pas de panique.

## 5a. Sorties typées (optionnel, imposé par ManAgent)

Par défaut, `data` est traité comme du texte. Si un outil renvoie une
charge non textuelle (image, audio, PDF...), déclarez-la dans le manifeste,
par outil, champ `returns` (liste). Vocabulaire imposé : types MIME
standard (`image/jpeg`, `image/png`, `application/pdf`...), jamais de
noms propres. Vos noms d'outils et de champs restent libres.

### `required` et codes d'erreur — ce qui se passe AVANT le dispatch

Deux champs du manifeste changent le comportement du harnais, sans qu'aucun
nom d'outil ne soit connu de lui :

- **`parameters.required`** : un argument listé ici et absent du plan est
  refusé **avant tout appel**, avec le nom du champ manquant. Si vous ne
  déclarez pas `required`, ManAgent ne devine rien : votre outil reçoit
  l'appel et le refuse lui-même (une tentative de plan est alors consommée).
- **`error.code`** dans le résultat d'outil : un code fermé
  (`PROVIDER_UNAVAILABLE`, `PROVIDER_QUOTA_EXHAUSTED` par exemple) est lu sur
  le résultat **et** sur l'enveloppe d'échec de convergence. Un code
  d'infrastructure classe l'échec comme panne (ni le plan ni la cible ne sont
  en cause), y compris quand l'action a techniquement réussi. Sans code, le
  harnais juge le texte seul.

### `kind` et famille `TARGET_*`

Deux lectures génériques, sans qu'aucun nom d'outil ne soit connu :

- **`kind`** (`perception` | `action` | `utility`) décide de ce qui compte comme
  **action matérielle**. Seul `action` est compté dans le budget d'action et le
  relecteur de rallonge. Une lecture convergée reste un résultat réel (elle
  fonde une réponse), mais elle n'est jamais présentée comme une action.
- **Codes `TARGET_*` / `SURFACE_*`** : par famille (préfixe), un code de
  ciblage est classé **désalignement** (le monde n'a pas fourni la cible), pas
  panne d'outil ni faute de plan. Les codes de contrat (`TARGET_REQUIRED`,
  `TARGET_SCHEMA_INVALID`, `TARGET_PRODUCER_UNSUPPORTED`,
  `TARGET_PRODUCER_NOT_UTILITY`) restent des refus de contrat avec leur
  circuit dédié. Ajouter un code `TARGET_MON_FAIT` ne demande aucune
  modification côté ManAgent : **seul le préfixe compte**, ManAgent ne tient
  aucune liste de noms. Un code publié sans préfixe (`OFFSCREEN_RECT`,
  `FOCUS_ON_SELF`, `HOST_NOT_READY`, `TECHNICAL_FAILURE`) reste un échec
  ordinaire : il ne fabrique ni leçon de ciblage ni tentative non facturée.

ManAgent ne lit **aucune géométrie** de votre payload (`point`, `rect`,
élément sous le point, fenêtre attendue/résolue). Vérifier que le geste a
atteint la cible demandée est votre travail : publiez vos propres faits et
refus nommés, le cerveau les consomme tels quels.


### Texte multi-lignes et capacité d'ancrage — le contrat, pas une supposition

- **Un argument texte qui accepte plusieurs lignes les tape réellement.** Si
  votre outil clavier reçoit `text` et que le texte contient un saut de ligne,
  c'est à vous de le traduire en frappe de la touche correspondante (ou de
  déclarer le contraire). ManAgent ne découpe plus le texte à votre place et
  n'affirme plus ce que fait votre clavier : il transmet le texte tel quel.
  Un caractère de contrôle silencieusement ignoré produit une saisie
  tronquée que seul l'hôte peut expliquer (`characters_sent` compte la
  source, pas les événements).
- **`anchor_capability`** (facultatif, dans `invariants` d'une zone ou d'une
  cible) : ce que le monde sait de cette zone — `ui` (élément réel), `image`
  (rectangle seul, preuve visuelle à la charge du cerveau), `none` (rien de
  identifiable). Le harnais le transmet **comme preuve** au sélecteur et au
  vérificateur : déclarer `none` vaut mieux qu'un nom deviné. Ce n'est pas
  encore une règle déterministe de refus.

```json
{"name": "capturer_image", "kind": "perception",
 "parameters": {"type": "object", "properties": {}, "required": []},
 "returns": [
   {"field": "image_base64", "asset": "image/jpeg",
    "description": "Photo d'écran encodée base64."},
   {"field": "cadre", "asset": "application/json",
    "description": "Structure détectée."}
 ]}
```
- `field` : chemin pointé dans `data` (ex : `image_base64`, ou `apercu.vignette`).
- `asset` : type imposé. `image` seul suffit : ManAgent vérifie les octets
  (signature magique) et étiquette le vrai type. Un MIME plein (`image/jpeg`...)
  reste conseillé mais le contenu fait foi. Seuls les non-texte (`image`, `image/*`,
  `video/*`, `audio/*`, `application/pdf`) sont extraits en assets. Le reste reste inline.
- ManAgent enregistre chaque charge comme asset typé et expose son adresse
  (`outputs://...`) dans le registre. L'analyse d'image utilise l'adresse,
  jamais le base64. Sans déclaration `returns`, comportement inchangé (texte).

Types gérés, de bout en bout (déclaration → modèle) :

| Famille | Exemples | Sort réel |
|---|---|---|
| `image/*` | jpeg, png, webp, gif, bmp | pixels au modèle, si le modèle a la vision, sinon refus clair |
| `application/pdf` | pdf | document au modèle |
| `video/*`, `audio/*` | mp4, mp3 | enregistrés comme assets, pas encore envoyés au modèle |
| texte, JSON, CSV | le reste | inline + forage par tranches |

## 6. Observabilité (tout est observable)

Événements stables à logger côté hôte : `planner.start/finished`, `plan.generated`, `tools_manager.decision/execution/result`, `checkpoint.reached`, `breakout.occurred`, `execution.completed`, `learner.analyze_finished`. Voir `core/constants.py:31`, `transport/packet_models.py:39`.

Cycle de vie des plans (ids déterministes, 2026-10-19) — pour un tracker exact,
sans deviner l'ordre temporel :
- `plan.proposed {mission_id, parent_step_id, solver_id, plan_id}` : émis dès qu'un
  plan est proposé, AVANT la validation. Un plan `direct_answer` pur passe aussi par
  `plan.proposed` (sa validation est sautée : `plan_validation_skipped`).
- `plan_validation_decision` porte désormais `plan_id` (même id que le proposé).
- `plan.generated` porte `plan_id` (+ `supersedes: <plan_id précédent>` quand ce plan
  remplace une tentative antérieure). Seul un proposé ACCEPTÉ devient `plan.generated`.
- `plan.abandoned` porte `plan_id`, la VRAIE `reason` (cause concrète, plus le
  générique « Tentative X/Y ») et, si connue, `failed_step_id`.
- `step.status_changed` re-émet `plan_id` (regroupement des étapes par instance).
Tout est additif : un hôte qui ignore ces champs continue de fonctionner.

Inspection des prompts (debug) : lancez avec `MANAGENT_RECORD_PROMPTS=1` —
chaque prompt rendu est copié dans `prompts_log/` (dossier de données) avec
la liste des variables (noms seuls, jamais les valeurs/secrets).

Monde vivant via discovery : les entités autorisées (solver, planner en
retry, convergence) peuvent demander `world` (`inspect_state`,
`locate_target`, `verify_effect`) quand les données en main ne suffisent pas
— jamais systématiquement. Préavis hôte : chaque appel arrive en
`tool.requested` comme d'habitude, rien de nouveau à câbler.

## 7. Plan-first + rules

ManAgent répond toujours par un plan validé. L'utilisateur peut contraindre avec `rules.md` (confirmation humaine, rejets, niveaux de risque). L'hôte n'a pas besoin de relire les prompts.

Dev (fichier) : éditez `rules.md` + relancez. Prod (exe, sans fichier) : envoyez `runtime.configure {"rules_text":"..."}` une fois, ou `rules.set` à chaud + `rules.get` pour relire. L'override en mémoire est prioritaire sur le fichier. Vide = refusé avec erreur claire.

## 7b. Compteurs tokens (usage)

Chaque `llm_call` porte `usage = {prompt_tokens, completion_tokens, total_tokens, source}` où `source` vaut `real` (chiffre fournisseur), `estimated` (calcul local ~4 caractères = 1 token) ou absent. Jamais inventé : si le fournisseur ne dit rien, on estime et on l'écrit.

Query hôte — deux formes, ne pas confondre :
- Par mission (clés à plat) :
```json
{"type":"request","action":"stats.get","payload":{"mission_id":"m123"}}
→ {"mission_id":"m123","found":true,"prompt_tokens":1200,"completion_tokens":800,"total_tokens":2000,"calls":5,"real_calls":4,"estimated_calls":1}
```
- Globale (imbriquée : en global, lisez `total.*`) :
```json
{"type":"request","action":"stats.get","payload":{}}
→ {"found":true,"total":{"prompt_tokens":1200,"completion_tokens":800,"total_tokens":2000,"calls":5},"by_mission":{"m123":{...}},"truncations":{"Plan":1}}
```
Mission inconnue → `found:false` + zéros, pas d'erreur.

## 7c. Automatismes (skills) : qui décide des chiffres

Par défaut, ManAgent crée un automatisme après **2 succès de suite**, le teste 1 fois en fantôme, le met en quarantaine après **3 échecs**, le répare max **3 fois**. Ces chiffres sont des défauts affichés ici — c'est toi qui décides pour ton contexte.

| Réglage | Défaut | Sens simple |
|---|---|---|
| `discovery_threshold` | 2 | succès de suite avant de créer l'automatisme |
| `shadow_success_threshold` | 1 | essais fantôme réussis avant mise en prod |
| `shadow_mismatch_threshold` | 3 | désaccords avant quarantaine |
| `circuit_breaker_max_failures` | 3 | échecs de suite avant quarantaine |
| `max_repairs` | 3 | réparations avant retraite (`null` = infini, assumé) |
| `champion_margin` | 0.05 | avance exigée pour remplacer la version en prod |

3 façons de régler, de la plus large à la plus précise (la plus précise gagne, et chaque décision dit sa source dans les events) :
1. **Global** : `"skill_governance": {"circuit_breaker_max_failures": 1}` dans le manifeste.
2. **Sensibilité des outils** : `"sensitivity": "high"` sur un outil (ex : virement bancaire) → l'automatisme devient strict tout seul (seuils divisés par 2). `"low"` → souple (×2). Sans rien = standard.
3. **Par automatisme** : `"skill_governance": {"skills": {"skill.virement.envoyer": {"circuit_breaker_max_failures": 1}}}` (l'ID se lit dans `skill.list_request`).

Banque (strict, 1 échec suffit) :
```json
{"host_name": "banque", "tools": [{"name": "virement.envoyer", "sensitivity": "high", "requires_env": ["session_auth"]}], "skill_governance": {"max_repairs": 1}}
```
Démo (souple, on expérimente) :
```json
{"host_name": "demo", "skill_governance": {"circuit_breaker_max_failures": 5, "max_repairs": null}}
```
Règle d'or : un automatisme importé d'ailleurs démarre en fantôme (jamais confiance immédiate). Une v2 ne remplace la v1 qu'avec plus de preuves (marge ci-dessus).

## 7d. Exploration (limites réglables)

Quand le cerveau manque d'info, il explore (max 5 allers-retours et 10 étapes par défaut). Si le plafond est touché, l'event `discovery.ceiling_hit` le dit. Pour explorer plus :
```json
{"type":"request","action":"runtime.configure","payload":{"discovery":{"max_iterations":8,"max_session_steps":12}}}
```
Borné 1..20, défauts sinon. Plafond absolu : 20 (anti-boucle infinie).

## 7e. Embeddings : qui utilise ton modèle, combien ça pèse

Ton modèle choisi (`embeddings.mode` + catalogue) sert PARTOUT : mémoire des missions, leçons (écriture ET lecture), profils skills. Un seul espace à la fois, jamais de mélange. Leçons d'un autre modèle = ignorées avec log (garde dimension).

Poids mémoire vive (RAM) approximatifs :
| Modèle | RAM |
|---|---|
| `lite` (défaut) | 0 Mo, offline |
| MiniLM L6 / multilingue / e5-small | ~500 Mo |
| BGE-M3 | ~2,3 Go |
| `remote` (API) | 0 Mo local, facturé à l'usage |

1 Go+ en dev avec BGE-M3 = normal (torch + poids). Pour alléger : `lite` ou `remote`.

## 8. Compatibilité (versioning)

ManAgent affiche sa version via `pyproject.toml`. L'hôte envoie `host_version` dans le manifest. Règle : on n'ajoute que des champs optionnels, on ne renomme jamais une action existante sans montée de version majeure.

## 9. Checklist QProcess (Qt)

- `QProcess::start(MANAGENT_PYTHON, {MANAGENT_PATH})`, `setWorkingDirectory(managentDir)`
- `write(json + "\n")`, `readLine()` → `QJsonDocument::fromJson`
- Timeout `runtime.ready` : 15s. Timeout `chat.send` : selon mission, écouter `heartbeat`.
- Ne jamais parser stdout comme du texte, toujours comme JSON ligne par ligne.
- Règle v0 : ne traiter que les lignes qui commencent par `{` (sécurité).
  Les logs vont déjà sur stderr côté ManAgent (vérifié : seul le JSON va sur
  stdout) ; le filtre reste en ceinture + bretelles.
- Ne jamais aller lire les `.py`, utiliser ce contrat + `docs/PROTOCOL.md` + `docs/host.manifest.example.json`.

## GRAMMAIRE DES ÉTAPES

Chaque étape N produit automatiquement deux canaux :
- `$@_bool_step_N` : True si l'étape a réussi (pour une perception oui/non : oui), False sinon (non, ou échec).
- `$@_data_step_N` : le texte / les données renvoyées.

### Variables
- Tu ne cites que des noms AUTO (`$@_data_step_N`, `$@_bool_step_N`) ou du REGISTRE.
- `output_variable_name` (ex `data_résultat`) crée `$@_bool_<racine>` et `$@_data_<racine>`. Ne double jamais le préfixe (`$@_bool_bool_...` interdit).
- Une étape n'utilise que des variables d'étapes ANTÉRIEURES.
- `output_variable_name` ne va JAMAIS dans `tool_args_json` (champ de premier niveau seulement).
- Recopie EXACTEMENT les noms ; n'invente jamais de suffixe.
{% if targets_enabled %}
- `output_target_name` nomme une cible produite, réutilisée comme `$@_<nom>` uniquement dans un argument consommateur.
- Une action consommatrice reçoit un nom local produit avant elle ; un paramètre cible requis absent invalide le plan.
- Créer une cible : outil dont le contrat déclare `produces` ; sinon `output_target_name` est interdit.
- Première cible : `perceive_understand` + `source_tool` + `target_producer` + `target_description` + `output_target_name`, puis consommer `$@_<nom>`. Jamais de clé devinée (`t1`, `preset_*`) : elle n'existe qu'à l'exécution.
{% endif %}

### Conditions (`execute_if`) — deux formes seulement
- `$@_bool_step_N == True` (ou `== False`) : l'étape N a réussi (ou échoué). Pour une perception oui/non (`perceive_understand` + `format_response="yes or no"` + `expected_result="any"`), c'est le VERDICT : True = oui, False = non (un « non » est une valeur, pas une panne).
- `$@_data_step_N == "texte exact"` (ou `!=`) : ce qu'elle a renvoyé, en comparant le TEXTE.
- `and` / `or` autorisés. INTERDIT : `.result`, `.data`, `IN`, `CONTAINS`, fonctions.

> Ne branche pas une perception oui/non sur `$@_data_step_N == "yes"/"no"` : sur un « non », `data` peut être une description de repli. Le booléen porte le verdict.

### Champs avancés d'une étape
- `is_crucial: true` : met la donnée en avant dans le RUM (Registre Utile de Mission). À réserver à la donnée qui RÉPOND à la question (résultat, valeur, confirmation finale), jamais aux artefacts intermédiaires.
- `should_world_state_change_after_action: true` : tu attends un changement visible après l'action (sinon absent / `false`).
- `verify_with` : nom d'un outil `[perception]` pour vérifier un effet subtil (défaut `get_world_state`).
- `waiting_ms` : 0..30000 ms. Absent = défaut appliqué (hôte déclaré, sinon 3000 ms). AVANT si lecture, APRÈS si action.
- `execute_skill` : uniquement si un skill correspondant est listé. Tous ses paramètres requis doivent être renseignés (`@$_param_...`, jamais vide).

### Analyser une donnée ou une image
`llm_analyze_data` ne traite QU'UNE variable déjà produite (`source: "$@_data_xxx"`). Il n'existe pas de source magique (`current_screen`). Pour du visuel : d'abord un outil de capture → `output_variable_name`, puis exploite son résultat ; sinon le harnais avertira la convergence. Passe `$@_data_...` à `llm_analyze_data` (image déclarée : `$@_data_<étape>_<champ>`). Jamais d'`abstract_task` pour inspecter une variable : `tool_call` direct.

{# P-D (GO 03/11) : la checklist finale vit désormais dans l'include
   séparé `plan_checklist.md` (anti-doublon — le prompt planner a sa
   CHECKLIST dédiée et ne charge PAS cet include ;
   skill_repair / skill_synthesis l'incluent explicitement). #}

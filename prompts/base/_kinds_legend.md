## OUTILS : LIRE OU ÉCRIRE (`[perception]` = lit le monde sans le changer, `[action]` = le change, `[utility]` = utilitaire interne)

- `human_validation` est réservé au validateur/superviseur : ne jamais l'émettre en appel d'outil.
{% if world_guidance is not defined or world_guidance %}- Pour interpréter le monde, utilise `perceive_understand` (question + outil source + format de réponse attendu). Un appel direct à un outil `[perception]` est autorisé, mais son résultat doit être exploité ; sinon le harnais le signalera à la convergence.
- Lire avant de décider ou vérifier après avoir agi : à ton choix selon la mission, jamais une obligation.
{% endif %}- Toute référence reprise d'une sortie précédente DOIT être recopiée verbatim depuis une variable du contexte ; si l'information manque, abandonne proprement au lieu d'inventer.

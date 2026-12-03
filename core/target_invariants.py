# core/target_invariants.py
# =====================================================
# Contrôles GÉNÉRIQUES sur les payloads d'outils.
#
# Aucun nom d'outil, aucun nom de champ hôte, aucun vocabulaire de
# géométrie : ces contrôles ne lisent que la FORME d'une valeur
# (une chaîne qui EST du binaire inline). Tout ce qui dépend de ce que
# l'hôte publie — `point`, `rect`, un élément sous un point — appartient à
# l'hôte : le cerveau consomme son verdict et ses refus nommés, il ne
# reconstruit pas sa vérification.
# =====================================================

from typing import Any


def drop_inline_binary(value: Any, *, threshold: int = 256, sample: int = 4096) -> Any:
    """Remplace une chaîne binaire inline par un marqueur borné.

    Un crop/image encodé en base64 n'a rien à faire tronqué dans un prompt :
    tronqué, il est illisible comme image ET payé en tokens. Ici on ne devine
    pas un nom de champ : on reconnaît la FORME (data URI ou alphabet base64
    sans espace). Les octets restent disponibles par le canal média quand
    l'hôte les a déclarés (`returns`) ; sinon on publie taille + omission.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    if len(text) < threshold:
        return value
    head = text[:sample]
    if head.lower().startswith("data:") and ";base64," in head.lower()[:120]:
        return {"_type": "binary", "_chars": len(text), "_omitted": True}
    if any(ch.isspace() for ch in head):
        return value
    allowed = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
    )
    if all(ch in allowed for ch in head):
        return {"_type": "binary", "_chars": len(text), "_omitted": True}
    return value

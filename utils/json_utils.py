"""Lecture JSON tolérante aux sorties de modèles.

Les modèles écrivent parfois des chemins Windows (`C:\\Users\\...`) dans une
chaîne JSON sans doubler les backslashes. `json.loads` lève alors
`Invalid \\escape`, ou pire, interprète `\\t`/`\\b` comme des caractères de
contrôle et corrompt silencieusement le chemin (mission CondiFlow 01/12/2026,
`perceive_understand` sur une console).

Ce module centralise la réparation déjà utilisée pour les plans.
"""

import json
import re
from typing import Any

_VALID_ESCAPES = frozenset('"\\/bfnrt')
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# Littéral de chaîne JSON, tolérant aux échappements invalides : `\\.` avale
# n'importe quel caractère après un backslash, donc la correspondance reste
# alignée même sur `\l` ou `\U`.
_JSON_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"', re.S)
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:\\")


def _is_valid_unicode_escape(json_str: str, index: int) -> bool:
    """``\\u`` n'est valide que suivi de QUATRE chiffres hexadécimaux.

    Sans ce contrôle, `C:\\users\\...` était laissé tel quel (la lettre ``u``
    est dans la liste des échappements) puis rejeté par `json.loads`.
    """
    digits = json_str[index + 2:index + 6]
    return len(digits) == 4 and all(ch in _HEX_DIGITS for ch in digits)


def repair_invalid_escapes(json_str: str) -> str:
    """Double les backslashes devant les échappements non JSON (ex : ``\\l``).

    Les séquences JSON valides (``\\"``, ``\\\\``, ``\\n``, ``\\uXXXX``…) sont
    laissées intactes ; toute autre séquence est traitée comme un backslash
    littéral (cas typique : un chemin Windows dans une chaîne).
    """
    result = []
    i = 0
    n = len(json_str)
    while i < n:
        ch = json_str[i]
        if ch == "\\" and i + 1 < n:
            nxt = json_str[i + 1]
            if nxt == "u":
                if _is_valid_unicode_escape(json_str, i):
                    result.append(ch)
                    result.append(nxt)
                    i += 2
                    continue
                result.append("\\\\")
                i += 1
                continue
            if nxt in _VALID_ESCAPES:
                result.append(ch)
                result.append(nxt)
                i += 2
                continue
            result.append("\\\\")
            i += 1
            continue
        result.append(ch)
        i += 1
    return "".join(result)


_CONTROL_ESCAPES = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\b": "\\b",
    "\f": "\\f",
}


def repair_raw_control_chars(json_str: str) -> str:
    """Échappe les caractères de contrôle bruts à l'intérieur des chaînes.

    Même correctif que ``core.plan_models`` : un saut de ligne/tabulation
    littéral dans une valeur JSON rend le document invalide alors qu'il est
    récupérable sans ambiguïté. Hors chaîne, les caractères de contrôle
    (espaces JSON) sont laissés tels quels.
    """
    result = []
    in_string = False
    escaped = False
    for ch in json_str:
        if not in_string:
            if ch == '"':
                in_string = True
            result.append(ch)
            continue
        if escaped:
            result.append(ch)
            escaped = False
            continue
        if ch == "\\":
            result.append(ch)
            escaped = True
            continue
        if ch == '"':
            result.append(ch)
            in_string = False
            continue
        code = ord(ch)
        if code < 0x20:
            result.append(_CONTROL_ESCAPES.get(ch, f"\\u{code:04x}"))
            continue
        result.append(ch)
    return "".join(result)


def repair_windows_paths(json_str: str) -> str:
    """Traite les backslashes d'une valeur qui EST un chemin Windows.

    `json.loads` accepte `D:\\tools\\bin` en y lisant une tabulation et un
    backspace : le JSON est « valide » mais le chemin est faux. Quand une
    chaîne commence par une lettre de lecteur (`C:\\`), ses backslashes sont
    des séparateurs littéraux ; seuls `\\\\` et `\\"` restent des échappements.
    Les autres chaînes du document ne sont pas touchées.
    """
    def _fix_literal(match: "re.Match[str]") -> str:
        literal = match.group(0)
        content = literal[1:-1]
        if not _DRIVE_PREFIX_RE.match(content):
            return literal
        out = []
        i = 0
        n = len(content)
        while i < n:
            ch = content[i]
            if ch == "\\" and i + 1 < n:
                nxt = content[i + 1]
                if nxt in ('\\', '"'):
                    out.append(ch)
                    out.append(nxt)
                else:
                    out.append("\\\\")
                    out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return '"' + "".join(out) + '"'

    return _JSON_STRING_RE.sub(_fix_literal, json_str)


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def loads_lenient(raw: str) -> Any:
    """`json.loads` avec repli sur les réparations de forme.

    - Bloc Markdown ```json accepté.
    - Chaînes de chemin Windows réparées en priorité (avant que `\\t`/`\\b`
      ne soient lus comme des caractères de contrôle).
    - Échappements invalides réparés en dernier recours.

    Lève la dernière exception de parsing si aucune variante ne passe.
    """
    text = (raw or "").strip()
    if not text:
        # Même exception que `json.loads` : les appelants testent
        # `json.JSONDecodeError` sur une réponse vide.
        return json.loads(text)
    body = _strip_code_fence(text)
    candidates = [text]
    if body != text:
        candidates.append(body)

    last_error: Exception | None = None
    for candidate in candidates:
        variants = []
        path_fixed = repair_windows_paths(candidate)
        if path_fixed != candidate:
            variants.append(path_fixed)
        variants.append(candidate)
        escaped_fixed = repair_invalid_escapes(candidate)
        if escaped_fixed not in variants:
            variants.append(escaped_fixed)
        for base in (candidate, escaped_fixed):
            control_fixed = repair_raw_control_chars(base)
            if control_fixed != base and control_fixed not in variants:
                variants.append(control_fixed)
        for variant in variants:
            try:
                return json.loads(variant)
            except Exception as exc:  # noqa: BLE001 - on rend la dernière erreur
                last_error = exc
    assert last_error is not None
    raise last_error

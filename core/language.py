"""Résolution de la langue déclarée par l'hôte.

L'hôte peut annoncer sa langue de deux façons :

1. explicite dans ``runtime.configure.payload.language`` (priorité absolue) ;
2. via son manifeste : ``language`` / ``langue`` / ``locale``, au niveau
   racine, dans ``environment`` ou dans ``metadata`` (c'est ce que fait
   CondiFlow avec ``environment.langue``).

Le harnais normalise ces valeurs (``French``, ``fr_FR``, ``en-US``…) vers un
code court, puis ``PromptLoader`` choisit le dossier ``prompts/<code>``
réellement disponible. Une langue non supportée retombe sur ``en`` : elle ne
doit jamais rendre silencieusement les prompts ``base`` (français).

Fonctions pures, sans dépendance à l'orchestrateur.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Dict, Iterable, Set, Tuple

# Clés reconnues, dans l'ordre de priorité. ``locale`` est fréquent dans les
# manifestes système ; ``langue`` est la forme française historiquement
# utilisée par CondiFlow.
LANGUAGE_KEYS: Tuple[str, ...] = ("language", "langue", "lang", "locale", "chat_language")

# Alias lus par des humains (réglages Qt, noms de langues, codes ISO 639-2).
_ALIASES: Dict[str, str] = {
    # français
    "fr": "fr", "fra": "fr", "fre": "fr", "french": "fr",
    "francais": "fr", "français": "fr",
    # anglais
    "en": "en", "eng": "en", "english": "en", "anglais": "en",
    # autres langues : le harnais ne les force pas, mais un dossier
    # `prompts/<code>` peut exister chez un hôte qui les fournit.
    "es": "es", "spa": "es", "spanish": "es", "espagnol": "es",
    "de": "de", "deu": "de", "ger": "de", "german": "de", "allemand": "de",
    "it": "it", "ita": "it", "italian": "it", "italien": "it",
    "pt": "pt", "por": "pt", "portuguese": "pt", "portugais": "pt",
    "nl": "nl", "nld": "nl", "dut": "nl", "dutch": "nl", "neerlandais": "nl",
    "ja": "ja", "jpn": "ja", "japanese": "ja", "japonais": "ja",
    "zh": "zh", "zho": "zh", "chi": "zh", "chinese": "zh", "chinois": "zh",
    "ru": "ru", "rus": "ru", "russian": "ru", "russe": "ru",
    "ar": "ar", "ara": "ar", "arabic": "ar", "arabe": "ar",
    "tr": "tr", "tur": "tr", "turkish": "tr", "turc": "tr",
    "pl": "pl", "pol": "pl", "polish": "pl", "polonais": "pl",
    "ko": "ko", "kor": "ko", "korean": "ko", "coreen": "ko",
}


def _fold(value: Any) -> str:
    """Minuscules sans accents, pour comparer ``Français`` et ``francais``."""
    text = unicodedata.normalize("NFKD", str(value))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def normalize_language(value: Any) -> str:
    """Code court normalisé (``fr``, ``en``…), ou ``""`` si non identifiable.

    Accepte un nom de langue (``French``), un code court (``fr``), un code
    avec région (``fr_FR``, ``en-US``) et une liste de valeurs (première
    reconnue). Ne devine jamais une langue à partir d'un texte libre.
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        for item in value:
            lang = normalize_language(item)
            if lang:
                return lang
        return ""
    if not isinstance(value, str):
        return ""
    text = _fold(value).strip()
    if not text:
        return ""
    if text in _ALIASES:
        return _ALIASES[text]
    tokens = [token for token in re.split(r"[^a-z0-9]+", text) if token]
    if not tokens:
        return ""
    # ``fr-FR`` / ``en_US`` / ``French (France)`` : premier jeton reconnu.
    for token in tokens:
        if token in _ALIASES:
            return _ALIASES[token]
    # Code ISO inconnu de la table (ex. ``ca``) : on le garde tel quel.
    for token in tokens:
        if 2 <= len(token) <= 3 and token.isalpha():
            return token
    return ""


def _language_from_mapping(mapping: Any) -> str:
    """Langue portée par les clés directes d'un mapping (aucune descente)."""
    if not isinstance(mapping, dict):
        return ""
    for key in LANGUAGE_KEYS:
        if key in mapping:
            lang = normalize_language(mapping.get(key))
            if lang:
                return lang
    return ""


def language_from_manifest(manifest: Any) -> str:
    """Langue d'un manifeste hôte (dict ou ``HostManifest``).

    Priorité : clés racine, puis ``environment``, puis ``metadata``. Un
    manifeste qui déclare ``{"environment": {"langue": "fr-FR"}}`` est donc
    reconnu.
    """
    if manifest is None:
        return ""
    data: Any = manifest
    if not isinstance(data, dict):
        to_dict = getattr(manifest, "to_dict", None)
        if callable(to_dict):
            try:
                data = to_dict()
            except Exception:
                data = None
    if isinstance(data, dict):
        direct = _language_from_mapping(data)
        if direct:
            return direct
        for container in ("environment", "metadata", "context", "settings", "chat"):
            lang = _language_from_mapping(data.get(container))
            if lang:
                return lang
        return ""
    # Objet sans ``to_dict`` : lecture directe puis conteneurs.
    direct = _language_from_mapping(
        {key: getattr(manifest, key, None) for key in LANGUAGE_KEYS}
    )
    if direct:
        return direct
    for attr in ("environment", "metadata"):
        lang = _language_from_mapping(getattr(manifest, attr, None))
        if lang:
            return lang
    return ""


def explicit_language(payload: Any) -> str:
    """Langue explicitement envoyée par ``runtime.configure``.

    Uniquement les clés directes du payload (et ``runtime_configuration``,
    forme historique du contrat). Le manifeste est traité séparément pour
    garder la priorité ``runtime.configure.language`` > manifeste.
    """
    if not isinstance(payload, dict):
        return ""
    direct = _language_from_mapping(payload)
    if direct:
        return direct
    for container in ("runtime_configuration", "settings", "chat", "context"):
        lang = _language_from_mapping(payload.get(container))
        if lang:
            return lang
    return ""


def choose_language(
    payload: Any = None,
    manifest: Any = None,
    current: Any = "",
    current_source: str = "default",
) -> Tuple[str, str]:
    """Choisit ``(langue, source)`` selon la précédence du contrat.

    1. ``runtime.configure.payload.language`` (source ``runtime.configure``) ;
    2. langue du manifeste (source ``host_manifest``) ;
    3. langue courante (ou ``en``), en conservant sa source.

    Une langue déjà fixée explicitement par ``runtime.configure`` n'est jamais
    écrasée par un enregistrement de manifeste ultérieur.
    """
    payload_lang = explicit_language(payload)
    if payload_lang:
        return payload_lang, "runtime.configure"

    if current_source == "runtime.configure":
        return normalize_language(current) or "en", "runtime.configure"

    manifest_lang = language_from_manifest(manifest)
    if not manifest_lang and isinstance(payload, dict):
        manifest_lang = language_from_manifest(payload.get("host_manifest"))
    if manifest_lang:
        return manifest_lang, "host_manifest"

    fallback = normalize_language(current) or "en"
    return fallback, current_source or "default"


# Noms lisibles, utilisés dans les prompts et la directive de langue. Les clés
# sont les codes normalisés ; les valeurs anglaises servent de référence et les
# valeurs françaises gardent une phrase naturelle dans `prompts/fr`.
_LANGUAGE_NAMES_EN: Dict[str, str] = {
    "en": "English", "fr": "French", "es": "Spanish", "de": "German",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "ja": "Japanese",
    "zh": "Chinese", "ru": "Russian", "ar": "Arabic", "tr": "Turkish",
    "pl": "Polish", "ko": "Korean",
}
_LANGUAGE_NAMES_FR: Dict[str, str] = {
    "en": "anglais", "fr": "français", "es": "espagnol", "de": "allemand",
    "it": "italien", "pt": "portugais", "nl": "néerlandais", "ja": "japonais",
    "zh": "chinois", "ru": "russe", "ar": "arabe", "tr": "turc",
    "pl": "polonais", "ko": "coréen",
}


def language_name(value: Any, ui_lang: Any = "en") -> str:
    """Nom lisible de la langue (``English``, ``français``…).

    ``ui_lang`` choisit la table de noms : français si ``ui_lang`` est
    français, anglais sinon. Une langue inconnue est rendue par son code, et
    une valeur vide par ``English`` (défaut du harnais).
    """
    code = normalize_language(value)
    table = (
        _LANGUAGE_NAMES_FR
        if normalize_language(ui_lang) == "fr"
        else _LANGUAGE_NAMES_EN
    )
    if code in table:
        return table[code]
    if code:
        return code
    raw = str(value).strip() if isinstance(value, str) else ""
    return raw or "English"


def language_directive(value: Any) -> str:
    """Directive impérative de langue pour le system prompt de l'orchestrateur.

    Volontairement en anglais : comprise par tous les modèles, elle ne dépend
    pas de la langue du persona fourni par l'hôte. Elle ne remplace pas le
    persona ; elle fixe uniquement la langue des réponses, même si le
    ``system_prompt`` de l'hôte est écrit dans une autre langue.
    """
    name = language_name(value, ui_lang="en")
    return (
        "LANGUAGE RULE (highest priority): always answer the user in "
        f"{name}, regardless of the language of the request, the conversation "
        "history, or the instructions above."
    )


def available_prompt_languages(base_dir: str) -> Set[str]:
    """Sous-dossiers de ``prompts/`` (``base``, ``en``, ``fr``…)."""
    try:
        return {
            entry.name.strip().lower()
            for entry in os.scandir(base_dir)
            if entry.is_dir() and entry.name.strip()
        }
    except OSError:
        return set()


def pick_available_language(
    value: Any,
    available: Iterable[str],
    default: str = "en",
) -> str:
    """Dossier de prompts à utiliser pour ``value``, parmi ``available``.

    - la valeur brute correspond à un dossier (``base``, ``en``, langue
      custom) : ce dossier ;
    - sinon on normalise (``French`` → ``fr``) et on cherche ``fr`` ;
    - langue non supportée : ``en`` d'abord (jamais ``base`` en silence),
      puis la langue par défaut, puis un dossier déterministe.
    """
    avail = {str(item).strip().lower() for item in available if str(item).strip()}
    raw = str(value).strip().lower() if isinstance(value, str) else ""
    default_norm = normalize_language(default) or str(default or "").strip().lower()

    if raw and raw in avail:
        return raw
    norm = normalize_language(value)
    if norm and norm in avail:
        return norm
    if raw:
        prefix = re.split(r"[-_]", raw, 1)[0]
        if prefix and prefix in avail:
            return prefix
        # Langue demandée mais absente : repli explicite, jamais `base`.
        if "en" in avail:
            return "en"
        if default_norm in avail:
            return default_norm
        rest = sorted(avail - {"base"})
        if rest:
            return rest[0]
        if "base" in avail:
            return "base"
        return norm or default_norm or "en"

    # Aucune langue demandée : honorer la langue par défaut du loader.
    if default_norm in avail:
        return default_norm
    if "en" in avail:
        return "en"
    rest = sorted(avail - {"base"})
    if rest:
        return rest[0]
    if "base" in avail:
        return "base"
    return default_norm or "en"

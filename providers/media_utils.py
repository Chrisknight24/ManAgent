"""
providers/media_utils.py
========================
Normalisation et validation des médias, **agnostiques du provider**.

Règle d'or : le contenu fait foi, pas le MIME déclaré ni l'extension. On ne
construit jamais un data URI à partir d'octets qui ne sont pas une image
reconnue : un provider qui reçoit un faux PNG répond « unsupported image » et
la mission échoue sans explication utile (mission CondiFlow 2026-12-01).

Ce module est volontairement pur (stdlib uniquement) pour être testable vite
et utilisable par tous les providers.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import re
from typing import Any, Dict, Optional, Tuple


# Palette minimale, volontairement conservatrice : ce sont les formats
# réellement décodables par les APIs vision OpenAI-compatibles (DeepSeek
# documente JPEG, PNG, GIF et WebP). On ne transmet rien d'autre en aveugle.
SUPPORTED_IMAGE_MIMES = frozenset({
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
})

IMAGE_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
})

_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=\r\n\t ]+$")


def sniff_image_mime(blob: Any) -> Optional[str]:
    """Vrai type d'une image par signature magique (le contenu fait foi)."""
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 4:
        return None
    head = bytes(blob[:12])
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM":
        return "image/bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return None


def decode_data_uri(value: Any) -> Optional[bytes]:
    """Décode ``data:<mime>;base64,<payload>``. Retourne None si ce n'en est pas."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.lower().startswith("data:") or "," not in text:
        return None
    header, payload = text.split(",", 1)
    if ";base64" not in header.lower():
        return None
    try:
        return base64.b64decode(payload.strip(), validate=True)
    except Exception:
        return None


def decode_base64_if_any(value: Any) -> Optional[bytes]:
    """Décode une chaîne base64 pure (ASCII, longueur multiple de 4).

    Volontairement strict : un texte quelconque ne doit jamais être interprété
    comme du base64 par accident.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 16 or not _BASE64_RE.match(text):
        return None
    compact = re.sub(r"\s+", "", text)
    if len(compact) % 4 != 0:
        return None
    try:
        return base64.b64decode(compact, validate=True)
    except Exception:
        return None


def declared_mime(asset: Any, filename: str = "") -> str:
    """MIME déclaré par l'asset (métadonnée) ou deviné par le nom de fichier."""
    mime = ""
    try:
        meta = getattr(asset, "asset_meta", None)
        mime = str(getattr(meta, "mime_type", "") or "").strip().lower()
    except Exception:
        mime = ""
    if mime:
        return mime
    name = filename or str(getattr(asset, "filename", "") or "")
    guessed, _ = mimetypes.guess_type(name)
    return (guessed or "").strip().lower()


def extract_asset_bytes(asset: Any) -> Tuple[Optional[bytes], Optional[str]]:
    """Extrait les octets réels d'un asset et indique leur provenance.

    Ordre de priorité :
      1. ``raw_bytes`` (asset binaire typé, survit à la disparition du fichier) ;
      2. ``filepath`` (lecture binaire du fichier source) ;
      3. ``raw_content`` binaire ;
      4. ``raw_content`` texte : data URI / base64 / texte brut ;
      5. ``dump_data()`` en dernier recours (assets texte génériques).
    """
    raw = getattr(asset, "raw_bytes", None)
    if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
        return bytes(raw), "raw_bytes"

    filepath = getattr(asset, "filepath", None)
    if filepath:
        try:
            path = os.fspath(filepath)
        except Exception:
            path = None
        if path and os.path.exists(path):
            try:
                with open(path, "rb") as handle:
                    return handle.read(), "filepath"
            except Exception:
                pass

    raw_content = getattr(asset, "raw_content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > 0:
        return bytes(raw_content), "raw_content_bytes"
    if isinstance(raw_content, str) and raw_content.strip():
        decoded = decode_data_uri(raw_content)
        if decoded is not None:
            return decoded, "data_uri"
        decoded = decode_base64_if_any(raw_content)
        if decoded is not None:
            return decoded, "base64"
        return raw_content.encode("utf-8", errors="surrogatepass"), "raw_content_text"

    try:
        dumped = asset.dump_data()
    except Exception:
        dumped = None
    if isinstance(dumped, (bytes, bytearray)) and len(dumped) > 0:
        return bytes(dumped), "dump_bytes"
    if isinstance(dumped, str) and dumped.strip():
        decoded = decode_data_uri(dumped)
        if decoded is not None:
            return decoded, "dump_data_uri"
        decoded = decode_base64_if_any(dumped)
        if decoded is not None:
            return decoded, "dump_base64"
        return dumped.encode("utf-8", errors="surrogatepass"), "dump_text"

    return None, None


def _extension(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def normalize_media_asset(asset: Any) -> Dict[str, Any]:
    """Normalise un asset média en une entrée prête pour le payload provider.

    Retourne un dict stable (mêmes clés qu'avant) enrichi de :
      - ``invalid_reason`` : non vide si l'image déclarée n'est pas transmissible ;
      - ``declared_mime``  : ce que l'asset prétendait être ;
      - ``source``         : provenance réelle des octets.
    """
    filename = str(getattr(asset, "filename", "") or getattr(asset, "target_id", "asset") or "asset")
    declared = declared_mime(asset, filename)
    blob, source = extract_asset_bytes(asset)
    ext = _extension(filename)

    declared_image = declared.startswith("image/") or ext in IMAGE_EXTENSIONS
    declared_pdf = declared == "application/pdf" or ext == ".pdf"
    actual = sniff_image_mime(blob) if blob else None

    invalid_reason = ""
    is_image = False

    if declared_image:
        if not blob:
            invalid_reason = (
                "aucun octet image disponible (fichier source inaccessible et "
                "contenu texte altéré à l'ingestion)"
            )
        elif actual is None:
            invalid_reason = (
                "les octets ne sont pas une image valide (contenu corrompu, "
                "altéré ou ce n'est pas une image)"
            )
        elif actual not in SUPPORTED_IMAGE_MIMES:
            invalid_reason = f"format d'image non supporté ({actual})"
        else:
            is_image = True
            declared = actual
    elif actual is not None:
        # Le contenu contredit la déclaration : une image reste une image.
        if actual in SUPPORTED_IMAGE_MIMES:
            is_image = True
            declared = actual
        else:
            invalid_reason = f"format d'image non supporté ({actual})"

    mime_type = declared or (actual or "application/octet-stream")
    data_bytes = blob if is_image or declared_pdf or not declared_image else b""
    if invalid_reason:
        # Ne jamais laisser un faux data URI partir : on le rend explicite
        # dans le canal texte pour que le modèle sache qu'il ne voit rien.
        display_name = f"[IMAGE NON DÉCODABLE] {filename} — {invalid_reason}"
        return {
            "filename": display_name,
            "mime_type": "text/plain",
            "data_bytes": b"",
            "base64_data": "",
            "is_pdf": False,
            "is_image": False,
            "size_bytes": len(blob or b""),
            "invalid_reason": invalid_reason,
            "declared_mime": declared_mime(asset, filename),
            "source": source,
        }

    return {
        "filename": filename,
        "mime_type": mime_type,
        "data_bytes": data_bytes or b"",
        "base64_data": base64.b64encode(data_bytes or b"").decode("ascii"),
        "is_pdf": bool(declared_pdf),
        "is_image": bool(is_image),
        "size_bytes": len(blob or b""),
        "invalid_reason": "",
        "declared_mime": declared_mime(asset, filename),
        "source": source,
    }


def validate_image_asset(asset: Any) -> Optional[str]:
    """Retourne une raison claire si l'asset image n'est pas transmissible."""
    filename = str(getattr(asset, "filename", "") or getattr(asset, "target_id", "asset") or "asset")
    declared = declared_mime(asset, filename)
    ext = _extension(filename)
    if not (declared.startswith("image/") or ext in IMAGE_EXTENSIONS):
        return None
    normalized = normalize_media_asset(asset)
    return normalized.get("invalid_reason") or None

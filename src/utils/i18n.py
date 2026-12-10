# Catálogo JSON chaveado pelo texto-fonte (EN); fallback = própria chave.
# Adicionar idioma = novo arquivo em res/i18n/<code>.json (ver README na pasta).
import json
import locale
import logging
import os
from pathlib import Path

_log = logging.getLogger(__name__)

_catalog: dict[str, str] = {}
_lang = "en"

_DISPLAY_NAMES = {
    "en": "English",
    "pt_BR": "Português (Brasil)",
    "pt": "Português",
    "es": "Español",
    "de": "Deutsch",
    "fr": "Français",
}


def _i18n_dir() -> Path:
    try:
        from utils.paths import Paths

        return Paths.RES / "i18n"
    except Exception:
        return Path(__file__).resolve().parent.parent / "res" / "i18n"


def available_languages() -> list[str]:
    """Idiomas com catálogo em res/i18n/*.json (o nome do arquivo é o código)."""
    try:
        return sorted(p.stem for p in _i18n_dir().glob("*.json"))
    except Exception:
        return []


def language_name(code: str) -> str:
    return _DISPLAY_NAMES.get(code, code)


def _variants(code: str | None) -> list[str]:
    if not code:
        return []
    code = code.split(".")[0].split("@")[0].strip()
    if not code or code in ("C", "POSIX"):
        return []
    out = [code]
    if "_" in code:
        out.append(code.replace("_", "-"))
    if "-" in code:
        out.append(code.replace("-", "_"))
    base = code.replace("-", "_").split("_")[0]
    out.append(base)
    if base == "pt":
        out.append("pt_BR")
    return list(dict.fromkeys(out))


def _resolve(code: str | None) -> str:
    available = available_languages()
    for variant in _variants(code):
        if variant in available:
            return variant
    return "en"


def detect_language(explicit: str | None = None) -> str:
    """Ordem: explícito > QSettings 'language' > ASSELLA_LANG > locale do sistema."""
    if explicit:
        return _resolve(explicit)
    candidates: list[str] = []
    try:
        from utils.settings import get_settings

        saved = get_settings().value("language", None)
        if saved and str(saved).lower() not in ("auto", "system"):
            return _resolve(str(saved))
    except Exception as exc:
        _log.debug("i18n detect fallback: %s", exc)
    for env in ("ASSELLA_LANG", "ASSELLA_LANGUAGE"):
        if os.environ.get(env):
            return _resolve(os.environ[env])
    try:
        from PyQt6.QtCore import QCoreApplication, QLocale

        if QCoreApplication.instance() is not None:
            candidates.append(QLocale.system().name())
    except Exception as exc:
        _log.debug("i18n detect fallback: %s", exc)
    try:
        candidates.append(locale.getlocale()[0] or "")
    except Exception as exc:
        _log.debug("i18n detect fallback: %s", exc)
    for env in ("LANGUAGE", "LC_ALL", "LANG"):
        if os.environ.get(env):
            candidates.append(os.environ[env].split(":")[0])
    for candidate in candidates:
        resolved = _resolve(candidate)
        if resolved != "en":
            return resolved
    return "en"


def set_language(lang: str | None) -> str:
    global _catalog, _lang
    resolved = _resolve(lang) if lang else detect_language()
    catalog: dict[str, str] = {}
    if resolved != "en":
        path = _i18n_dir() / f"{resolved}.json"
        try:
            catalog = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            _log.debug("i18n catalog load fallback: %s", exc)
            catalog = {}
    _catalog = catalog
    _lang = resolved
    return _lang


def init_i18n(lang: str | None = None) -> str:
    return set_language(lang)


def current_language() -> str:
    return _lang


def tr(text: str, *args, **kwargs) -> str:
    """Traduz `text` (chave = texto-fonte EN); sem tradução, devolve o próprio texto."""
    result = _catalog.get(text, text)
    if args or kwargs:
        try:
            return result.format(*args, **kwargs)
        except (IndexError, KeyError, ValueError):
            return result
    return result


_ = tr
t = tr
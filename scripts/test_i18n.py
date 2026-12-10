#!/usr/bin/env python3
"""Smoke tests for i18n support (utils.i18n + res/i18n catalogs).

    QT_QPA_PLATFORM=offscreen python3 scripts/test_i18n.py
"""
import os
import re
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from PyQt6.QtWidgets import QApplication
except ImportError:  # sem Qt: testa só o catálogo/utils puros
    QApplication = None

from utils.i18n import (
    available_languages,
    current_language,
    detect_language,
    init_i18n,
    set_language,
    tr,
)

_failures = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        _failures.append(name)


app = QApplication([]) if QApplication else None

check("pt_BR catalog exists", "pt_BR" in available_languages())
check("explicit lang resolves", set_language("pt_BR") == "pt_BR")
check("unknown lang falls back to en", set_language("xx_XX") == "en")
check("fallback returns source", tr("Download") == "Download")

init_i18n("pt_BR")
check("current language", current_language() == "pt_BR")
pt = tr("Download")
check("known string translated", pt != "Download" and bool(pt.strip()))

os.environ["LANG"] = "pt_BR.UTF-8"
check("detect from LANG", detect_language() == "pt_BR")
check("format args", tr("Update All ({0})", 3).startswith(tr("Update All ({0})").split("{0}")[0]))

# Every catalog entry: placeholders and HTML tags preserved vs. the source key.
import json

catalog = json.loads((SRC_DIR / "res" / "i18n" / "pt_BR.json").read_text(encoding="utf-8"))
place = lambda s: re.findall(r"\{\d+(?:![rsa])?(?::[^{}]+)?\}", s)
tags = lambda s: re.findall(r"</?[a-zA-Z][^>\s]*", s)
bad = [k for k, v in catalog.items() if place(k) != place(v) or tags(k) != tags(v)]
check(f"placeholders/tags preserved ({len(bad)} bad)", not bad)

# Catalog covers every tr("...") key used in the code (scripts/extract_i18n.py).
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from extract_i18n import extract_keys

missing = extract_keys() - catalog.keys()
check(f"catalog covers code ({len(missing)} missing)", not missing)

print("FAILURES:", _failures if _failures else "none")
raise SystemExit(1 if _failures else 0)
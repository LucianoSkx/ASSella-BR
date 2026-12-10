#!/usr/bin/env python3
"""Extrai as chaves tr("...") de src/ e (re)gera o catálogo de um idioma.

Uso:
  python3 scripts/extract_i18n.py [pt_BR]        # cria/atualiza src/res/i18n/pt_BR.json
  python3 scripts/extract_i18n.py --check pt_BR  # só verifica cobertura (CI)

Chave = texto-fonte (inglês). Traduções existentes são preservadas;
chaves novas entram com o valor = chave (a traduzir); chaves removidas do
código são descartadas do catálogo.
"""
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
I18N_DIR = SRC / "res" / "i18n"


# Chaves legitimamente idênticas em qualquer idioma (marcas, CSS, IDs, unidades, URLs).
IDENTICAL_OK = frozenset({
    '[SmartUpdate] {0}',
    '[SlsAdvanced] {0}: {1}',
    '[at0mTab] {0}: {1}',
    '[wireproxy] {0}',
    '[SLSsteam] {0}',
    '[PluginManager] {0}',
    '[GameCache] {0}: {1}',
    'Online (DoH)',
    'Online (Wire)',
    'Online (Tor)',
    'Online ({0})',
    'Online',
    'E-mail',
    '{0}m {1:04.1f}s',
    '{0} v{1}',
    '{0}\nApp {1}',
    'AT0-M ({0})',
    'ASSella ({0})',
    'Hubcap API',
    'Local',
    'Config',
    '{0}...',
    '[library_rules] extract_depot_ids_from_file %s: %s',
    '[GameCache] apps: {0}',
    'Web UI: %s (%s: %s)',
    'Web UI: %s',
    'Python: %s',
    '[NativeHandoff] check_slssteam_active: {0}',
    '[NativeSteamDL] _check_slssteam_active: {0}',
    '[TaskManager] start_native_steam_handoff: {0} ({1}), auto_install={2}',
    '[AT0-M Sync] {0}',
    '[ThemedFileDialog] %s -> %s',
    '[Update All] {0}',
    'AppIDs',
    'BOOT',
    'UTOPIA',
    'NAVI',
    'LAYER09',
    'PROTOCOL7',
    'WIRED',
    'TACHIKOMA',
    'LETSALLLOVELAIN',
    'ECHIDNA',
    'CHIPS',
    'INTERFACE',
    'UPLOAD',
    'GODISINTHEWIRED',
    'ASSELLA',
    'BABEL',
    'CYBERIA',
    'DEUS',
    'EPTO',
    'GIG',
    'HORNET',
    'INFORNO',
    'JACKIN',
    'LILITH',
    'OMEGA',
    'SCILAB',
    'UNIX',
    'XANADU',
    'YGGDRASIL',
    'ZERO',
    'HACK',
    'ROOT',
    'LOGOS',
    'XEROX',
    'SLSsteam',
    'Steamless AIO / API',
    '07/26 - Detanup01',
    'drazy',
    'morrenus / atom0s',
    'Snake? Snake? SNAKE!',
    'Waka Waka Waka',
    '• {0}: {1}',
    'Status',
    '#',
    '[bold cyan]Branch:[/] [white]{0}[/white]',
    '[yellow]{0}[/yellow]',
    'Status: {0}',
    '❌ {0} (AppID {1}) — {2}',
    '\n        <div style="margin-bottom: 2px;">\n            <span style="color: #FFFFFF; font-weight: bold; font-size: 9pt;">{0}</span>\n            <span style="color: #888888; font-size: 8pt; float: right;">[{1}]</span>\n            <br/>\n            <span style="color: #DDDDDD; font-size: 8pt;">{2}</span>{3}\n        </div>\n        ',
    '0.00 B',
    '0.0s',
    '<a href="{0}" style="color: #666666; text-decoration: underline;">{1}</a>',
    '<a href="{0}" style="color: #999999; text-decoration: none; font-weight: bold;">{1}</a>',
    '<a href="{0}" style="color: #cccccc; text-decoration: none;">{1}</a>',
    "<b style='color: {0};'>{1}</b> / {2}",
    'API: --/-- | --',
    'ASSELA',
    'ASSella',
    'ASSella:',
    'ASSfixer',
    'App ID',
    'App ID: {0}',
    'App {0}',
    'AppID',
    'AppID {0}',
    'AppID: 0',
    'AppID: {0}',
    'AppID: {0}{1}',
    'Beta',
    'Branch',
    'Branch:',
    'Branch: public',
    'Branch: {0}',
    'Build {0}',
    'Build: {0}',
    'Canary',
    'Christmas Express',
    'DLC',
    'DLCs',
    'DLCs ({0})',
    'Denuvo',
    'Depot {0}',
    'Depots',
    'Depots ({0})',
    'Depots: AT0-M',
    'Desktop',
    'Distro: {0}',
    'DlcData',
    'DoH',
    'Downloads',
    'EOS Proxy',
    'Epsilon',
    'Extras',
    'Flying Witch & Stardust',
    'GitHub',
    'Goku (Kamehameha)',
    'Google Sans',
    'Hubcap',
    'Hubcap:',
    'Hubcap: {0}',
    'Id:',
    "Jack-o'-Lantern",
    'Linux ({0})',
    'Logs',
    'LuaTools',
    'M-{0}',
    'ManifestDeX',
    'Manual',
    'Mega Man (Buster)',
    'No',
    'Normal',
    'OK',
    'OpenSteamTool*',
    'PLATINUM',
    'Pac-Man & Dots',
    'Plugins',
    'R2',
    'Retro Ghost & Fog',
    'Roboto',
    'SLS',
    'SLSsteam:',
    'Shinobi Duel (Ninja Clash)',
    'Sonic (Green Hill)',
    'StateFlags = 6',
    'Status:',
    'Stealth',
    'Stealth:',
    'Steam',
    'Steam (Beta)',
    'Steam (Beta) ({0})',
    'Steam:',
    'SteamDB',
    'SteamDB:',
    'SteamPICS',
    'SteamRun',
    'SteamcmdAPI',
    'Steamless (.NET CLI)',
    'Steamless (Python)',
    'Tickets',
    'Token: {0}',
    'Tor',
    'Total: --',
    'Total: {0}',
    'Uran',
    'WebUI',
    'Windows ({0})',
    'Wire',
    'WireGuard',
    'Wirecutter',
    'Wudrm',
    'X',
    '[AT0-M]',
    '[OK] {0}',
    'bakabakabaka',
    'color: #FFFFFF; font-family: monospace; font-size: 9pt; border: none; background: transparent;',
    'color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;',
    'color: #FFFFFF; font-size: 9pt; border: none; background: transparent;',
    'color: {0}; font-size: 8.5pt; border: none; background: transparent;',
    'curl -fsSL headcrab.pages.dev | bash',
    'e.g. 23935869',
    'e.g. 2507001',
    'e.g. 4622465672933170056',
    'e.g. A7X9Q2',
    'enabled',
    'h3adcrab',
    'http://127.0.0.1:{0}',
    'http://{0}:{1} (Service)',
    'http://{0}:{1}/?token={2}',
    'notify',
    'offline',
    'online',
    'repair',
    'restart',
    'smallcrab',
    'update',
    'v{0}  ·  {1}',
    '{0:.1f}s',
    '{0}  (0x{1:x})',
    '{0} (Build {1})',
    "{0} : <b style='color: {1};'>{2}</b> via",
    '{0} Depots',
    '{0} Gateway: {1}',
    '{0} ms',
    '{0} pt',
    '{0} — ASSella',
    '{0} — AT0-M',
    '{0} • Depot {1}: {2}',
    '{0}: OK',
    '{0}m {1:.1f}s',
    '{0}{1} depot{2} · {3}',
    '• <b>Status:</b> {0}',
    'AT0-M',
    'at0-m',
    'auto_recover',
    'https://...workers.dev/hubcap',
    'r3set-crab',
    'run_on_reload',
    'SteamGridDB',
    'Material',
    'Bypass',
    'Netsock',
    'SLSonline',
    'Info',
    'Builds',
    'LuaFix',
    'Workshop',
    '{0}: {1}',
    'Downgrade',
})


def extract_keys() -> set[str]:
    keys: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "i18n.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (
                fn.attr if isinstance(fn, ast.Attribute) else "")
            if name != "tr":
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                if first.value.strip():
                    keys.add(first.value)
    # Textos exibíveis vindos de dados (manifesto de plugins), traduzidos no carregamento.
    manifest_path = SRC / "res" / "plugins" / "plugins_manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        manifest = None
    stack = [manifest]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k in ("description", "disabled_reason") and isinstance(v, str) and v.strip():
                    keys.add(v)
                else:
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return keys


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    check = "--check" in sys.argv
    lang = args[0] if args else "pt_BR"
    path = I18N_DIR / f"{lang}.json"
    keys = extract_keys()
    catalog: dict[str, str] = {}
    if path.exists():
        catalog = json.loads(path.read_text(encoding="utf-8"))
    new = keys - catalog.keys()
    stale = catalog.keys() - keys
    merged = {k: catalog.get(k, k) for k in sorted(keys)}
    untranslated = [k for k, v in merged.items() if v == k and k not in IDENTICAL_OK]
    print(f"lang={lang} keys={len(keys)} new={len(new)} stale={len(stale)} "
          f"untranslated={len(untranslated)}")
    if check:
        missing = sorted(new | set(untranslated))
        if missing:
            print("Faltando/tradução pendente:")
            for k in missing[:20]:
                print(f"  {k!r}")
            return 1
        return 0
    I18N_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
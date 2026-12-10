from utils.i18n import tr
import concurrent.futures
import os
import re
import tempfile
import zipfile
import logging
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List, Union, Callable

logger = logging.getLogger(__name__)


def sanitize_manifest_bytes(manifest_bytes: bytes) -> bytes:
    """
    Sanitize null characters from filenames and linktargets in a DepotManifest.
    Returns cleaned serialized manifest bytes (uncompressed).
    If no null characters are present or parsing fails, returns original bytes.
    """
    if not manifest_bytes:
        return manifest_bytes
    try:
        from steam.core.manifest import DepotManifest
        dm = DepotManifest(manifest_bytes)
        modified = False
        if hasattr(dm, "payload") and hasattr(dm.payload, "mappings"):
            for m in dm.payload.mappings:
                if hasattr(m, "filename") and m.filename:
                    if isinstance(m.filename, str) and "\x00" in m.filename:
                        m.filename = m.filename.replace("\x00", "")
                        modified = True
                    elif isinstance(m.filename, bytes) and b"\x00" in m.filename:
                        m.filename = m.filename.replace(b"\x00", b"").decode("utf-8", errors="replace")
                        modified = True
                if hasattr(m, "linktarget") and m.linktarget:
                    if isinstance(m.linktarget, str) and "\x00" in m.linktarget:
                        m.linktarget = m.linktarget.replace("\x00", "")
                        modified = True
                    elif isinstance(m.linktarget, bytes) and b"\x00" in m.linktarget:
                        m.linktarget = m.linktarget.replace(b"\x00", b"").decode("utf-8", errors="replace")
                        modified = True
        if modified:
            return dm.serialize(compress=False)
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Failed to sanitize manifest bytes: {0}').format(e))
    return manifest_bytes


def sanitize_manifest_file(file_path: Union[str, Path]) -> bool:
    """
    Sanitizes null characters in-place in a manifest file on disk if needed.
    Returns True if the file was modified, False otherwise.
    """
    p = Path(file_path)
    if not p.is_file():
        return False
    try:
        raw = p.read_bytes()
        cleaned = sanitize_manifest_bytes(raw)
        if cleaned != raw:
            p.write_bytes(cleaned)
            logger.info(tr('[ManifestResolver] Sanitized null characters in manifest: {0}').format(p.name))
            return True
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Failed to sanitize manifest file {0}: {1}').format(file_path, e))
    return False


def validate_manifest_reason(data: Union[bytes, str, Path]) -> Tuple[bool, str]:
    """Validate whether data or a file on disk is a parseable Steam DepotManifest.

    Returns ``(True, "ok")`` when valid, or ``(False, reason)`` describing why
    validation failed so callers can report concrete diagnostics.
    """
    try:
        if isinstance(data, (str, Path)):
            p = Path(data)
            if not p.is_file():
                return False, "manifest file missing on disk"
            sz = p.stat().st_size
            if sz == 0:
                return False, "manifest file is empty (0 bytes)"
            raw = p.read_bytes()
        else:
            raw = data
        if not raw:
            return False, "manifest payload is empty"
        if len(raw) < 16:
            return False, f"manifest payload too small ({len(raw)} bytes)"
    except Exception as e:
        return False, f"manifest read error: {e}"

    try:
        from steam.core.manifest import DepotManifest
    except ImportError:
        # Never treat a missing optional validator package as a corrupt manifest.
        # Fall back to the Valve manifest magic only: a ZIP container (the Hubcap
        # bundle) is not a DepotManifest and must not be accepted as one here.
        if raw[:4] == b"\xd0\x17\xf6\x71":
            return True, "ok (magic verified; steam.core.manifest unavailable)"
        if raw[:4] == b"PK\x03\x04":
            return False, (
                "validator unavailable and payload is a ZIP container, not a DepotManifest"
            )
        return False, "validator unavailable and payload lacks Valve manifest magic"

    # Only Valve's manifest magic reaches the parser. DepotManifest accepts
    # arbitrary bytes that happen to decode as protobuf: a real Hubcap bundle
    # ZIP parses into 100+ bogus mappings, so parsing alone cannot reject it.
    if raw[:4] != b"\xd0\x17\xf6\x71":
        if raw[:4] == b"PK\x03\x04":
            return False, "payload is a ZIP container, not a DepotManifest"
        return False, (
            f"payload lacks the Valve manifest magic 0x71F617D0 (first bytes: {raw[:4].hex()})"
        )

    try:
        dm = DepotManifest(raw)
        if not (hasattr(dm, "payload") and hasattr(dm.payload, "mappings")):
            return False, "parsed manifest has no payload mappings"
        return True, "ok"
    except Exception as e:
        return False, f"manifest parse error: {e}"


def is_valid_manifest(data: Union[bytes, str, Path]) -> bool:
    """
    Validates whether data or a file on disk represents a valid, parseable Steam DepotManifest.
    """
    ok, _ = validate_manifest_reason(data)
    return ok


def restore_depot_symlinks(manifest_source: Union[str, Path, bytes], install_dir: Union[str, Path]) -> List[Tuple[str, str]]:
    """
    Scans a Steam DepotManifest for symlink entries (flag 512 or linktarget specified)
    and ensures proper symbolic links are created on disk within install_dir.
    
    If a 0-byte placeholder or regular dummy file exists where the symlink should be,
    it is removed and replaced with the correct symbolic link.
    
    Returns a list of created/restored (link_path, target) tuples.
    """
    restored = []
    try:
        from steam.core.manifest import DepotManifest
        if isinstance(manifest_source, (str, Path)):
            p = Path(manifest_source)
            if not p.is_file() or p.stat().st_size == 0:
                return []
            raw = p.read_bytes()
        else:
            raw = manifest_source
            
        if not raw or len(raw) < 16:
            return []
            
        dm = DepotManifest(raw)
        if not hasattr(dm, "payload") or not hasattr(dm.payload, "mappings"):
            return []
            
        install_path = Path(install_dir)
        if not install_path.exists():
            return []

        # Containment root. Every destination is resolved and checked against
        # this before any filesystem mutation: `m.filename` is remote-supplied
        # and a value like "../../../home/user" (or an absolute path) would
        # otherwise escape the install directory and let us unlink/rmtree
        # arbitrary paths.
        try:
            install_root = install_path.resolve()
        except OSError as e:
            logger.warning(tr('[ManifestResolver] Cannot resolve install dir {0}: {1}').format(install_dir, e))
            return []

        for m in dm.payload.mappings:
            is_symlink = bool(getattr(m, "flags", 0) & 512) or bool(getattr(m, "linktarget", None))
            if not is_symlink or not getattr(m, "linktarget", None):
                continue

            rel_path_str = str(m.filename or "").replace("\\", os.sep)
            if not rel_path_str.strip():
                continue
            # Reject absolute paths outright; ``Path("/a") / "/b"`` is "/b".
            if os.path.isabs(rel_path_str) or rel_path_str.startswith(("/", "\\")):
                logger.warning(
                    tr('[ManifestResolver] Refusing absolute symlink path from manifest: {0r}').format(rel_path_str)
                )
                continue

            dest_file = install_path / rel_path_str
            try:
                resolved_dest = dest_file.resolve()
            except OSError:
                resolved_dest = dest_file
            if resolved_dest != install_root and install_root not in resolved_dest.parents:
                logger.warning(
                    tr('[ManifestResolver] Refusing symlink outside install dir: {0r} -> {1}').format(rel_path_str, resolved_dest)
                )
                continue

            target_str = str(m.linktarget).replace("\\", "/")  # Unix relative target
            # The link target itself must also stay inside the install dir.
            try:
                resolved_target = (dest_file.parent / target_str).resolve()
            except OSError:
                resolved_target = None
            if resolved_target is not None and install_root not in resolved_target.parents:
                logger.warning(
                    tr('[ManifestResolver] Refusing symlink target outside install dir: {0r} -> {1r}').format(rel_path_str, target_str)
                )
                continue

            try:
                dest_file.parent.mkdir(parents=True, exist_ok=True)

                # Check if it already exists as a symlink
                if dest_file.is_symlink():
                    try:
                        current_target = os.readlink(dest_file)
                        if current_target == target_str:
                            continue  # already correct
                    except OSError:
                        pass
                    dest_file.unlink(missing_ok=True)
                elif dest_file.exists():
                    # If it's a 0-byte placeholder regular file or broken entry, remove it
                    if dest_file.is_file() and dest_file.stat().st_size == 0:
                        dest_file.unlink()
                    elif dest_file.is_dir():
                        import shutil
                        shutil.rmtree(dest_file, ignore_errors=True)
                    else:
                        dest_file.unlink(missing_ok=True)

                os.symlink(target_str, dest_file)
                restored.append((str(dest_file), target_str))
                logger.info(tr('[ManifestResolver] Restored symlink: {0} -> {1}').format(dest_file, target_str))
            except Exception as e:
                logger.warning(tr('[ManifestResolver] Failed creating symlink {0} -> {1}: {2}').format(dest_file, target_str, e))
                
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Error parsing manifest for symlinks: {0}').format(e))
        
    return restored


def restore_all_game_symlinks(install_dir: Union[str, Path]) -> List[Tuple[str, str]]:
    """
    Checks .DepotDownloader/ in the game directory for all manifest files (*.manifest)
    and restores symlinks for each.
    """
    install_path = Path(install_dir)
    dd_dir = install_path / ".DepotDownloader"
    if not dd_dir.is_dir():
        return []
    total_restored = []
    for mf in dd_dir.glob("*.manifest"):
        res = restore_depot_symlinks(mf, install_path)
        total_restored.extend(res)
    return total_restored


def resolve_appid_from_depot(depot_id: str | int) -> Tuple[Optional[str], Optional[str]]:
    """Resolves the parent game AppID and game title from a Steam Depot ID.
    
    Checks in order:
    1. Local database (apps and steam_headers).
    2. DepotKeyManager (if cached).
    3. Steam Store API heuristics (e.g. depot_id // 10 * 10, depot_id - 1, etc.).
    4. Steam PICS fallback.
    """
    if not depot_id:
        return None, None

    depot_str = str(depot_id).strip()
    if not depot_str.isdigit():
        return None, None

    depot_int = int(depot_str)

    # 1. Local DepotKeyManager Query (Ground truth mapping of depot_id -> parent appid)
    try:
        from managers.depot_key_manager import DepotKeyManager, _lock
        dkm = DepotKeyManager()
        with _lock:
            conn = dkm._connect()
            cur = conn.cursor()
            cur.execute("SELECT appid FROM depot_keys WHERE depot_id = ?", (depot_str,))
            row = cur.fetchone()
            conn.close()
            if row and row[0]:
                aid = str(row[0])
                # Resolve title from local DB
                try:
                    from managers.db_manager import DatabaseManager
                    meta = DatabaseManager().get_app_info(aid)
                    if meta and meta.get("name"):
                        return aid, meta["name"]
                except Exception:
                    pass
                return aid, f"App {aid}"
    except Exception as e:
        logger.debug(tr('[ManifestResolver] DepotKeyManager query for depot {0} failed: {1}').format(depot_str, e))

    # 2. Local Database Query
    try:
        from managers.db_manager import DatabaseManager
        db = DatabaseManager()
        with db._conn_lock:
            cur = db.conn.cursor()
            # Direct match
            cur.execute("SELECT appid, name FROM apps WHERE appid = ?", (depot_str,))
            row = cur.fetchone()
            if row and row["appid"]:
                return str(row["appid"]), str(row["name"] or f"App {row['appid']}")
    except Exception as e:
        logger.debug(tr('[ManifestResolver] DB query for depot {0} failed: {1}').format(depot_str, e))

    # 3. Steam Store API Heuristic
    # Most Steam games allocate main depots as <appid> + 1, <appid> + 2, etc.
    # e.g. AppID 3159330 -> Depot 3159331; AppID 227900 -> Depot 227901.
    candidates: List[int] = []
    base_10 = (depot_int // 10) * 10
    if base_10 > 0:
        candidates.append(base_10)

    for offset in [0, -1, -2, -3, -4, -5, -10, 1, 2]:
        cand = depot_int + offset
        if cand > 0 and cand not in candidates:
            candidates.append(cand)

    import requests
    for cand in candidates:
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={cand}"
            resp = requests.get(url, timeout=3.5).json()
            cand_str = str(cand)
            if resp.get(cand_str, {}).get("success"):
                data = resp[cand_str].get("data", {})
                app_type = data.get("type", "")
                name = data.get("name")
                if app_type in ("game", "dlc", "application", "demo") and name:
                    logger.info(tr('[ManifestResolver] Resolved Depot {0} -> AppID {1} ({2}) via Store API').format(depot_str, cand, name))
                    return cand_str, name
        except Exception:
            continue

    # 4. Steam PICS Query
    try:
        from core.steam_api import get_depot_info_from_api
        for cand in candidates[:3]:
            info = get_depot_info_from_api(str(cand))
            if info and info.get("name"):
                depots = info.get("depots") or {}
                if depot_str in depots or cand == depot_int:
                    logger.info(tr('[ManifestResolver] Resolved Depot {0} -> AppID {1} ({2}) via PICS').format(depot_str, cand, info['name']))
                    return str(cand), info["name"]
    except Exception as e:
        logger.debug(tr('[ManifestResolver] PICS query for depot {0} failed: {1}').format(depot_str, e))

    return None, None


def inspect_manifest_file(manifest_path: str | Path) -> Dict[str, Any]:
    """Inspects a Steam .manifest file directly without network requests.
    
    Returns depot_id, manifest_id (gid), total_size, file_count, executables, and creation_time.
    """
    path = Path(manifest_path)
    result: Dict[str, Any] = {
        "depot_id": "",
        "manifest_id": "",
        "total_size": 0,
        "file_count": 0,
        "executables": [],
        "creation_time": 0,
    }

    if not path.exists():
        return result

    # Extract depot_id and manifest_id from filename pattern: <depot_id>_<manifest_id>.manifest
    stem = path.stem
    parts = stem.split("_")
    if len(parts) >= 2 and parts[0].isdigit():
        result["depot_id"] = parts[0]
        result["manifest_id"] = parts[1]

    try:
        from steam.core.manifest import DepotManifest
        data = path.read_bytes()
        m = DepotManifest(data)
        if m.depot_id:
            result["depot_id"] = str(m.depot_id)
        if m.gid:
            result["manifest_id"] = str(m.gid)
        result["creation_time"] = int(m.creation_time or 0)

        total_bytes = 0
        executables = []
        file_count = 0

        if hasattr(m, "payload") and hasattr(m.payload, "mappings"):
            for mapping in m.payload.mappings:
                file_count += 1
                size = getattr(mapping, "size", 0)
                total_bytes += size
                fn = getattr(mapping, "filename", "")
                if fn.lower().endswith(".exe") and not fn.lower().endswith("crashreport.exe"):
                    executables.append(fn)

        result["total_size"] = total_bytes
        result["file_count"] = file_count
        result["executables"] = executables[:5]
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Failed to parse manifest binary for {0}: {1}').format(path.name, e))

    return result


def ensure_depot_keys_for_app(appid: str, depot_id: Optional[str] = None) -> Tuple[Dict[str, str], Optional[str], Dict[str, str]]:
    """Ensures depot keys and app token are stored locally for the given AppID.
    
    If missing, downloads the current bundle from Hubcap to acquire the depot keys,
    persists them into depot_keys.db, and returns (keys_dict, app_token, latest_manifests_dict).
    """
    keys: Dict[str, str] = {}
    token: Optional[str] = None
    latest_manifests: Dict[str, str] = {}

    if not appid or appid in ("0", "unknown"):
        return keys, token, latest_manifests

    # 1. Check local DepotKeyManager first for keys & token
    try:
        from managers.depot_key_manager import DepotKeyManager
        dkm = DepotKeyManager()
        cached_keys = dkm.get_depot_keys(appid) or {}
        cached_token = dkm.get_app_token(appid)
        if cached_keys and (depot_id is None or str(depot_id) in cached_keys):
            logger.info(tr('[ManifestResolver] Found cached depot keys for AppID {0} in depot_keys.db').format(appid))
            keys = dict(cached_keys)
            token = cached_token
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Cache query failed: {0}').format(e))

    # 2. Check cached_luas directory for latest manifests (and keys/token if needed)
    try:
        from utils.helpers import get_base_path
        from core.tasks.process_zip_task import ProcessZipTask
        cached_lua_path = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
        if cached_lua_path.exists():
            content = cached_lua_path.read_text(encoding="utf-8", errors="ignore")
            tmp_game_data: Dict[str, Any] = {}
            ProcessZipTask._parse_lua(content, tmp_game_data)
            depots_map = tmp_game_data.get("depots", {})
            for d_id, d_info in depots_map.items():
                if isinstance(d_info, dict) and d_info.get("key"):
                    keys.setdefault(str(d_id), d_info["key"])
            if not token:
                token = ProcessZipTask._extract_app_token(content, appid)
            for d_id, m_id in tmp_game_data.get("manifests", {}).items():
                latest_manifests[str(d_id)] = str(m_id)
            if keys and (depot_id is None or str(depot_id) in keys) and latest_manifests:
                logger.info(tr('[ManifestResolver] Recovered depot keys and latest manifests for AppID {0} from cached_luas').format(appid))
                return keys, token, latest_manifests
    except Exception as e:
        logger.debug(tr('[ManifestResolver] Cached LUA parse failed: {0}').format(e))

    # If depot keys are already known locally, DO NOT spend an API token downloading the bundle
    if keys and (depot_id is None or str(depot_id) in keys):
        logger.info(tr('[ManifestResolver] Depot keys for AppID {0} already satisfied locally ({1} keys). Skipping Hubcap API download.').format(appid, len(keys)))
        return keys, token, latest_manifests

    # 3. Only if keys are missing locally, fetch current bundle from Hubcap via morrenus_api
    if not keys or (depot_id and str(depot_id) not in keys):
        try:
            from core import morrenus_api
            from core.tasks.process_zip_task import ProcessZipTask
            # Depot keys are branch-independent, but the "latest manifests" returned to
            # callers (e.g. the "Latest Live Build" import option) must be the ones for
            # the branch the user has selected for this game, not public.
            branch = morrenus_api.get_selected_branch(appid)
            logger.info(tr('[ManifestResolver] Requesting manifest bundle from Hubcap for AppID {0} (branch={1}) to acquire depot keys & live manifests...').format(appid, branch))
            zip_path, err = morrenus_api.download_manifest(appid, branch=branch)
            if zip_path and os.path.exists(zip_path):
                with zipfile.ZipFile(zip_path, "r") as zf:
                    lua_files = [f for f in zf.namelist() if f.endswith(".lua")]
                    if lua_files:
                        from utils.steam_manifest import tolerant_read_zip_member
                        lua_content = tolerant_read_zip_member(zf, lua_files[0], zip_path=zip_path).decode("utf-8", errors="ignore")
                        tmp_game_data = {}
                        ProcessZipTask._parse_lua(lua_content, tmp_game_data)
                        if not token:
                            token = ProcessZipTask._extract_app_token(lua_content, appid)
                        depots_map = tmp_game_data.get("depots", {})
                        for d_id, d_info in depots_map.items():
                            if isinstance(d_info, dict) and d_info.get("key"):
                                keys[str(d_id)] = d_info["key"]
                        for d_id, m_id in tmp_game_data.get("manifests", {}).items():
                            latest_manifests[str(d_id)] = str(m_id)

                        # Persist keys to depot_keys.db
                        if keys:
                            try:
                                from managers.depot_key_manager import DepotKeyManager
                                dkm = DepotKeyManager()
                                dkm.save_depot_keys(appid, keys)
                                if token:
                                    dkm.save_app_token(appid, token)
                                logger.info(tr('[ManifestResolver] Saved {0} depot key(s) to depot_keys.db for AppID {1}').format(len(keys), appid))
                            except Exception as _save_err:
                                logger.warning(tr('[ManifestResolver] Failed to save keys to db: {0}').format(_save_err))

                        # Archive LUA
                        try:
                            from utils.helpers import get_base_path
                            lua_dir = Path(get_base_path()) / "cached_luas"
                            lua_dir.mkdir(parents=True, exist_ok=True)
                            (lua_dir / f"{appid}.lua").write_text(lua_content, encoding="utf-8")
                        except Exception:
                            pass

                    # Also grab all latest manifest IDs inside the bundle
                    for name in zf.namelist():
                        if name.endswith(".manifest"):
                            base = os.path.basename(name).replace(".manifest", "")
                            parts = base.split("_")
                            if len(parts) == 2:
                                latest_manifests[parts[0]] = parts[1]

                logger.info(tr('[ManifestResolver] Successfully acquired {0} depot keys and {1} latest manifests for AppID {2}').format(len(keys), len(latest_manifests), appid))
            else:
                logger.warning(tr('[ManifestResolver] Hubcap download_manifest failed for AppID {0}: {1}').format(appid, err))
        except Exception as e:
            logger.error(tr('[ManifestResolver] Failed to fetch companion bundle from Hubcap: {0}').format(e))

    return keys, token, latest_manifests


_RACE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="LiveMetaRace")


def race_live_metadata(
    appid: str,
    access_token: Optional[str] = None,
    timeout: float = 3.0,
    on_pics_verified: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Races Steam PICS, SteamCMD REST API, Hubcap, and local SteamDB cache in parallel.
    First responder to provide live buildid / title / manifests wins for fast subsecond UI,
    while Steam PICS is never killed and continues in the background to verify and reconcile
    ground truth against potentially stale SteamCMD data.
    """
    results: Dict[str, Any] = {
        "live_buildid": "",
        "game_name": "",
        "live_manifests": {},
        "winner": None,
        "verified_by_pics": False,
    }
    if not appid or str(appid) in ("0", "unknown"):
        return results

    aid_str = str(appid).strip()

    def _worker_steamdb_cache():
        try:
            from core.steamdb_scraper import SteamDBBuildsCache
            cache = SteamDBBuildsCache()
            aid_int = int(aid_str) if aid_str.isdigit() else 0
            if aid_int > 0:
                cached_builds = cache.get_builds(aid_int) or []
                if cached_builds:
                    latest = cached_builds[0]
                    mfs = {}
                    for did, dinfo in (latest.get("depots") or {}).items():
                        if isinstance(dinfo, dict) and dinfo.get("manifest_id"):
                            mfs[str(did)] = str(dinfo["manifest_id"])
                    return {
                        "live_buildid": str(latest.get("buildid") or "").strip(),
                        "game_name": "",
                        "live_manifests": mfs,
                    }
        except Exception as e:
            logger.debug(tr('[ParallelRace] SteamDB cache error for App {0}: {1}').format(aid_str, e))
        return {}

    def _worker_steam_pics():
        try:
            from core.steam_api import get_depot_info_from_api
            pics = get_depot_info_from_api(aid_str, access_token=access_token)
            if pics:
                mfs = {}
                for did, dinfo in pics.get("depots", {}).items():
                    if isinstance(dinfo, dict):
                        manifests = dinfo.get("manifests", {})
                        if isinstance(manifests, dict) and "public" in manifests:
                            pub = manifests["public"]
                            gid = pub.get("gid") if isinstance(pub, dict) else str(pub)
                            if gid:
                                mfs[str(did)] = str(gid)
                return {
                    "live_buildid": str(pics.get("buildid") or "").strip(),
                    "game_name": pics.get("name") or "",
                    "live_manifests": mfs,
                }
        except Exception as e:
            logger.debug(tr('[ParallelRace] Steam PICS error for App {0}: {1}').format(aid_str, e))
        return {}

    def _worker_steamcmd():
        try:
            import requests
            r = requests.get(f"https://api.steamcmd.net/v1/info/{aid_str}", timeout=2.5)
            if r.status_code == 200:
                data = r.json().get("data", {}).get(aid_str, {})
                c_name = data.get("common", {}).get("name", "")
                depots = data.get("depots", {})
                b_public = depots.get("branches", {}).get("public", {})
                b_id = str(b_public.get("buildid", "")).strip()
                mfs = {}
                for did, dinfo in depots.items():
                    if isinstance(dinfo, dict) and "manifests" in dinfo:
                        pub = dinfo["manifests"].get("public")
                        gid = pub.get("gid") if isinstance(pub, dict) else str(pub)
                        if gid:
                            mfs[str(did)] = str(gid)
                return {
                    "live_buildid": b_id,
                    "game_name": c_name,
                    "live_manifests": mfs,
                }
        except Exception as e:
            logger.debug(tr('[ParallelRace] SteamCMD error for App {0}: {1}').format(aid_str, e))
        return {}

    def _worker_hubcap():
        try:
            from core import morrenus_api
            contents = morrenus_api.get_manifest_contents(aid_str)
            if isinstance(contents, dict):
                m_map = contents.get("manifest_map", {})
                return {
                    "live_buildid": "",
                    "game_name": "",
                    "live_manifests": {str(k): str(v) for k, v in m_map.items()},
                }
        except Exception as e:
            logger.debug(tr('[ParallelRace] Hubcap error for App {0}: {1}').format(aid_str, e))
        return {}

    f_sdb = _RACE_EXECUTOR.submit(_worker_steamdb_cache)
    f_pics = _RACE_EXECUTOR.submit(_worker_steam_pics)
    f_cmd = _RACE_EXECUTOR.submit(_worker_steamcmd)
    f_hub = _RACE_EXECUTOR.submit(_worker_hubcap)
    future_map = {f_sdb: "SteamDB Cache", f_pics: "Steam PICS", f_cmd: "SteamCMD", f_hub: "Hubcap"}

    try:
        for fut in concurrent.futures.as_completed(future_map.keys(), timeout=timeout):
            src = future_map[fut]
            try:
                res = fut.result()
                if res:
                    if res.get("live_buildid") and not results["live_buildid"]:
                        results["live_buildid"] = res["live_buildid"]
                        results["winner"] = src
                        logger.info(tr('[ParallelRace] {0} won the race for App {1} (Live Build: {2})').format(src, aid_str, results['live_buildid']))
                    if res.get("game_name") and (not results["game_name"] or results["game_name"].startswith("App ")):
                        results["game_name"] = res["game_name"]
                    if res.get("live_manifests"):
                        results["live_manifests"].update(res["live_manifests"])
                    if results["live_buildid"] and results["game_name"] and not results["game_name"].startswith("App "):
                        break
            except Exception as ex:
                logger.debug(tr('[ParallelRace] {0} exception: {1}').format(src, ex))
    except concurrent.futures.TimeoutError:
        logger.debug(tr('[ParallelRace] Race completed via timeout barrier for App {0}').format(aid_str))

    # If Steam PICS did not win the initial race, keep checking it in the background
    # to reconcile whether SteamCMD provided stale info
    if results.get("winner") != "Steam PICS":
        def _on_pics_completed(fut):
            try:
                pics_res = fut.result()
                if pics_res and pics_res.get("live_buildid"):
                    pics_bid = str(pics_res["live_buildid"]).strip()
                    old_bid = str(results.get("live_buildid") or "").strip()
                    if pics_bid and pics_bid != old_bid:
                        logger.warning(
                            tr('[ParallelRace] Steam PICS ground truth corrected stale {0} for App {1}: {2} -> {3}').format(results.get('winner', 'data'), aid_str, old_bid, pics_bid)
                        )
                        results["live_buildid"] = pics_bid
                        if pics_res.get("game_name"):
                            results["game_name"] = pics_res["game_name"]
                        if pics_res.get("live_manifests"):
                            results["live_manifests"].update(pics_res["live_manifests"])
                        results["winner"] = "Steam PICS (ground truth)"
                    else:
                        logger.info(
                            tr('[ParallelRace] Steam PICS confirmed {0} data (Build {1}) as ground truth for App {2}').format(results.get('winner'), pics_bid, aid_str)
                        )
                    results["verified_by_pics"] = True
                    if on_pics_verified:
                        try:
                            on_pics_verified(pics_res)
                        except Exception as _cb_err:
                            logger.debug(tr('[ParallelRace] on_pics_verified callback error: {0}').format(_cb_err))
            except Exception as _p_err:
                logger.debug(tr('[ParallelRace] Background Steam PICS truth check error for App {0}: {1}').format(aid_str, _p_err))

        f_pics.add_done_callback(_on_pics_completed)
    else:
        results["verified_by_pics"] = True

    return results


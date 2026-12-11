from utils.i18n import tr
import logging
import requests
import json
import os
import tempfile
import re
import time
import socket
import select
import threading
import queue
from typing import Optional, Dict, List, Tuple, Callable

from utils.image_fetcher import ImageFetcher
from managers.db_manager import DatabaseManager

logger = logging.getLogger(__name__)

try:
    import gevent.timeout
    GeventTimeout = gevent.timeout.Timeout
except Exception:
    GeventTimeout = ()

# Exponential backoff config for batched requests
BACKOFF_BASE = 1.0
BACKOFF_MAX = 30.0
BACKOFF_MULTIPLIER = 2.0
_batched_consecutive_failures = 0
_batched_failure_lock = threading.Lock()

try:
    from steam.client import SteamClient
    # Upstream steam-py bug workaround: Cryptodome raises ValueError on truncated/unpadded packets,
    # but cm.py _recv_messages only catches RuntimeError. Wrap ValueError into RuntimeError
    # so gevent greenlets disconnect cleanly on network drops without dumping raw tracebacks.
    try:
        import steam.core.crypto as steam_crypto
        _orig_sym_decrypt_hmac = steam_crypto.symmetric_decrypt_HMAC

        def _safe_symmetric_decrypt_HMAC(cyphertext, key, hmac_secret):
            try:
                return _orig_sym_decrypt_hmac(cyphertext, key, hmac_secret)
            except ValueError as val_err:
                raise RuntimeError(f"Unable to decrypt message (truncated block): {val_err}") from val_err

        steam_crypto.symmetric_decrypt_HMAC = _safe_symmetric_decrypt_HMAC
    except Exception:
        pass

    # TCP connection timeout patch: steam-py's TCPConnection._connect uses an un-timed socket.connect(),
    # causing gevent to block indefinitely (up to 127s) if a CM IP drops SYN packets or is dead.
    # We apply a 4.0s connect timeout so unresponsive CM servers fail fast and allow CMClient to try the next server.
    try:
        import steam.core.connection as steam_conn
        _orig_tcp_connect = steam_conn.TCPConnection._connect

        def _safe_tcp_connect(self, server_addr):
            self.socket.settimeout(4.0)
            try:
                _orig_tcp_connect(self, server_addr)
            finally:
                try:
                    self.socket.settimeout(None)
                except Exception:
                    pass

        steam_conn.TCPConnection._connect = _safe_tcp_connect
    except Exception as tcp_patch_err:
        logger.debug(tr('Could not patch TCPConnection._connect: {0}').format(tcp_patch_err))
except ImportError:
    SteamClient = None
    logger.warning(
        tr('`steam[client]` package not found. Skipping steam.client fetch method.')
    )


class _SteamClientWorker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="SteamClientWorker")
        self.q = queue.Queue()
        self.client = None
        self._started_evt = threading.Event()

    def _is_alive(self) -> bool:
        """Checks whether the client is connected and the underlying socket has not been closed remotely."""
        if not self.client or not getattr(self.client, "connected", False) or not getattr(self.client, "logged_on", False):
            return False
        conn = getattr(self.client, "connection", None)
        sock = getattr(conn, "socket", None)
        if sock is None:
            return False
        try:
            r, _, _ = select.select([sock], [], [], 0)
            if r:
                peek = sock.recv(1, socket.MSG_PEEK)
                if not peek:
                    return False
        except Exception:
            return False
        return True

    def _setup_client(self):
        """Initializes a fresh SteamClient and attaches immediate abort on disconnect."""
        if self.client:
            try:
                self.client.disconnect()
            except Exception:
                pass
        self.client = SteamClient()

        def _on_disconnect(*args):
            # Abort any waiting EventEmitter listeners immediately so wait_event does not hang
            callbacks = getattr(self.client, "_EventEmitter__callbacks", {})
            for ev in list(callbacks.keys()):
                for listener in list(callbacks[ev].keys()):
                    if hasattr(listener, "set_exception"):
                        try:
                            listener.set_exception(ConnectionError("Steam connection closed"))
                        except Exception:
                            pass

        self.client.on("disconnected", _on_disconnect)

    def _connect_and_login(self, max_retries: int = 2, timeout: int = 8) -> bool:
        """Connects and anonymously logs into Valve CM servers."""
        self._setup_client()
        try:
            connected = self.client.connect(retry=max_retries)
            if connected and getattr(self.client, "connected", False):
                self.client.anonymous_login()
                login_ok = self.client.wait_event("logged_on", timeout=timeout)
                if login_ok is not None:
                    logger.debug(tr("SteamClientWorker connected & logged on anonymously."))
                    return True
                else:
                    logger.warning(tr('SteamClientWorker: timed out waiting for logged_on'))
            else:
                logger.warning(tr('SteamClientWorker: failed to connect to Valve CM servers.'))
        except Exception as e:
            logger.error(tr('SteamClientWorker connect error: {0}').format(e))
        return False

    def run(self):
        if not SteamClient:
            self._started_evt.set()
            return
        try:
            logger.debug(tr("SteamClientWorker starting & initializing SteamClient..."))
            self._connect_and_login(max_retries=3, timeout=10)
        finally:
            self._started_evt.set()

        while True:
            item = self.q.get()
            if item is None:
                break
            func_name, args, kwargs, reply_q = item
            try:
                if not self._is_alive():
                    logger.info(tr("SteamClientWorker: connection closed or idle, reconnecting..."))
                    if not self._connect_and_login(max_retries=2, timeout=8):
                        reply_q.put((False, ConnectionError("SteamClient reconnect failed; skipping query")))
                        continue

                # Run query with automatic single retry on mid-query disconnect
                try:
                    res = getattr(self.client, func_name)(*args, **kwargs)
                except (Exception, GeventTimeout) as call_err:
                    if not self._is_alive():
                        logger.warning(
                            tr('SteamClientWorker disconnected during {0} ({1}), reconnecting to retry...').format(func_name, call_err)
                        )
                        if self._connect_and_login(max_retries=2, timeout=8):
                            logger.info(tr('SteamClientWorker reconnected, retrying {0}...').format(func_name))
                            res = getattr(self.client, func_name)(*args, **kwargs)
                        else:
                            raise call_err
                    else:
                        raise call_err

                reply_q.put((True, res))
            except (Exception, GeventTimeout) as e:
                logger.error(tr('SteamClientWorker task error ({0}): {1}').format(func_name, e))
                reply_q.put((False, e))
            finally:
                self.q.task_done()

    def execute(self, func_name, *args, timeout=15, **kwargs):
        # Wait up to 10s for initial worker thread readiness
        if not self._started_evt.wait(timeout=10):
            raise TimeoutError("SteamClientWorker startup timed out")
        if not self.is_alive():
            raise ConnectionError("SteamClientWorker thread is dead")

        reply_q = queue.Queue()
        self.q.put((func_name, args, kwargs, reply_q))
        try:
            ok, res = reply_q.get(timeout=timeout)
            if not ok:
                raise res
            return res
        except queue.Empty:
            raise TimeoutError(f"SteamClientWorker query '{func_name}' timed out after {timeout}s")


_steam_worker_instance = None
_steam_worker_lock = threading.Lock()


def get_steam_worker() -> _SteamClientWorker:
    global _steam_worker_instance
    with _steam_worker_lock:
        if _steam_worker_instance is None or not _steam_worker_instance.is_alive():
            _steam_worker_instance = _SteamClientWorker()
            _steam_worker_instance.start()
        return _steam_worker_instance


def get_shared_client():
    worker = get_steam_worker()
    return worker.client


def disconnect_shared_client():
    """Intentionally a no-op.

    The shared anonymous Steam client is kept alive between jobs: tearing it
    down would force a reconnect (slow) on the next check, and issuing a
    disconnect through the worker's command queue can race its own reconnect
    logic. Kept as a named hook so call sites remain explicit.
    """
    return


CACHE_DIR = os.path.join(tempfile.gettempdir(), "mistwalker_api_cache")
CACHE_EXPIRATION_SECONDS = 86400


import concurrent.futures

def fetch_steamcmd_info(app_id: str, include_header: bool = True) -> dict:
    """
    Fetch app metadata directly from SteamCMD REST API (https://api.steamcmd.net/v1/info/:id).
    Fast, stateless HTTP request with no socket or gevent overhead.
    Returns standard app info dict or {} on failure.
    """
    appid_str = str(app_id)
    url = f"https://api.steamcmd.net/v1/info/{appid_str}"
    max_retries = 2
    for attempt in range(max_retries):
        try:
            res = requests.get(url, timeout=5)
            if res.status_code == 200:
                payload = res.json()
                if payload.get("status") == "success":
                    app_data = payload.get("data", {}).get(appid_str, {})
                    if app_data and isinstance(app_data, dict):
                        depots_raw = app_data.get("depots", {}) if isinstance(app_data.get("depots"), dict) else {}
                        branches_raw = depots_raw.get("branches", {}) if isinstance(depots_raw.get("branches"), dict) else {}

                        depot_info = {}
                        for depot_id, depot_data in depots_raw.items():
                            if not str(depot_id).isdigit() or not isinstance(depot_data, dict):
                                continue
                            config = depot_data.get("config", {})
                            manifests = depot_data.get("manifests", {})
                            manifest_public = manifests.get("public", {})
                            manifest_id = (
                                manifest_public.get("gid")
                                if isinstance(manifest_public, dict)
                                else manifest_public
                            )
                            depot_size = None
                            if isinstance(manifest_public, dict) and (manifest_public.get("size") or manifest_public.get("download")):
                                depot_size = manifest_public.get("size") or manifest_public.get("download")
                            elif depot_data.get("maxsize"):
                                depot_size = depot_data["maxsize"]

                            dlc_appid = depot_data.get("dlcappid")
                            depot_info[str(depot_id)] = {
                                "name": depot_data.get("name"),
                                "oslist": config.get("oslist"),
                                "osarch": config.get("osarch") or depot_data.get("osarch"),
                                "language": config.get("language"),
                                "steamdeck": config.get("steamdeck") == "1",
                                "size": depot_size,
                                "manifest_id": manifest_id,
                                "manifests": depot_data.get("manifests"),
                                "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                                "is_dlc": bool(dlc_appid),
                            }

                        public_branch = branches_raw.get("public", {})
                        build_id = public_branch.get("buildid") if isinstance(public_branch, dict) else None
                        time_updated = public_branch.get("timeupdated") if isinstance(public_branch, dict) else None
                        app_name = app_data.get("common", {}).get("name")
                        installdir = app_data.get("config", {}).get("installdir")
                        header_url = None
                        if include_header and appid_str.isdigit():
                            try:
                                header_url = ImageFetcher.get_header_image_url(int(appid_str))
                            except Exception:
                                header_url = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid_str}/header.jpg"

                        has_depots_in_dlc = depots_raw.get("hasdepotsindlc") in (1, "1", True)
                        listofdlc = (
                            app_data.get("extended", {}).get("listofdlc")
                            or app_data.get("common", {}).get("listofdlc")
                            or app_data.get("listofdlc")
                        )

                        return {
                            "appid": appid_str,
                            "depots": depot_info,
                            "branches": branches_raw,
                            "installdir": installdir,
                            "header_url": header_url,
                            "buildid": build_id,
                            "timeupdated": time_updated,
                            "name": app_name,
                            "type": app_data.get("common", {}).get("type"),
                            "parent": app_data.get("common", {}).get("parent"),
                            "releasestate": app_data.get("common", {}).get("releasestate", "released"),
                            "hasdepotsindlc": has_depots_in_dlc,
                            "listofdlc": listofdlc,
                        }
            else:
                logger.debug(tr('SteamCMD API returned HTTP {0} for AppID {1} (attempt {2}/{3})').format(res.status_code, appid_str, attempt + 1, max_retries))
        except Exception as e:
            logger.debug(tr('SteamCMD API request attempt {0}/{1} failed for AppID {2}: {3}').format(attempt + 1, max_retries, appid_str, e))

        if attempt < max_retries - 1:
            time.sleep(0.3)

    return {}


def batched_fetch_steamcmd_info(
    app_ids: List[str],
    max_workers: int = 50,
    on_progress: Optional[Callable[[int, int], None]] = None,
    include_header: bool = True,
) -> Dict[str, dict]:
    """
    Fetch app info for multiple AppIDs concurrently using SteamCMD REST API.
    Calls on_progress(completed, total) as each request finishes for real-time UI counters.
    Returns Dict[appid_str, app_info_dict].
    Benchmarked optimal: 50 workers / 3s timeout → ~30 apps/s, max latency ~1.5s.
    """
    if not app_ids:
        return {}

    results = {}
    total = len(app_ids)
    completed = 0
    lock = threading.Lock()

    def _worker(appid_str):
        return appid_str, fetch_steamcmd_info(appid_str, include_header=include_header)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, total)) as executor:
        futures = [executor.submit(_worker, str(aid)) for aid in app_ids]
        for future in concurrent.futures.as_completed(futures):
            try:
                aid, data = future.result()
                with lock:
                    completed += 1
                    if data and (data.get("depots") or data.get("name")):
                        results[aid] = data
                    if on_progress:
                        try:
                            on_progress(completed, total)
                        except Exception:
                            pass
            except Exception as e:
                logger.debug(tr('Error in batched SteamCMD worker: {0}').format(e))

    logger.info(tr('SteamCMD REST API fetched info for {0}/{1} AppIDs').format(len(results), total))
    return results


class _StoreUnreachable(Exception):
    """The Store could not be asked (offline, proxy, 5xx, rate limit): no verdict."""


def _store_release_state(appid: str) -> Tuple[Optional[str], str]:
    """(state, name) from the Store: "prerelease" if coming soon, "released" if out,
    None if the Store answered but does not know the app.

    Raises _StoreUnreachable when the Store could not be asked at all, so callers
    never mistake "offline" for "not on Steam".
    """
    try:
        resp = requests.get(
            f"https://store.steampowered.com/api/appdetails?appids={appid}",
            timeout=5,
            headers={"User-Agent": "Mozilla/5.0"},
        )
    except Exception as e:
        raise _StoreUnreachable(str(e)) from e
    if resp.status_code != 200:
        raise _StoreUnreachable(f"HTTP {resp.status_code}")
    try:
        node = (resp.json() or {}).get(str(appid)) or {}
    except ValueError as e:
        raise _StoreUnreachable("bad JSON") from e
    if not node.get("success"):
        return None, ""
    data = node.get("data") or {}
    coming = (data.get("release_date") or {}).get("coming_soon")
    state = "prerelease" if coming else "released"
    return state, str(data.get("name") or "")


def resolve_dlc_release_states(dlc_ids, store_limit: int = 25) -> Dict[str, Tuple[str, str]]:
    """Verify release state for DLC app ids: ``{id: (state, source)}``.

    PICS (via steamcmd info) first; for apps PICS cannot return, the Store's
    coming_soon flag; otherwise "unpublished" (listed by the game but not on
    Steam). Blocking network calls: run off the UI thread.
    """
    ids = [str(d) for d in dlc_ids if str(d).isdigit()]
    if not ids:
        return {}
    results = batched_fetch_steamcmd_info(ids, include_header=False) or {}
    # PICS only counts as having answered if it returned at least one app; an
    # empty result is "unreachable", not "none of these exist".
    pics_answered = any((v or {}).get("name") for v in results.values())
    out: Dict[str, Tuple[str, str]] = {}
    store_calls = 0
    for did in ids:
        info = results.get(did) or {}
        if info.get("name"):
            out[did] = (str(info.get("releasestate") or "released").lower(), "pics")
            continue
        if store_calls >= store_limit:
            continue  # left unverified; checked again next time (keeps the Store API happy)
        store_calls += 1
        try:
            state, _ = _store_release_state(did)
        except _StoreUnreachable:
            if pics_answered:
                out[did] = ("unpublished", "none")  # PICS is up and does not have it
            # else: nothing reachable -> no verdict, stays unverified
            continue
        out[did] = (state or "unpublished", "store" if state else "none")
    return out


def expand_dlc_depots(app_info: dict, max_workers: int = 50) -> dict:
    """
    Enriches and expands DLC depots for the given app_info:
    1. For apps using `hasdepotsindlc: 1`, fetches child DLC AppIDs and merges their depots into `app_info["depots"]`.
    2. For apps with inline DLC depots (having `dlcappid`), resolves DLC names and labels them as `[DLC <dlcappid>] <DLC Name>`.
    """
    if not app_info or not isinstance(app_info, dict):
        return app_info

    if app_info.get("dlcs_expanded"):
        return app_info

    has_depots_in_dlc = app_info.get("hasdepotsindlc") in (1, "1", True)
    listofdlc = app_info.get("listofdlc")
    base_depots = app_info.setdefault("depots", {})

    # Extract DLC AppIDs from both listofdlc and child depot dlcappid attributes
    dlc_ids = set()
    if listofdlc:
        if isinstance(listofdlc, str):
            dlc_ids.update(x.strip() for x in listofdlc.split(",") if x.strip().isdigit())
        elif isinstance(listofdlc, list):
            dlc_ids.update(str(x) for x in listofdlc if str(x).isdigit())
        elif isinstance(listofdlc, int):
            dlc_ids.add(str(listofdlc))

    for d_id, d_info in base_depots.items():
        if isinstance(d_info, dict):
            d_appid = d_info.get("dlcappid")
            if d_appid and str(d_appid).isdigit():
                dlc_ids.add(str(d_appid))

    if not dlc_ids:
        app_info["dlcs_expanded"] = True
        return app_info

    logger.info(
        tr('[SteamAPI] App {0}: Resolving {1} child DLC(s) for depot enrichment...').format(app_info.get('appid') or app_info.get('name'), len(dlc_ids))
    )

    dlc_results = batched_fetch_steamcmd_info(list(dlc_ids), max_workers=max_workers, include_header=False)

    # PICS is authoritative for release state. Steam lists upcoming DLC in
    # listofdlc before publishing it, and PICS returns nothing for those apps;
    # they must never default to "released".
    pics_ok = {did for did in dlc_ids if (dlc_results.get(did) or {}).get("name")}
    for did in dlc_ids:
        entry = dlc_results.setdefault(did, {})
        if did in pics_ok:
            entry["releasestate"] = str(entry.get("releasestate") or "released").lower()
            entry["release_src"] = "pics"
            continue
        try:
            store_state, store_name = _store_release_state(did)
        except _StoreUnreachable:
            if pics_ok:
                entry["releasestate"] = "unpublished"   # PICS answered, just not for this app
                entry["release_src"] = "none"
            # else: offline -> leave unverified (re-checked later), never "unpublished"
            continue
        if store_name and not entry.get("name"):
            entry["name"] = store_name
        entry["releasestate"] = store_state or "unpublished"
        entry["release_src"] = "store" if store_state else "none"

    added_count = 0
    enriched_count = 0

    for dlc_id_str, dlc_data in dlc_results.items():
        if not isinstance(dlc_data, dict):
            continue
        dlc_name = dlc_data.get("name")
        dlc_rel = dlc_data.get("releasestate", "released")
        dlc_src = dlc_data.get("release_src")

        # 1. Enrich existing base depots referencing this DLC
        for d_id, d_info in base_depots.items():
            if not isinstance(d_info, dict):
                continue
            if str(d_info.get("dlcappid") or "") == str(dlc_id_str):
                d_info["is_dlc"] = True
                d_info["dlcappid"] = str(dlc_id_str)
                d_info["releasestate"] = dlc_rel
                d_info["release_src"] = dlc_src
                curr_name = d_info.get("name")
                if not curr_name or re.match(r"^Depot \d+$", str(curr_name), re.IGNORECASE):
                    if dlc_name:
                        d_info["name"] = f"[DLC {dlc_id_str}] {dlc_name}"
                    else:
                        d_info["name"] = f"DLC {dlc_id_str}"
                    enriched_count += 1
                if not d_info.get("oslist") and dlc_data.get("oslist"):
                    d_info["oslist"] = dlc_data.get("oslist")

        # 2. If hasdepotsindlc=1, merge child depots defined within the DLC app
        if has_depots_in_dlc:
            dlc_depots = dlc_data.get("depots", {})
            if isinstance(dlc_depots, dict):
                for d_id, d_info in dlc_depots.items():
                    d_id_str = str(d_id)
                    if not d_id_str.isdigit() or not isinstance(d_info, dict):
                        continue

                    merged_info = dict(d_info)
                    merged_info["is_dlc"] = True
                    merged_info["dlcappid"] = dlc_id_str
                    merged_info["releasestate"] = dlc_rel
                    merged_info["release_src"] = dlc_src
                    if not merged_info.get("name") and dlc_name:
                        merged_info["name"] = f"[DLC {dlc_id_str}] {dlc_name}"

                    if d_id_str not in base_depots:
                        merged_info["from_dlc_app"] = dlc_id_str
                        base_depots[d_id_str] = merged_info
                        added_count += 1
                    else:
                        for k, v in merged_info.items():
                            if v is not None and (base_depots[d_id_str].get(k) is None or base_depots[d_id_str].get(k) == ""):
                                base_depots[d_id_str][k] = v

    logger.info(
        tr('[SteamAPI] Expanded/Enriched {0} added, {1} named DLC depot(s) from {2} DLC(s). Total depots now: {3}').format(added_count, enriched_count, len(dlc_results), len(base_depots))
    )
    app_info["dlcs_expanded"] = True

    # Persist resolved depot enrichments into SQLite for instant local cache hits
    try:
        app_id_val = str(app_info.get("appid") or "")
        if app_id_val and app_id_val not in ("0", "N/A", "unknown"):
            from managers.db_manager import DatabaseManager
            db = DatabaseManager()
            enrichments_to_save = {}

            def _fmt_sz(b):
                try:
                    val = float(b)
                    for unit in ["B", "KB", "MB", "GB", "TB"]:
                        if val < 1024.0:
                            return f"{val:.2f} {unit}"
                        val /= 1024.0
                    return f"{val:.2f} PB"
                except Exception:
                    return ""

            for did, dinfo in base_depots.items():
                if isinstance(dinfo, dict) and dinfo.get("name"):
                    raw_sz = dinfo.get("size")
                    enrichments_to_save[str(did)] = {
                        "depot_id": str(did),
                        "name": dinfo.get("name"),
                        "oslist": dinfo.get("oslist"),
                        "osarch": dinfo.get("osarch"),
                        "size_str": _fmt_sz(raw_sz) if raw_sz and str(raw_sz).isdigit() else "",
                        "size_bytes": int(raw_sz) if raw_sz and str(raw_sz).isdigit() else 0,
                        "is_dlc": bool(dinfo.get("is_dlc")),
                        "dlcappid": dinfo.get("dlcappid"),
                        "releasestate": dinfo.get("releasestate", "released"),
                        "release_src": dinfo.get("release_src"),
                    }

            # Also persist child DLC metadata for depotless or unreleased DLCs
            for dlc_id_str, dlc_data in dlc_results.items():
                if str(dlc_id_str) not in enrichments_to_save and isinstance(dlc_data, dict):
                    enrichments_to_save[str(dlc_id_str)] = {
                        "depot_id": str(dlc_id_str),
                        "name": dlc_data.get("name") or f"DLC {dlc_id_str}",
                        "oslist": dlc_data.get("oslist"),
                        "osarch": dlc_data.get("osarch"),
                        "size_str": "0 B",
                        "size_bytes": 0,
                        "is_dlc": True,
                        "dlcappid": str(dlc_id_str),
                        "releasestate": dlc_data.get("releasestate", "released"),
                        "release_src": dlc_data.get("release_src"),
                    }

            if enrichments_to_save:
                db.save_depot_enrichments(app_id_val, enrichments_to_save)
    except Exception as e:
        logger.debug(tr('[SteamAPI] Failed to cache depot enrichments in expand_dlc_depots: {0}').format(e))

    return app_info


def get_depot_info_from_api(app_id, access_token=None, force_refresh=False):
    # 1. Try to get complete info from DB first (unless force_refresh is requested)
    db = DatabaseManager()
    db_data = db.get_app_info(app_id) if not force_refresh else None

    has_valid_name = False
    if db_data and db_data.get("name"):
        current_name = db_data["name"]
        is_generic = re.match(
            r"^App[ _]?" + str(app_id) + r"$", current_name, re.IGNORECASE
        )
        if not is_generic:
            has_valid_name = True

    has_manifest_gids = False
    if db_data and db_data.get("depots"):
        for d in db_data["depots"].values():
            if isinstance(d, dict) and (d.get("manifest_id") or d.get("manifests")):
                has_manifest_gids = True
                break

    if db_data and db_data.get("depots") and has_valid_name and has_manifest_gids:
        if db_data.get("hasdepotsindlc") and not db_data.get("dlcs_expanded"):
            db_data = expand_dlc_depots(db_data)
            db.upsert_app_info(app_id, db_data)
        logger.info(tr('Loaded AppID {0} from database.').format(app_id))
        return db_data

    if db_data and not has_valid_name:
        logger.info(
            tr('Cached data for AppID {0} has generic/missing name. Forcing API refresh.').format(app_id)
        )

    # 2. Fetch remote app info according to update_check_api_provider setting
    from utils.settings import get_settings
    settings = get_settings()
    update_provider = settings.value("update_check_api_provider", "auto", type=str)

    final_data = None
    if update_provider == "steamcmd":
        # SteamCMD primary
        logger.debug(tr('Fetching app info for AppID {0} using SteamCMD REST API...').format(app_id))
        steamcmd_data = fetch_steamcmd_info(app_id)
        if steamcmd_data and steamcmd_data.get("depots"):
            final_data = steamcmd_data
        elif SteamClient:
            logger.debug(tr('SteamCMD returned no depots for AppID {0}; silently falling back to live Steam PICS...').format(app_id))
            try:
                steam_client_data = _fetch_with_steam_client(app_id, access_token)
                if steam_client_data and steam_client_data.get("depots"):
                    final_data = steam_client_data
            except Exception as e:
                logger.debug(tr('PICS fallback error for AppID {0}: {1}').format(app_id, e))
    else:
        # "auto" or "steampics": live Steam PICS primary
        if SteamClient:
            logger.debug(tr('Fetching app info for AppID {0} using live Steam PICS...').format(app_id))
            try:
                steam_client_data = _fetch_with_steam_client(app_id, access_token)
                if steam_client_data and steam_client_data.get("depots"):
                    final_data = steam_client_data
            except Exception as e:
                logger.debug(tr('PICS fetch error for AppID {0}: {1}').format(app_id, e))

        # Smooth and silent fallback to SteamCMD
        if not final_data:
            logger.debug(tr('Live Steam PICS returned no depots for AppID {0}; seamlessly falling back to SteamCMD REST API...').format(app_id))
            steamcmd_data = fetch_steamcmd_info(app_id)
            if steamcmd_data and steamcmd_data.get("depots"):
                final_data = steamcmd_data

    web_api_data = _fetch_with_web_api(app_id)
    if not final_data:
        logger.warning(
            tr('Steam PICS and SteamCMD failed for AppID {0}. Falling back to public Web API.').format(app_id)
        )
        final_data = web_api_data

    if web_api_data.get("header_url"):
        if final_data.get("header_url") != web_api_data.get("header_url"):
            final_data["header_url"] = web_api_data["header_url"]
    elif not final_data.get("header_url"):
        logger.warning(tr('Header URL not found in Web API or steam.client.'))

    if not final_data.get("name") and web_api_data.get("name"):
        logger.info(tr("Using Web API fallback for game name."))
        final_data["name"] = web_api_data["name"]

    if final_data:
        final_data = expand_dlc_depots(final_data)
        db.upsert_app_info(app_id, final_data)

    return final_data


def get_app_depots(app_id: str, access_token: str = None, force_refresh: bool = False) -> dict:
    """Fetch all depots for an app from Steam PICS / API."""
    data = get_depot_info_from_api(app_id, access_token=access_token, force_refresh=force_refresh)
    if isinstance(data, dict):
        return data.get("depots", {})
    return {}


def _fetch_with_steam_client(app_id, access_token=None):
    if not SteamClient:
        return {}
    try:
        try:
            int_app_id = int(app_id)
        except (ValueError, TypeError):
            logger.error(
                tr("Invalid AppID format: '{0}'. Cannot convert to integer.").format(app_id)
            )
            return {}

        # Build request list with token if provided (similar to mani.py)
        if access_token:
            # Convert token to int if it's a numeric string
            try:
                token_int = int(access_token)
                request_list = [{"appid": int_app_id, "access_token": token_int}]
                logger.debug(tr('Using access token for AppID {0}').format(app_id))
            except (ValueError, TypeError):
                # If token is not numeric, use as string
                request_list = [{"appid": int_app_id, "access_token": access_token}]
                logger.debug(tr('Using non-numeric access token for AppID {0}').format(app_id))
        else:
            request_list = [int_app_id]

        worker = get_steam_worker()
        result = worker.execute("get_product_info", apps=request_list, timeout=12, auto_access_tokens=False)
        # Only write the debug dump when DEBUG logging is explicitly enabled
        if logger.isEnabledFor(logging.DEBUG):
            debug_dump_path = os.path.join(
                tempfile.gettempdir(), f"mistwalker_steamclient_response_{int_app_id}.json"
            )
            try:
                with open(debug_dump_path, "w", encoding="utf-8") as f:
                    json.dump(result, f, indent=4, default=str)
                logger.debug(
                    tr('DEBUG: Raw steam.client response dumped to {0}').format(debug_dump_path)
                )
            except Exception as e:
                logger.error(tr('DEBUG: Failed to dump raw response: {0}').format(e), exc_info=True)
        try:
            cleaned_result = json.loads(json.dumps(result, default=str))
        except Exception as e:
            logger.error(tr("Failed to 'clean' the raw steam.client response: {0}").format(e))
            cleaned_result = {}
        app_data = cleaned_result.get("apps", {}).get(str(int_app_id), {})
        depot_info = {}
        installdir = None
        header_url = None
        build_id = None
        app_name = None
        open_branches = {}
        common_data = {}

        if app_data:
            common_data = app_data.get("common", {})
            app_name = common_data.get("name")

            installdir = app_data.get("config", {}).get("installdir")
            header_path_fragment = common_data.get("header_image", {}).get("english")
            if header_path_fragment:
                header_url = ImageFetcher.get_header_image_url(int_app_id)
                logger.debug(tr('Found header image URL: {0}').format(header_url))

            open_branches = {}
            branches_data = (
                app_data.get("depots", {}).get("branches", {})
                if isinstance(app_data.get("depots"), dict)
                else {}
            )
            if isinstance(branches_data, dict):
                for branch_name, branch_dict in branches_data.items():
                    if isinstance(branch_dict, dict) and branch_dict.get("pwdrequired") != "1":
                        open_branches[branch_name] = {
                            "buildid": branch_dict.get("buildid"),
                            "timeupdated": branch_dict.get("timeupdated"),
                            "description": branch_dict.get("description", ""),
                        }
            public_branch = (
                app_data.get("depots", {})
                .get("branches", {})
                .get("public", {})
            )
            build_id = public_branch.get("buildid")
            if build_id:
                logger.info(tr('Found public buildid: {0}').format(build_id))
            else:
                logger.warning(tr('Public buildid not found.'))

            depots_data = app_data.get("depots", {})
            for key, value in depots_data.items():
                if key.isdigit() and isinstance(value, dict):
                    depot_id = key
                    depot_name = value.get("name")
                    oslist = value.get("config", {}).get("oslist")

                    # Handle manifests dictionary
                    manifests_dict = value.get("manifests", {})
                    manifest_id = None
                    if isinstance(manifests_dict, dict):
                        public_manifest = manifests_dict.get("public")
                        if isinstance(public_manifest, dict):
                            manifest_id = public_manifest.get("gid")
                        elif isinstance(public_manifest, (str, int)):
                            manifest_id = str(public_manifest)

                    # Also store the raw manifests dictionary for branch resolution
                    raw_manifests = manifests_dict if isinstance(manifests_dict, dict) else {}

                    # Extract raw size directly from API or manifest entries
                    raw_size = value.get("maxsize")
                    if not raw_size and isinstance(public_manifest, dict):
                        raw_size = public_manifest.get("size") or public_manifest.get("download")
                    if not raw_size and isinstance(manifests_dict, dict):
                        for m_entry in manifests_dict.values():
                            if isinstance(m_entry, dict) and (m_entry.get("size") or m_entry.get("download")):
                                raw_size = m_entry.get("size") or m_entry.get("download")
                                break
                    logger.debug(
                        tr('Depot {0}: Found raw size from API: {1} (Type: {2})').format(depot_id, raw_size, type(raw_size))
                    )
                    logger.debug(
                        tr('Depot {0}: Found manifest_id: {1}').format(depot_id, manifest_id)
                    )

                    dlc_appid = value.get("dlcappid")
                    depot_info[depot_id] = {
                        "name": depot_name,
                        "oslist": oslist,
                        "osarch": (value.get("config", {}).get("osarch") if isinstance(value.get("config"), dict) else None) or value.get("osarch"),
                        "language": None,
                        "steamdeck": False,
                        "size": raw_size,
                        "manifest_id": manifest_id,
                        "manifests": raw_manifests,
                        "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                        "is_dlc": bool(dlc_appid),
                    }

        listofdlc = (
            app_data.get("extended", {}).get("listofdlc")
            or app_data.get("common", {}).get("listofdlc")
            or app_data.get("listofdlc")
        )

        # Whether this app has DLC depots.
        #
        # The Web API exposes an explicit `hasdepotsindlc` flag, but the
        # steam.client/PICS payload does NOT - its depots map only contains
        # baselanguages / workshopdepot / branches / privatebranches plus the
        # numeric depot ids. Reading the flag from there always yielded False,
        # so every game fetched over PICS was recorded as having no DLC, and
        # expand_dlc_depots() - which gates on this flag - silently did nothing.
        #
        # Verified on Two Point Museum (2185060): PICS returned 18 depots
        # carrying `dlcappid` and 47 entries in extended.listofdlc, yet the row
        # was stored with hasdepotsindlc=0, so its depots never expanded and
        # appeared missing in depot selection.
        #
        # Derive it from the depot data itself, which is the authoritative
        # signal on both transports, and fall back to the explicit flag.
        depots_with_dlc = any(
            isinstance(v, dict) and v.get("dlcappid")
            for k, v in app_data.get("depots", {}).items()
            if k.isdigit()
        )
        has_depots_in_dlc = (
            depots_with_dlc
            or bool(listofdlc)
            or app_data.get("depots", {}).get("hasdepotsindlc") in (1, "1", True)
            or app_data.get("hasdepotsindlc") in (1, "1", True)
        )

        # PICS returns `baselanguages`: a {"english": 2054971, ...} map naming
        # the depot that carries each language. It is the only authoritative
        # way to tell a language depot from real content, but it was read from
        # app_data and then dropped here, so downstream code had to guess from
        # size and name - which made ~730-byte language depots look like
        # content that Hubcap had "lost" (Dragon's Dogma 2, 2054970, reported 8
        # phantom missing depots that were all language files).
        baselanguages = {}
        _raw_langs = app_data.get("depots", {}).get("baselanguages")
        if isinstance(_raw_langs, dict):
            for lang_name, lang_depot in _raw_langs.items():
                try:
                    baselanguages[str(lang_name).lower()] = str(int(lang_depot))
                except (TypeError, ValueError):
                    continue

        api_data = {
            "appid": str(int_app_id),
            "name": app_name,
            "depots": depot_info,
            "installdir": installdir,
            "header_url": header_url,
            "buildid": build_id,
            "branches": open_branches,
            "type": common_data.get("type"),
            "parent": common_data.get("parent"),
            "releasestate": common_data.get("releasestate", "released"),
            "baselanguages": baselanguages,
            "hasdepotsindlc": has_depots_in_dlc,
            "listofdlc": listofdlc,
        }
        if api_data and (
            api_data.get("depots") or api_data.get("buildid") or api_data.get("name")
        ):
            logger.info(tr("steam.client fetch successful."))
            return api_data
        else:
            logger.warning(tr('steam.client fetch returned no meaningful data.'))
    except (TimeoutError, ConnectionError) as e:
        logger.warning(
            tr('Steam PICS fetch unavailable ({0}); falling back to alternative providers.').format(e)
        )
        return {}
    except BaseException as e:
        logger.error(
            tr('An unexpected error occurred in _fetch_with_steam_client: {0}').format(e),
            exc_info=True,
        )
        # Do not discard the shared client on query errors to prevent login-spamming
        pass
    logger.error(tr("steam.client fetch failed."))
    return {}


def find_branch_for_buildid(appid: str, buildid: str) -> Optional[str]:
    """
    Looks up live Steam PICS branch metadata for an appid and identifies which branch
    corresponds to the given buildid.
    Returns branch name (e.g. 'testingbranch', 'public') or None if not found/matched.
    """
    if not appid or not buildid:
        return None
    try:
        branches = get_app_branches(str(appid))
        if isinstance(branches, dict):
            for b_name, b_info in branches.items():
                if isinstance(b_info, dict) and str(b_info.get("buildid")) == str(buildid):
                    logger.info(tr("[SteamAPI] Steam PICS matched buildid {0} -> branch '{1}' for AppID {2}").format(buildid, b_name, appid))
                    return b_name
    except BaseException as e:
        logger.debug(tr('[SteamAPI] Failed to lookup branch for buildid {0}: {1}').format(buildid, e))
    return None


def _fetch_with_web_api(app_id):
    url = "https://store.steampowered.com/api/appdetails"
    params = {"appids": app_id}
    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        return _parse_web_api_response(app_id, data)
    except requests.exceptions.RequestException as e:
        logger.error(tr('Web API request failed for AppID {0}: {1}').format(app_id, e))
    return {}


def _parse_web_api_response(app_id, data):
    depot_info = {}
    installdir = None
    header_url = None
    app_name = None
    app_data_wrapper = data.get(str(app_id))
    if app_data_wrapper and app_data_wrapper.get("success"):
        app_data = app_data_wrapper.get("data", {})
        installdir = app_data.get("install_dir")
        header_url = app_data.get("header_image")
        app_name = app_data.get("name")
        depots = app_data.get("depots", {})
        for depot_id, depot_data in depots.items():
            if not isinstance(depot_data, dict):
                continue
            size_str = depot_data.get("max_size")
            logger.debug(tr('Depot {0} (Web API): Found raw size: {1}').format(depot_id, size_str))
            depot_info[depot_id] = {
                "name": depot_data.get("name"),
                "oslist": None,
                "language": None,
                "steamdeck": False,
                "size": size_str,
            }
    return {
        "depots": depot_info,
        "installdir": installdir,
        "header_url": header_url,
        "name": app_name,
    }


def batched_get_product_info(
    appid_list,
    access_tokens=None,
    batch_size=20,
    rate_limit_delay=0.3,
    is_cancelled=None,
    request_timeout=25,
    on_progress=None,
):
    if access_tokens is None:
        access_tokens = {}
    if not SteamClient:
        logger.warning(tr('SteamClient not available, cannot perform batched fetch'))
        return {}

    if not appid_list:
        logger.warning(tr('Empty appid_list provided to batched_get_product_info'))
        return {}

    logger.info(
        tr('Starting batched fetch for {0} appids (batch_size={1})').format(len(appid_list), batch_size)
    )

    # Split appids into batches
    batches = []
    for i in range(0, len(appid_list), batch_size):
        batch = appid_list[i : i + batch_size]
        batches.append(batch)

    logger.info(tr('Split into {0} batches').format(len(batches)))

    all_results = {}
    failed_appids = []
    processed_count = 0

    global _batched_consecutive_failures

    # Process each batch
    aborted = False
    for batch_idx, batch_appids in enumerate(batches):
        if is_cancelled and is_cancelled():
            logger.info(tr("Batched fetch cancelled before batch execution"))
            break

        # Convert appids to integers
        int_appids = []
        for appid in batch_appids:
            try:
                int_appids.append(int(appid))
            except (ValueError, TypeError):
                logger.error(tr("Invalid AppID: '{0}'").format(appid))
                failed_appids.append(appid)

        if not int_appids:
            continue

        # Build request list with access tokens if available
        request_list = []
        for appid in int_appids:
            appid_str = str(appid)
            token = access_tokens.get(appid_str)
            if token:
                try:
                    request_list.append({"appid": appid, "access_token": int(token)})
                except (ValueError, TypeError):
                    request_list.append(appid)
            else:
                request_list.append(appid)

        # Retry loop for fallback mechanism
        batch_success = False
        max_batch_retries = 2
        for attempt in range(max_batch_retries):
            try:
                worker = get_steam_worker()
                result = worker.execute("get_product_info", apps=request_list, timeout=request_timeout, auto_access_tokens=False)

                # Process results
                if result and isinstance(result, dict):
                    cleaned_result = json.loads(json.dumps(result, default=str))
                    apps_data = cleaned_result.get("apps", {})

                    for int_appid in int_appids:
                        appid_str = str(int_appid)
                        app_data = apps_data.get(appid_str, {})
                        build_id = None
                        app_name = None
                        time_updated = None

                        # Parse the app data
                        depot_info = {}
                        depots = {}
                        branches = {}
                        if app_data:
                            app_data.get("config", {}).get("installdir")
                            app_name = app_data.get("common", {}).get("name")
                            try:
                                public_branch = (
                                    app_data.get("depots", {})
                                    .get("branches", {})
                                    .get("public", {})
                                )
                                if isinstance(public_branch, dict):
                                    build_id = public_branch.get("buildid")
                                    time_updated = public_branch.get("timeupdated")
                            except AttributeError:
                                pass

                            depots = app_data.get("depots", {}) if isinstance(app_data.get("depots"), dict) else {}
                            branches = depots.get("branches", {}) if isinstance(depots.get("branches"), dict) else {}

                            for depot_id, depot_data in depots.items():
                                if not isinstance(depot_data, dict):
                                    continue
                                config = depot_data.get("config", {})
                                manifests = depot_data.get("manifests", {})
                                manifest_public = manifests.get("public", {})

                                manifest_id = (
                                    manifest_public.get("gid")
                                    if isinstance(manifest_public, dict)
                                    else manifest_public
                                )

                                dlc_appid = depot_data.get("dlcappid")
                                depot_info[depot_id] = {
                                    "name": depot_data.get("name"),
                                    "oslist": config.get("oslist"),
                                    "osarch": config.get("osarch") or depot_data.get("osarch"),
                                    "language": config.get("language"),
                                    "steamdeck": config.get("steamdeck") == "1",
                                    "size": None,
                                    "manifest_id": manifest_id,
                                    "manifests": depot_data.get("manifests"),
                                    "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                                    "is_dlc": bool(dlc_appid),
                                }

                        all_results[appid_str] = {
                            "depots": depot_info,
                            "branches": branches,
                            "installdir": app_data.get("config", {}).get("installdir") if app_data else None,
                            "header_url": (
                                ImageFetcher.get_header_image_url(int_appid)
                                if app_data
                                else None
                            ),
                            "buildid": build_id,
                            "timeupdated": time_updated,
                            "name": app_name,
                            "listofdlc": (
                                app_data.get("extended", {}).get("listofdlc", "")
                                or app_data.get("common", {}).get("listofdlc", "")
                                or app_data.get("listofdlc", "")
                            ) if app_data else "",
                            "hasdepotsindlc": depots.get("hasdepotsindlc") in (1, "1", True),
                        }
                batch_success = True
                break

            except BaseException as e:
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                logger.error(tr('Batch {0} (attempt {1}/{2}): Error during fetch: {3}').format(batch_idx + 1, attempt + 1, max_batch_retries, e))
                if attempt + 1 < max_batch_retries and isinstance(e, (ConnectionError, TimeoutError)):
                    logger.info(tr("Retrying batch after brief connection recovery pause..."))
                    time.sleep(1.0)
                    continue
                if isinstance(e, (ConnectionError, TimeoutError)):
                    logger.warning(tr('Steam PICS connection lost and reconnect failed. Aborting remaining batches.'))
                    for rem_idx in range(batch_idx, len(batches)):
                        failed_appids.extend(batches[rem_idx])
                    aborted = True
                    break

        if aborted:
            # Remaining batches (including this one) were already recorded as
            # failed. Stop here instead of retrying every one against a dead
            # connection and counting them twice.
            break

        if not batch_success:
            failed_appids.extend(batch_appids)
            # Track backpressure
            with _batched_failure_lock:
                _batched_consecutive_failures += 1

            # Delay before next batch, with backoff on consecutive failures
            if is_cancelled and is_cancelled():
                logger.info(tr("Batched fetch cancelled after batch execution"))
                break

            if batch_idx < len(batches) - 1:
                delay = BACKOFF_BASE
                with _batched_failure_lock:
                    delay = min(BACKOFF_BASE * (BACKOFF_MULTIPLIER ** _batched_consecutive_failures), BACKOFF_MAX)
                logger.info(tr('Backoff: waiting {0:.1f}s before next batch (failures={1})').format(delay, _batched_consecutive_failures))
                time.sleep(delay)
        else:
            # Success — decay backpressure
            with _batched_failure_lock:
                if _batched_consecutive_failures > 0:
                    _batched_consecutive_failures -= 1
            # Normal rate limiting between successful batches
            if batch_idx < len(batches) - 1 and rate_limit_delay > 0:
                time.sleep(rate_limit_delay)

        processed_count += len(batch_appids)
        if on_progress:
            try:
                on_progress(processed_count, len(appid_list))
            except Exception:
                pass

    success_count = len(all_results)
    failure_count = len(failed_appids)

    logger.info(tr('Batched fetch: {0} succeeded, {1} failed').format(success_count, failure_count))

    if failure_count > 0:
        logger.debug(tr('Failed appids: {0}').format(failed_appids))
    return all_results


def get_manifest_id(appid, depot_id=None, use_cache=True):
    try:
        if not use_cache:
            # Force a refresh by clearing any existing cache for this app
            db = DatabaseManager()
            db.clear_app_info(appid)

        app_data = get_depot_info_from_api(appid)
        if not app_data:
            return {
                "success": False,
                "manifest_id": None,
                "depot_id": depot_id,
                "error": "Failed to fetch app data",
            }

        depots = app_data.get("depots", {})
        if not depots:
            return {
                "success": False,
                "manifest_id": None,
                "depot_id": depot_id,
                "error": "No depots found for this app",
            }

        # Use specified depot or first depot
        if depot_id:
            if str(depot_id) not in depots:
                return {
                    "success": False,
                    "manifest_id": None,
                    "depot_id": depot_id,
                    "error": f"Depot {depot_id} not found",
                }
            target_depot_id = str(depot_id)
        else:
            target_depot_id = list(depots.keys())[0]

        depot_info = depots.get(target_depot_id, {})
        manifest_id = depot_info.get("manifest_id")

        if not manifest_id:
            # If manifest_id is missing from cached data, try force refresh
            if use_cache:
                logger.debug(
                    tr('Manifest ID not found in cached data for {0}, trying force refresh').format(appid)
                )
                return get_manifest_id(appid, depot_id, use_cache=False)

            return {
                "success": False,
                "manifest_id": None,
                "depot_id": target_depot_id,
                "error": "No manifest ID found",
            }

        return {
            "success": True,
            "manifest_id": manifest_id,
            "depot_id": target_depot_id,
            "error": None,
        }

    except Exception as e:
        logger.error(tr('Error fetching manifest for {0}: {1}').format(appid, e))
        return {
            "success": False,
            "manifest_id": None,
            "depot_id": depot_id,
            "error": f"Unexpected error: {str(e)}",
        }


_branch_cache = {}

def get_app_branches(appid: str, access_token: str = None, force_refresh: bool = False) -> dict:
    """
    Query Steam PICS for available open branches for an AppID.
    If force_refresh=False, returns cached branch info from DB or memory instantly.
    """
    # Normalise so int and str callers share one cache entry (clear_branch_cache
    # evicts by str(appid)).
    appid = str(appid)
    try:
        if not force_refresh:
            if appid in _branch_cache:
                return _branch_cache[appid]

            info = get_depot_info_from_api(appid, access_token)
            cached_branches = info.get("branches") if info else None
            if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
                _branch_cache[appid] = cached_branches
                return cached_branches

            if info and info.get("buildid"):
                fallback_b = {"public": {"buildid": str(info.get("buildid"))}}
                _branch_cache[appid] = fallback_b
                return fallback_b

        from utils.settings import get_settings
        settings = get_settings()
        update_provider = settings.value("update_check_api_provider", "auto", type=str)
        branches = {}

        if update_provider in ("auto", "steampics"):
            # 1. Primary: live steam.client PICS (Valve Direct, authoritative)
            logger.debug(tr('Fetching branches for AppID {0} via live Steam PICS...').format(appid))
            try:
                data = _fetch_with_steam_client(appid, access_token)
                branches = data.get("branches", {}) if data else {}
                if not branches and data:
                    bid = data.get("buildid", "")
                    if bid:
                        branches = {"public": {"buildid": str(bid)}}
            except Exception as pics_err:
                logger.debug(tr('PICS branch fetch error for {0}: {1}').format(appid, pics_err))
                branches = {}

            # Smooth and silent fallback to SteamCMD if PICS returned nothing
            if not branches:
                logger.debug(tr('Steam PICS returned no branches for AppID {0}. Silently falling back to SteamCMD REST API...').format(appid))
                try:
                    cmd_info = fetch_steamcmd_info(appid)
                    branches = cmd_info.get("branches", {}) if cmd_info else {}
                except Exception as cmd_err:
                    logger.debug(tr('SteamCMD branch fetch error for {0}: {1}').format(appid, cmd_err))
                    branches = {}
        else:
            # 1. Primary: SteamCMD REST API (fast 0.2s HTTP call)
            cmd_info = fetch_steamcmd_info(appid)
            branches = cmd_info.get("branches", {}) if cmd_info else {}

            if not branches:
                # 2. Fallback to steam.client PICS
                logger.debug(tr('SteamCMD API returned no branches for AppID {0}. Silently falling back to steam.client PICS...').format(appid))
                try:
                    data = _fetch_with_steam_client(appid, access_token)
                    branches = data.get("branches", {}) if data else {}
                    if not branches and data:
                        bid = data.get("buildid", "")
                        if bid:
                            branches = {"public": {"buildid": str(bid)}}
                except Exception as pics_err:
                    logger.debug(tr('PICS branch fallback error for {0}: {1}').format(appid, pics_err))
                    branches = {}

        if branches:
            db = DatabaseManager()
            db.upsert_app_info(appid, {"branches": branches})
            # Cache only positive results: caching {} after every provider
            # failed would pin the app to "no branches" for the whole process.
            _branch_cache[appid] = branches
        return branches
    except BaseException as e:
        logger.error(tr('Failed to fetch branches for AppID {0}: {1}').format(appid, e))
        # Try DB fallback if live query fails
        try:
            db = DatabaseManager()
            info = db.get_app_info(appid, bypass_expiration=True)
            cached_branches = info.get("branches") if info else None
            if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
                logger.info(tr('Fell back to cached DB branches for AppID {0} after live fetch failure').format(appid))
                _branch_cache[appid] = cached_branches
                return cached_branches
        except Exception as db_err:
            logger.debug(tr('DB fallback failed for AppID {0}: {1}').format(appid, db_err))
        return {"public": {"buildid": ""}}


def clear_branch_cache(appid: str = None) -> None:
    """Clear in-memory and database branch cache for a specific app or all apps."""
    global _branch_cache
    if appid:
        _branch_cache.pop(str(appid), None)
        try:
            db = DatabaseManager()
            db.clear_app_info(str(appid))
        except Exception:
            pass
    else:
        _branch_cache.clear()
        try:
            db = DatabaseManager()
            db.clear_all_branches()
        except Exception:
            pass


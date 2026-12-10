from utils.i18n import tr
import json
import logging
import os
import re
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from utils.branch_helpers import resolve_branch_manifest_gid
from utils.helpers import get_base_path
from utils.lua_parsing import iter_live_matches
from utils.settings import get_settings
from core.tasks.depot_reconcile import (
    installed_manifest_id,
    reconcile_saved_depots,
    write_depot_file,
)

logger = logging.getLogger(__name__)

# Maximum age (in seconds) of a cached LUA file before it is considered too stale
# to trust for update comparison. Default: 7 days.
_LUA_CACHE_MAX_AGE_SECONDS = 7 * 24 * 3600


def _is_network_available() -> bool:
    """Quick pre-flight check: probe Steam store to verify internet connectivity.
    Returns True if network is reachable, False otherwise.
    Uses lightweight HEAD requests with short 3s timeout.
    """
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(
            "https://store.steampowered.com",
            method="HEAD",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status < 500
    except urllib.error.HTTPError:
        # Any HTTP response from Steam means connectivity is active
        return True
    except Exception:
        # Secondary fallback probe
        try:
            req = urllib.request.Request(
                "https://1.1.1.1",
                method="HEAD",
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=2):
                return True
        except Exception:
            return False

def _get_batched_get_product_info():
    """Lazily import the PICS batch product-info fetcher.

    Imported on first use so that merely importing this module does not pull in
    core.steam_api (and its requests / steam-client stack), which is a large
    chunk of startup time. Returns None when the dependency is unavailable,
    which callers already treat as "PICS unavailable, fall back".
    """
    try:
        from core.steam_api import batched_get_product_info
        return batched_get_product_info
    except ImportError:
        return None


def _store_check_diag(appid, diag_meta):
    """Store depot diff data into QSettings for cache metadata assembly."""
    from utils.settings import get_settings
    s = get_settings()
    reason = diag_meta.get("reason", "")
    if reason:
        s.setValue(f"last_check_reason/{appid}", reason)
    diffs = diag_meta.get("depot_diffs", {})
    i = 0
    for depot_id, diff_data in diffs.items():
        val = f"{depot_id}|{diff_data.get('saved', '')}|{diff_data.get('current', '')}"
        s.setValue(f"last_check_depot_diff/{appid}/{i}", val)
        i += 1
    # Clean up any stale entries beyond the current count
    while True:
        stale_key = f"last_check_depot_diff/{appid}/{i}"
        if not s.value(stale_key, "", type=str):
            break
        s.remove(stale_key)
        i += 1


class ManifestCheckTask(QObject):
    """
    Asynchronous task to check game updates by comparing .depot files
    with current Steam API manifest data without updating the database.
    """

    # Signals
    game_update_checked = pyqtSignal(str, str)  # (appid, update_status)
    progress = pyqtSignal(int, int)  # (current, total)
    batch_progress = pyqtSignal(int, int)  # (current_batch, total_batches)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)  # (Exception, message, traceback)

    def __init__(self, games_list, trigger: str = "AUTO_TIMER"):
        """
        Args:
            games_list: List of game dictionaries to check
            trigger: Trigger source ('USER_MANUAL', 'AUTO_TIMER', 'BOOT_CHECK', 'USER_SINGLE')
        """
        super().__init__()
        self.games_list = games_list
        self.trigger = trigger
        self._is_running = False

    def run(self):
        """Run the update checks asynchronously using batched API calls"""
        logger.info(tr('Starting async update check for {0} games').format(len(self.games_list)))
        self._is_running = True

        # Resolved lazily here (not at module import) to keep startup light.
        batched_get_product_info = _get_batched_get_product_info()

        try:
            total_games = len(self.games_list)
            checked_games = 0

            # Collect all valid appids
            valid_games = []
            for game in self.games_list:
                # Check if task was stopped
                if not self._is_running:
                    logger.debug(tr("Update check task was stopped, exiting"))
                    return

                appid = game.get("appid")

                # Skip invalid appids
                if not appid or appid in ("0", "N/A", "unknown"):
                    logger.debug(tr('Skipping update check for invalid appid: {0}').format(appid))
                    checked_games += 1
                    self.progress.emit(checked_games, total_games)
                    continue

                valid_games.append(game)

            if not valid_games:
                logger.warning(tr('No valid games to check'))
                return

            logger.info(tr('Valid games to check: {0}').format(len(valid_games)))

            # Read tokens from depot files for token-gated apps
            access_tokens = {}
            additional_appids = set()
            for game in valid_games:
                appid = game.get("appid")
                
                # Check for DLC-only mode state
                is_dlc_mode = False
                try:
                    from utils.settings import get_settings
                    _s = get_settings()
                    is_dlc_mode = _s.value(f"dlc_only_mode/{appid}", False, type=bool)
                except Exception:
                    pass

                depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
                if depot_file.exists():
                    try:
                        content = depot_file.read_text(encoding="utf-8", errors="replace").strip()
                        for line in content.splitlines():
                            line = line.strip()
                            if not line or ":" not in line:
                                continue
                            parts = line.split(":", 2)
                            depot_id = parts[0].strip()
                            # Note: depot_id is a depot of this app, not a standalone appid.
                            # It is already returned in the parent game's depots payload.

                            if len(parts) >= 3 and parts[2].strip():
                                token = parts[2].strip()
                                access_tokens[appid] = token
                                access_tokens[depot_id] = token
                    except OSError:
                        pass

                if is_dlc_mode:
                    # In DLC mode, collect all DLC AppIDs associated with this game:
                    # 1. From cached LUA (matches addappid(...) for dedicated DLC appids)
                    lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
                    if lua_file.exists():
                        try:
                            for m in iter_live_matches(lua_file.read_text(encoding="utf-8", errors="ignore"), r"addappid\(\s*(\d+)"):
                                additional_appids.add(m.group(1))
                        except Exception as e:
                            logger.error(tr('Error parsing cached LUA for DLC appids ({0}): {1}').format(appid, e))

                    # 2. From dlc_helpers / .depot file
                    try:
                        from utils.dlc_helpers import get_dlc_only_info
                        for dlc_entry in get_dlc_only_info(appid):
                            additional_appids.add(dlc_entry["dlc_appid"])
                    except Exception as e:
                        logger.error(tr('Error collecting DLC appids for {0}: {1}').format(appid, e))

            # Use batched API call for all valid games and any DLC depot IDs
            appid_list = list({game.get("appid") for game in valid_games if game.get("appid")} | additional_appids)
            batch_size = 20
            rate_limit_delay = 0.3

            # Calculate number of batches for progress reporting
            num_batches = (len(appid_list) + batch_size - 1) // batch_size
            logger.info(
                tr('Will process {0} appids in {1} batches').format(len(appid_list), num_batches)
            )

            # 1. Pre-flight connectivity check — abort early if offline to avoid
            #    25 concurrent worker threads all failing with timeout errors, which
            #    wastes ~6s per game × 3 retries = significant UI freeze for large libraries.
            if not _is_network_available():
                logger.warning(
                    tr('Update check aborted: network is not reachable (pre-flight check failed). Skipping API fetch — all games will retain their current update status.')
                )
                # Emit cannot_determine only for games whose status is not already known
                # (i.e. don't downgrade update_available to cannot_determine)
                for game in valid_games:
                    appid = game.get("appid")
                    current_status = game.get("update_status", "")
                    if current_status not in ("update_available",):
                        self.game_update_checked.emit(appid, "cannot_determine")
                return

            # 2. Check update check provider preference from QSettings (default: steampics)
            settings = get_settings()
            update_provider = settings.value("update_check_api_provider", "auto", type=str)
            batched_results = {}

            if update_provider == "auto":
                # HYBRID DUAL-ENGINE RACE (Option 1):
                # Runs SteamCMD REST API (50 workers) and live Steam PICS in parallel!
                from core.steam_api import batched_fetch_steamcmd_info
                import concurrent.futures

                logger.info(
                    tr('Starting Auto (Hybrid) update check for {0} games (SteamCMD + Steam PICS in parallel)...').format(len(appid_list))
                )
                cmd_results = {}
                pics_results = {}

                def _fetch_cmd_job():
                    try:
                        def on_cmd_progress(current_fetched, total_to_fetch):
                            progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                            self.progress.emit(progress_val, total_games)

                        return batched_fetch_steamcmd_info(
                            appid_list,
                            max_workers=50,
                            on_progress=on_cmd_progress,
                        )
                    except Exception as cmd_err:
                        logger.debug(tr('Auto-hybrid SteamCMD fetch error: {0}').format(cmd_err))
                        return {}

                def _fetch_pics_job():
                    if batched_get_product_info is None:
                        return {}
                    try:
                        from core.steam_api import get_steam_worker
                        _worker = get_steam_worker()
                        _worker._started_evt.wait(timeout=10)
                        if not (getattr(_worker.client, "connected", False) and getattr(_worker.client, "logged_on", False)):
                            logger.debug(tr("Auto-hybrid Steam PICS worker not logged on; relying silently on SteamCMD."))
                            return {}

                        def on_pics_progress(current_fetched, total_to_fetch):
                            progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                            self.progress.emit(progress_val, total_games)

                        return batched_get_product_info(
                            appid_list,
                            access_tokens=access_tokens,
                            batch_size=50,
                            rate_limit_delay=0.15,
                            is_cancelled=lambda: not self._is_running,
                            request_timeout=10,
                            on_progress=on_pics_progress,
                        )
                    except Exception as pics_err:
                        logger.debug(tr('Auto-hybrid Steam PICS fetch error: {0}').format(pics_err))
                        return {}

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    f_cmd = executor.submit(_fetch_cmd_job)
                    f_pics = executor.submit(_fetch_pics_job)
                    cmd_results = f_cmd.result()
                    pics_results = f_pics.result()

                # Merge with "Highest BuildID Wins" & "PICS Preferred on Tie"
                for aid in appid_list:
                    aid_str = str(aid)
                    c_data = cmd_results.get(aid_str)
                    p_data = pics_results.get(aid_str)

                    if not c_data and not p_data:
                        continue
                    if p_data and not c_data:
                        batched_results[aid_str] = p_data
                        continue
                    if c_data and not p_data:
                        batched_results[aid_str] = c_data
                        continue

                    # Both available: compare build IDs
                    try:
                        c_bid = int(c_data.get("buildid") or 0)
                    except (ValueError, TypeError):
                        c_bid = 0
                    try:
                        p_bid = int(p_data.get("buildid") or 0)
                    except (ValueError, TypeError):
                        p_bid = 0

                    if p_bid > c_bid:
                        batched_results[aid_str] = p_data
                    elif c_bid > p_bid:
                        batched_results[aid_str] = c_data
                    else:
                        # Equal build ID: Prefer PICS because its depot manifests are direct from Valve,
                        # but if PICS has empty depots for an app and CMD has them, use CMD
                        p_depots = p_data.get("depots", {})
                        if not p_depots and c_data.get("depots"):
                            batched_results[aid_str] = c_data
                        else:
                            batched_results[aid_str] = p_data

                logger.info(
                    tr('Auto (Hybrid) check resolved {0}/{1} games (SteamCMD: {2}, Steam PICS: {3}).').format(len(batched_results), len(appid_list), len(cmd_results), len(pics_results))
                )

            elif update_provider == "steamcmd":
                # Primary: SteamCMD REST API (Fast concurrent HTTP via CDN)
                from core.steam_api import batched_fetch_steamcmd_info
                try:
                    logger.info(tr('Starting SteamCMD REST API primary batch check for {0} games...').format(len(appid_list)))
                    def on_cmd_progress(current_fetched, total_to_fetch):
                        progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                        self.progress.emit(progress_val, total_games)

                    batched_results = batched_fetch_steamcmd_info(
                        appid_list,
                        max_workers=50,
                        on_progress=on_cmd_progress,
                    )
                except Exception as cmd_err:
                    logger.warning(tr('SteamCMD REST API primary batch fetch error: {0}').format(cmd_err))
                    batched_results = {}

                # Fallback: Live Steam PICS for any missing or unresolved games
                missing_appids = [aid for aid in appid_list if str(aid) not in batched_results]
                if missing_appids and batched_get_product_info is not None:
                    logger.info(
                        tr('{0} games missing from SteamCMD REST API; falling back to Steam PICS...').format(len(missing_appids))
                    )
                    try:
                        pics_results = batched_get_product_info(
                            missing_appids,
                            access_tokens=access_tokens,
                            batch_size=50,
                            rate_limit_delay=0.15,
                            is_cancelled=lambda: not self._is_running,
                            request_timeout=10,
                        )
                        batched_results.update(pics_results)
                    except BaseException as pics_err:
                        if isinstance(pics_err, (KeyboardInterrupt, SystemExit)):
                            raise
                        logger.error(tr('PICS fallback error in update check: {0}').format(pics_err))
            else:
                # Primary: Live Steam PICS client (Direct from Valve, authoritative, zero stale cache)
                if batched_get_product_info is not None:
                    _worker_ok = False
                    try:
                        from core.steam_api import get_steam_worker
                        _worker = get_steam_worker()
                        _worker._started_evt.wait(timeout=10)
                        _worker_ok = (
                            _worker.client is not None
                            and getattr(_worker.client, "connected", False)
                            and getattr(_worker.client, "logged_on", False)
                        )
                        if _worker_ok:
                            logger.info(tr("Steam PICS worker pre-warmed and logged on — starting batch check."))
                        else:
                            logger.debug(
                                tr("Steam PICS worker not logged on; seamlessly falling back to SteamCMD REST API.")
                            )
                    except Exception as _pw_err:
                        logger.debug(tr('Steam PICS worker pre-warm failed: {0}').format(_pw_err))
                        _worker_ok = False

                    if _worker_ok:
                        try:
                            logger.info(tr('Starting live Steam PICS primary batch check for {0} games...').format(len(appid_list)))
                            def on_pics_progress(current_fetched, total_to_fetch):
                                progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                                self.progress.emit(progress_val, total_games)

                            batched_results = batched_get_product_info(
                                appid_list,
                                access_tokens=access_tokens,
                                batch_size=50,
                                rate_limit_delay=0.15,
                                is_cancelled=lambda: not self._is_running,
                                request_timeout=10,
                                on_progress=on_pics_progress,
                            )
                        except BaseException as pics_err:
                            if isinstance(pics_err, (KeyboardInterrupt, SystemExit)):
                                raise
                            logger.debug(tr('Steam PICS batch fetch error: {0}').format(pics_err))
                            batched_results = {}

                # Robust Fallback: SteamCMD REST API for any missing, unresolved, or failed games
                missing_appids = [aid for aid in appid_list if str(aid) not in batched_results]
                if missing_appids and self._is_running:
                    from core.steam_api import batched_fetch_steamcmd_info
                    logger.debug(
                        tr('{0}/{1} games missing or failed from Steam PICS; silently falling back to SteamCMD REST API...').format(len(missing_appids), len(appid_list))
                    )
                    try:
                        def on_cmd_fallback_progress(current_fetched, total_to_fetch):
                            already_done = len(appid_list) - len(missing_appids)
                            current_total = already_done + current_fetched
                            progress_val = min(total_games, int(current_total * total_games / max(1, len(appid_list))))
                            self.progress.emit(progress_val, total_games)

                        cmd_results = batched_fetch_steamcmd_info(
                            missing_appids,
                            max_workers=50,
                            on_progress=on_cmd_fallback_progress,
                        )
                        batched_results.update(cmd_results)
                    except Exception as cmd_fallback_err:
                        logger.debug(tr('SteamCMD REST API fallback error: {0}').format(cmd_fallback_err))

            if not self._is_running:
                logger.debug(tr("Update check task was stopped after batched fetch"))
                return

            # Process each game with the batched results
            up_to_date_count = 0
            update_available_count = 0
            cannot_determine_count = 0
            update_games_list = []

            for game in valid_games:
                # Check if task was stopped
                if not self._is_running:
                    break

                appid = game.get("appid")

                try:
                    # Use batched results to determine update status
                    update_status = self._check_game_update_with_batched_data(
                        game, batched_results
                    )
                    # Emit signal with results
                    self.game_update_checked.emit(appid, update_status)

                    if update_status == "update_available":
                        update_available_count += 1
                        g_name = game.get("name") or game.get("clean_name") or str(appid)
                        update_games_list.append(g_name)
                    elif update_status in ("up_to_date", "at0m"):
                        up_to_date_count += 1
                    else:
                        cannot_determine_count += 1

                except Exception as e:
                    logger.error(tr('Error checking update for game {0}: {1}').format(appid, e))
                    self.error.emit((type(e), str(e), traceback.format_exc()))
                    self.game_update_checked.emit(appid, "cannot_determine")
                    cannot_determine_count += 1

                checked_games += 1
                self.progress.emit(checked_games, total_games)

            logger.info(tr("Async update check complete"))

        finally:
            self.completed.emit()

    @staticmethod
    def _check_game_update_with_batched_data(game_data, batched_results):
        """
        Check if a game has an update available using pre-fetched batched data.

        This method uses the results from a batched API call to determine if a game
        has an update, comparing the saved manifest ID with the current manifest ID on the
        branch the user has selected for the game (selected_branch/{appid}, default public).

        Args:
            game_data: Dictionary containing game information
            batched_results: Dict mapping appid -> product_info from batched_get_product_info()

        Returns:
            str: Status constant ('update_available', 'up_to_date', 'cannot_determine')
        """
        appid = game_data.get("appid")

        # Skip if no valid appid
        if not appid or appid in ("0", "N/A", "unknown"):
            logger.info(tr("[UpdateCheck] Cannot determine status: Invalid/missing AppID '{0}' in game_data").format(appid))
            return "cannot_determine"

        # Pinned build bypass: If game is pinned to a specific build, ignore updates and treat as up-to-date
        settings = get_settings()
        if settings.value(f"pin_build/{appid}", False, type=bool):
            logger.info(tr('[UpdateCheck {0}] Game build is pinned. Ignoring updates. Status: up_to_date.').format(appid))
            return "up_to_date"

        # Standalone custom-folder games bypass: files are not managed via Steam manifests or ACF
        from utils.game_modes import is_accela_managed, is_atom_managed, is_standalone_game
        if is_standalone_game(game_data):
            logger.info(tr('[UpdateCheck {0}] Standalone custom-folder game. Updates are not managed via Steam manifests. Status: standalone.').format(appid))
            return "standalone"

        # AT0-M / Vapor / Plugin games bypass: Steam manages file and manifest updates natively.
        # ASSella only checks for the addition of new depots, which is handled exclusively by At0mUpdateChecker.
        is_accela = is_accela_managed(game_data)
        is_atom = (not is_accela) and (
            is_atom_managed(game_data)
            or game_data.get("update_status") in ("vapor", "at0m", "at0-m")
        )
        if is_atom:
            logger.info(tr('[UpdateCheck {0}] AT0-M/Plugin game bypass. Steam manages updates natively. Status: at0m.').format(appid))
            return "at0m"

        # DLC-Only mode: the normal .depot file comparison below handles this correctly.
        # It reads all DLC depot IDs from {appid}.depot and looks each one up across ALL
        # entries in batched_results (including DLC appids fetched via additional_appids
        # in run()), so no special branch is needed here.

        # Read saved manifest ID from depot file
        depots_dir = Path(get_base_path()) / "depots"
        depot_file = depots_dir / f"{appid}.depot"

        saved_depots = {}
        if depot_file.exists() and depot_file.stat().st_size > 0:
            try:
                with open(depot_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or ":" not in line:
                            continue
                        parts = line.split(":", 2)
                        depot_id = parts[0].strip()
                        manifest_id = parts[1].strip()
                        saved_depots[depot_id] = manifest_id
            except Exception as e:
                logger.error(tr('[UpdateCheck {0}] Error reading depot file {1}: {2}').format(appid, depot_file, e))

        # Self-healing fallback: If depot file is missing or empty, recover from installed files
        if not saved_depots:
            saved_depots = ManifestCheckTask._recover_saved_depots(appid, game_data, depot_file)

        if not saved_depots:
            logger.info(tr('[UpdateCheck {0}] Cannot determine status: Local depot file ({1}) is missing/empty and could not be recovered').format(appid, depot_file))
            return "cannot_determine"

        # Reconcile the depot file against what is actually installed, so a depot
        # from an older selection or a pre-update manifest id cannot be compared
        # against Steam forever.
        saved_depots, depot_file_needs_sync = reconcile_saved_depots(
            saved_depots, game_data.get("install_path")
        )
        if depot_file_needs_sync and depot_file:
            try:
                write_depot_file(depot_file, saved_depots)
                logger.info(tr('[UpdateCheck {0}] Synchronized depot file with active selection and manifests: {1}').format(appid, list(saved_depots.keys())))
            except OSError as sync_err:
                logger.debug(tr('[UpdateCheck {0}] Could not sync updated depot file: {1}').format(appid, sync_err))

        # Compare manifest IDs for each saved depot
        try:
            any_update_available = False
            all_cannot_determine = True
            reasons = []
            _depot_diffs = []  # (depot_id, saved_manifest, current_manifest)

            # Read Steam API data
            steam_client_data = batched_results.get(appid, {})
            from utils.dlc_helpers import is_dlc_only_mode
            is_dlc_mode = is_dlc_only_mode(appid)

            # Resolve branch and build IDs for diagnostic logging only.
            # The depot manifest comparison below is the authoritative update signal.
            # Branch build IDs can increment for metadata-only pushes that don't
            # change depot content, so we never short-circuit on build ID alone.
            settings = get_settings()
            from core.morrenus_api import get_selected_branch
            selected_branch = get_selected_branch(appid)
            branch_info = steam_client_data.get("branches", {}).get(selected_branch, {})
            branch_buildid = str(branch_info.get("buildid", "")) if isinstance(branch_info, dict) else ""
            
            settings = get_settings()
            installed_branch = settings.value(f"installed_branch/{appid}", "public", type=str)
            installed_bid = settings.value(f"installed_buildid/{appid}/{selected_branch}",
                                           settings.value(f"installed_buildid/{appid}", "", type=str),
                                           type=str)

            local_buildid = str(game_data.get("buildid") or "")
            effective_local_bid = installed_bid if (installed_branch == selected_branch and installed_bid) else local_buildid

            branch_bid_changed = False
            if branch_buildid and effective_local_bid and effective_local_bid not in ("", "0", "Unknown"):
                try:
                    branch_bid_changed = int(branch_buildid) > int(effective_local_bid)
                except (ValueError, TypeError):
                    branch_bid_changed = branch_buildid != effective_local_bid

            if branch_bid_changed:
                logger.info(
                    tr("[UpdateCheck {0}] Branch '{1}' build ID changed (local={2}, branch={3}) — checking depot manifests for actual content changes").format(appid, selected_branch, effective_local_bid, branch_buildid)
                )

            # Guard against stale API mirrors / lagging CDN caches offering older builds:
            # On Steam, build IDs are strictly sequential and monotonically increasing.
            # If the remote API build ID is strictly lower than the local installed build ID,
            # the API is returning stale/older data (or local install is newer).
            # We must NOT declare an update, which would downgrade the game!
            if not is_dlc_mode and branch_buildid and effective_local_bid and effective_local_bid not in ("", "0", "Unknown"):
                try:
                    if int(branch_buildid) < int(effective_local_bid):
                        logger.info(
                            tr("[UpdateCheck {0}] API build ID ({1}) is older than local build ID ({2}) on branch '{3}'. Upstream API mirror may be stale; ignoring downgrade trigger. Status: up_to_date.").format(appid, branch_buildid, effective_local_bid, selected_branch)
                        )
                        diag_meta = {
                            "branch": selected_branch,
                            "branch_buildid": branch_buildid,
                            "local_buildid": effective_local_bid,
                            "reason": "local_build_newer_than_api",
                        }
                        _store_check_diag(appid, diag_meta)
                        return "up_to_date"
                except (ValueError, TypeError):
                    pass

            # Persist build ID info so cache can record diagnostic data
            settings.setValue(f"last_checked_branch_buildid/{appid}", branch_buildid)
            settings.setValue(f"last_checked_local_buildid/{appid}", effective_local_bid or local_buildid)
            settings.setValue(f"last_checked_branch/{appid}", selected_branch)

            if not steam_client_data:
                # If remote lookup failed/unavailable, preserve previously known valid status if available
                current_status = game_data.get("update_status", "")
                if current_status in ("up_to_date", "update_available"):
                    logger.info(
                        tr("[UpdateCheck {0}] AppID {1} not found in remote API response; preserving existing status '{2}'").format(appid, appid, current_status)
                    )
                    return current_status

                logger.info(
                    tr('[UpdateCheck {0}] Cannot determine status: AppID {1} was not returned in remote Steam API results payload').format(appid, appid)
                )
                return "cannot_determine"


            for saved_depot_id, saved_manifest_id in saved_depots.items():
                try:
                    # 1. Try in base game depots
                    depots = steam_client_data.get("depots", {})
                    # Depots owned by the base app must resolve on the selected branch;
                    # depots that live in a DLC app (hasdepotsindlc) usually only carry
                    # a "public" entry, so those may fall back to it.
                    in_base_app = bool(depots) and saved_depot_id in depots

                    # 2. Try in DLC depots
                    if saved_depot_id not in depots:
                        for app_info in batched_results.values():
                            if isinstance(app_info, dict):
                                dlc_depots = app_info.get("depots", {})
                                if saved_depot_id in dlc_depots:
                                    depots = dlc_depots
                                    break

                    # 2b. If still not in depots and base game listed DLCs (hasdepotsindlc), fetch DLC AppIDs live
                    if saved_depot_id not in depots:
                        dlc_list_str = steam_client_data.get("listofdlc", "")
                        if dlc_list_str:
                            try:
                                dlc_ids = [int(x) for x in dlc_list_str.split(",") if x.strip()]
                                if dlc_ids:
                                    res_dlc = None
                                    try:
                                        from core.steam_api import get_steam_worker
                                        worker = get_steam_worker()
                                        if getattr(worker.client, "connected", False) and getattr(worker.client, "logged_on", False):
                                            res_dlc = worker.execute("get_product_info", apps=dlc_ids, timeout=10)
                                    except Exception:
                                        res_dlc = None

                                    if not res_dlc:
                                        try:
                                            from core.steam_api import batched_fetch_steamcmd_info
                                            cmd_dlc_results = batched_fetch_steamcmd_info([str(x) for x in dlc_ids])
                                            for d_app_id, d_app in cmd_dlc_results.items():
                                                if isinstance(d_app, dict):
                                                    d_depots = d_app.get("depots", {})
                                                    batched_results[str(d_app_id)] = {"depots": d_depots}
                                                    if saved_depot_id in d_depots or str(saved_depot_id) in d_depots:
                                                        depots = d_depots
                                                        break
                                        except Exception as cmd_dlc_err:
                                            logger.debug(tr('[UpdateCheck {0}] SteamCMD DLC lookup error: {1}').format(appid, cmd_dlc_err))
                                    elif res_dlc and isinstance(res_dlc, dict):
                                        for d_app_id, d_app in res_dlc.get("apps", {}).items():
                                            if isinstance(d_app, dict):
                                                d_depots = d_app.get("depots", {})
                                                batched_results[str(d_app_id)] = {"depots": d_depots}
                                                if saved_depot_id in d_depots or str(saved_depot_id) in d_depots:
                                                    depots = d_depots
                                                    break
                            except Exception as dlc_fetch_err:
                                logger.debug(tr('[UpdateCheck {0}] Live listofdlc lookup error for depot {1}: {2}').format(appid, saved_depot_id, dlc_fetch_err))

                    current_manifest_id = None
                    if depots and saved_depot_id in depots:
                        depot_info = depots[saved_depot_id]
                        current_manifest_id = resolve_branch_manifest_gid(
                            depot_info, selected_branch, allow_public_fallback=not in_base_app
                        )
                        if not current_manifest_id and in_base_app and selected_branch != "public":
                            # The depot has no manifest on this branch, i.e. it is not part of
                            # the branch's build. Comparing it against the public GID would
                            # produce a false "update available" that pulls the public build.
                            reason_msg = (
                                f"Depot {saved_depot_id} has no manifest on branch '{selected_branch}' "
                                f"(not part of this branch's build); skipping"
                            )
                            reasons.append(reason_msg)
                            logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                            continue

                    # 3. Fallback: Parse from cached Hubcap LUA file.
                    #    IMPORTANT: Only use if the LUA cache is fresh enough (≤7 days).
                    #    A stale LUA from a previous successful fetch could contain an old
                    #    manifest GID that no longer matches the .depot file, causing a
                    #    false-positive update_available when the network is unavailable.
                    if not current_manifest_id:
                        lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
                        if lua_file.exists():
                            try:
                                lua_age = time.time() - lua_file.stat().st_mtime
                                if lua_age > _LUA_CACHE_MAX_AGE_SECONDS:
                                    logger.debug(
                                        tr('[UpdateCheck {0}] Skipping stale LUA cache for depot {1} (age={2:.1f}d > {3:.0f}d limit)').format(appid, saved_depot_id, lua_age / 86400, _LUA_CACHE_MAX_AGE_SECONDS / 86400)
                                    )
                                else:
                                    lua_text = lua_file.read_text(encoding="utf-8", errors="ignore")
                                    pattern = r"setManifestid\(\s*" + re.escape(saved_depot_id) + r'\s*,\s*"([^"]+)"'
                                    m = re.search(pattern, lua_text)
                                    if m:
                                        current_manifest_id = m.group(1).strip()
                                        logger.debug(tr('[UpdateCheck {0}] Resolved manifest for depot {1} from cached LUA: {2}').format(appid, saved_depot_id, current_manifest_id))
                            except Exception as e:
                                logger.error(tr('Error parsing cached LUA for depot {0} manifest: {1}').format(saved_depot_id, e))

                    if not current_manifest_id:
                        reason_msg = f"Depot {saved_depot_id} not found in Steam depots payload or cached LUA file"
                        reasons.append(reason_msg)
                        logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                        continue

                    if current_manifest_id:
                        all_cannot_determine = False

                        # Save the latest manifest ID to settings for tracking
                        settings = get_settings()
                        settings.setValue(f"latest_steam_manifest_id/{appid}", current_manifest_id)

                        branch_timeupdated = branch_info.get("timeupdated") if isinstance(branch_info, dict) else None
                        timeupdated = branch_timeupdated or steam_client_data.get("timeupdated")
                        if timeupdated:
                            settings.setValue(f"latest_steam_timeupdated/{appid}", timeupdated)

                        # Compare manifest IDs
                        if saved_manifest_id != current_manifest_id:
                            logger.info(
                                tr("[UpdateCheck {0}] Update available for depot {1} (branch '{2}'): saved={3}, current={4}").format(appid, saved_depot_id, selected_branch, saved_manifest_id, current_manifest_id)
                            )
                            any_update_available = True
                            _depot_diffs.append((saved_depot_id, saved_manifest_id, current_manifest_id))
                        else:
                            logger.debug(
                                tr('[UpdateCheck {0}] Depot {1} manifest matches remote ({2})').format(appid, saved_depot_id, current_manifest_id)
                            )
                    else:
                        reason_msg = f"Steam API returned no manifest_id for depot {saved_depot_id} on branch '{selected_branch}'"
                        reasons.append(reason_msg)
                        logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                    
                except Exception as e:
                    logger.error(tr('[UpdateCheck {0}] Error checking depot {1} update: {2}').format(appid, saved_depot_id, e))

            # Build diagnostic metadata for the result
            diag_meta = {
                "branch": selected_branch,
                "branch_buildid": branch_buildid,
                "local_buildid": effective_local_bid or local_buildid,
            }

            if any_update_available:
                diag_meta["reason"] = "depot_manifest_mismatch"
                diag_meta["depot_diffs"] = {
                    did: {"saved": sv, "current": cv}
                    for did, sv, cv in _depot_diffs
                }
                _store_check_diag(appid, diag_meta)
                return "update_available"
            if all_cannot_determine:
                diag_meta["reason"] = "no_manifest_resolved"
                logger.info(
                    tr("[UpdateCheck {0}] Update status: cannot_determine. Reason: None of the {1} saved depot(s) ({2}) resolved to a manifest ID on branch '{3}' from Steam API data. Details: {4}").format(appid, len(saved_depots), list(saved_depots.keys()), selected_branch, '; '.join(reasons))
                )
                return "cannot_determine"
            diag_meta["reason"] = "manifests_match"
            if branch_buildid:
                settings = get_settings()
                settings.setValue(f"installed_buildid/{appid}/{selected_branch}", branch_buildid)
                settings.setValue(f"installed_buildid/{appid}", branch_buildid)
                game_data["buildid"] = branch_buildid

                # Synchronize metadata.json in game directory if present so local metadata doesn't stay stale
                install_path = game_data.get("install_path")
                if install_path:
                    meta_json_path = Path(install_path) / ".DepotDownloader" / "metadata.json"
                    if meta_json_path.exists():
                        try:
                            m_dict = json.loads(meta_json_path.read_text(encoding="utf-8"))
                            if str(m_dict.get("buildid")) != str(branch_buildid):
                                m_dict["buildid"] = str(branch_buildid)
                                m_dict["schema_version"] = m_dict.get("schema_version", 1)
                                tmp_p = meta_json_path.with_suffix(f".json.tmp.{os.getpid()}")
                                with open(tmp_p, "w", encoding="utf-8") as tf:
                                    json.dump(m_dict, tf, indent=4)
                                    tf.flush()
                                    os.fsync(tf.fileno())
                                os.replace(tmp_p, meta_json_path)
                        except Exception as meta_err:
                            logger.debug(tr('[UpdateCheck {0}] Could not update metadata.json buildid: {1}').format(appid, meta_err))

            logger.info(
                tr('[UpdateCheck {0}] All installed depot manifests match remote ({1}). Status: up_to_date.').format(appid, list(saved_depots.keys()))
            )
            _store_check_diag(appid, diag_meta)
            return "up_to_date"

        except Exception as e:
            logger.error(tr('[UpdateCheck {0}] Exception checking for updates: {1}').format(appid, e))
            return "cannot_determine"

    @staticmethod
    def _get_depot_latest_manifest(depot_id: str, appid: str, batched_results: dict) -> str:
        # 1. Try in base game depots
        base_depots = batched_results.get(appid, {}).get("depots", {})
        if depot_id in base_depots:
            m = base_depots[depot_id].get("manifest_id")
            if not m:
                m = base_depots[depot_id].get("manifests", {}).get("public", {}).get("gid")
            if m:
                return str(m)

        # 2. Try in all loaded appids in batched_results
        for app_info in batched_results.values():
            if isinstance(app_info, dict):
                dlc_depots = app_info.get("depots", {})
                if depot_id in dlc_depots:
                    m = dlc_depots[depot_id].get("manifest_id")
                    if not m:
                        m = dlc_depots[depot_id].get("manifests", {}).get("public", {}).get("gid")
                    if m:
                        return str(m)

        # 3. Fallback: Parse from cached Hubcap LUA file
        lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
        if lua_file.exists():
            try:
                lua_text = lua_file.read_text(encoding="utf-8", errors="ignore")
                pattern = r"setManifestid\(\s*" + re.escape(depot_id) + r'\s*,\s*"([^"]+)"'
                m = re.search(pattern, lua_text)
                if m:
                    latest_manifest = m.group(1).strip()
                    logger.debug(tr('[DLC Update Check] Resolved latest manifest for depot {0} from cached LUA: {1}').format(depot_id, latest_manifest))
                    return latest_manifest
            except Exception as e:
                logger.error(tr('Error parsing cached LUA for depot {0} manifest: {1}').format(depot_id, e))

        return None

    @staticmethod
    def _get_installed_depot_manifest(depot_id: str, game_data: dict) -> str:
        return installed_manifest_id(game_data.get("install_path"), str(depot_id))

    @staticmethod
    def _check_dlc_only_update(appid, selected_depot_ids, batched_results, game_data):
        has_changes = False
        any_resolved = False

        for depot_id in selected_depot_ids:
            depot_id_str = str(depot_id)
            latest_manifest = ManifestCheckTask._get_depot_latest_manifest(depot_id_str, appid, batched_results)
            if not latest_manifest:
                continue

            any_resolved = True
            installed_manifest = ManifestCheckTask._get_installed_depot_manifest(depot_id_str, game_data)

            # If we don't have it installed yet, or it matches, it's not a pending update
            if installed_manifest and installed_manifest != latest_manifest:
                logger.info(
                    tr('[DLC Only Check] Update available for depot {0} of app {1}: installed={2}, latest={3}').format(depot_id_str, appid, installed_manifest, latest_manifest)
                )
                has_changes = True

        if has_changes:
            return "update_available"
        if any_resolved:
            return "up_to_date"
        logger.info(
            tr('[UpdateCheck {0}] [DLC Only] Cannot determine status: None of the selected DLC depots {1} resolved to a public manifest ID in Steam API data').format(appid, selected_depot_ids)
        )
        return "cannot_determine"

    @staticmethod
    def _recover_saved_depots(appid: str, game_data: dict, depot_file: Path) -> dict:
        """
        Self-healing helper: If {appid}.depot is missing or empty, attempt to recover
        installed depot manifests from .DepotDownloader directory or appmanifest ACF.
        If successfully recovered, writes the .depot file for future checks.
        """
        recovered = {}
        # 1. Try scanning .DepotDownloader folder in install_path
        install_path = game_data.get("install_path")
        if install_path and os.path.exists(install_path):
            ddm_dir = os.path.join(install_path, ".DepotDownloader")
            if os.path.exists(ddm_dir):
                try:
                    for fname in os.listdir(ddm_dir):
                        if fname.endswith(".manifest") and not fname.endswith(".manifest.sha"):
                            base = fname[:-9]
                            parts = base.split("_", 1)
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                did, mid = parts[0], parts[1]
                                if did not in recovered:
                                    recovered[did] = mid
                                else:
                                    prev_file = os.path.join(ddm_dir, f"{did}_{recovered[did]}.manifest")
                                    curr_file = os.path.join(ddm_dir, fname)
                                    if os.path.exists(curr_file) and os.path.exists(prev_file):
                                        if os.path.getmtime(curr_file) > os.path.getmtime(prev_file):
                                            recovered[did] = mid
                except Exception as e:
                    logger.debug(tr('[UpdateCheck {0}] Error recovering depots from .DepotDownloader: {1}').format(appid, e))

        # 2. Try scanning appmanifest ACF InstalledDepots
        if not recovered:
            acf_path = game_data.get("appmanifest_path")
            if not acf_path and appid and appid not in ("0", "N/A", "unknown"):
                try:
                    from core.steam_helpers import get_steam_libraries
                    for lib in get_steam_libraries():
                        cand = Path(lib) / "steamapps" / f"appmanifest_{appid}.acf"
                        if cand.exists():
                            acf_path = str(cand)
                            break
                except Exception as lib_err:
                    logger.debug(tr('[UpdateCheck {0}] Could not discover Steam libraries for ACF: {1}').format(appid, lib_err))
                    acf_path = None

            if acf_path and os.path.exists(acf_path):
                try:
                    from utils.steam_acf import parse_acf_file
                    acf_data = parse_acf_file(acf_path)
                    installed_depots = (
                        acf_data.get("AppState", {}).get("InstalledDepots")
                        or acf_data.get("InstalledDepots", {})
                    )
                    if isinstance(installed_depots, dict):
                        for did, dinfo in installed_depots.items():
                            if str(did).isdigit():
                                mid = ""
                                if isinstance(dinfo, dict):
                                    mid = str(dinfo.get("manifest") or dinfo.get("manifest_id") or "").strip()
                                elif isinstance(dinfo, (str, int)):
                                    mid = str(dinfo).strip()
                                if mid and mid.isdigit():
                                    recovered[str(did)] = mid
                except Exception as e:
                    logger.debug(tr('[UpdateCheck {0}] Error recovering depots from ACF: {1}').format(appid, e))

        # Filter recovered depots with metadata.json if present
        if recovered and install_path:
            meta_json = Path(install_path) / ".DepotDownloader" / "metadata.json"
            if meta_json.exists():
                try:
                    mdata = json.loads(meta_json.read_text(encoding="utf-8"))
                    sel_list = mdata.get("selected_depots_list")
                    if isinstance(sel_list, list) and sel_list:
                        sel_set = {str(d) for d in sel_list}
                        filtered_recovered = {
                            did: mid for did, mid in recovered.items() if did in sel_set
                        }
                        if filtered_recovered:
                            recovered = filtered_recovered
                except Exception as meta_err:
                    logger.debug(tr('[UpdateCheck {0}] Could not filter recovered depots with metadata.json: {1}').format(appid, meta_err))

        # If recovered, write out the .depot file so subsequent checks are fast
        if recovered:
            try:
                depot_file.parent.mkdir(parents=True, exist_ok=True)
                with open(depot_file, "w", encoding="utf-8") as f:
                    for did, mid in sorted(recovered.items(), key=lambda x: int(x[0]) if x[0].isdigit() else x[0]):
                        f.write(f"{did}: {mid}\n")
                logger.info(tr('[UpdateCheck {0}] Successfully self-healed missing depot file with {1} depot(s): {2}').format(appid, len(recovered), recovered))
            except Exception as e:
                logger.warning(tr('[UpdateCheck {0}] Recovered depots but failed to persist {1}: {2}').format(appid, depot_file, e))

        return recovered

    def stop(self):
        """Stop the task"""
        logger.debug(tr("Stopping manifest check task"))
        self._is_running = False

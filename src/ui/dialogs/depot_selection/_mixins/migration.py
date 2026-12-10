"""Registration of the checked depots / DLC entitlements into AT0-M mode."""

import logging
from utils.i18n import tr

logger = logging.getLogger(__name__)


class MigrationMixin:
    """Move the game to AT0-M (Steam Native) plugin mode."""

    def _handle_move_to_atom_clicked(self):
        """Registers checked depots / DLC entitlements into SLSsteam AT0-M plugin mode."""
        selected_depots = self.get_selected_depots()
        checked_dlcs = self.get_selected_dlc_data()

        if not selected_depots and not checked_dlcs:
            from ui.dialogs.themed_message_box import ThemedMessageBox

            ThemedMessageBox.warning(
                self,
                tr("Nothing Selected"),
                tr("Please select at least one depot or DLC to register into AT0-M mode."),
            )
            return

        is_dlc_only = bool(getattr(self, "_dlc_only_mode", False))

        from ui.dialogs.themed_message_box import ThemedMessageBox
        from utils.plugin_games import can_use_atom_mode, migrate_game_to_atom

        can_atom, atom_err = can_use_atom_mode()
        if not can_atom:
            ThemedMessageBox.warning(
                self,
                tr("AT0-M Setup Incomplete"),
                tr('Cannot transition to AT0-M mode:\n\n{0}\n\nPlease check your AT0-M and SLSsteam configuration in Settings.').format(atom_err,),
            )
            return

        reply = ThemedMessageBox.question(
            self,
            tr("Move to AT0-M (Steam Native)"),
            tr("Are you sure you want to register '{0}' to AT0-M mode?\n\n• Mode: {1}\n• Depots / DLCs: {2} depot(s), {3} DLC entitlement(s)\n• SLSsteam config.yaml will be updated and reloaded.\n\nProceed with transition?").format(self.game_name, tr('DLC-Only (Only DLC AppIDs injected)') if is_dlc_only else tr('Full Game Install'), len(selected_depots), len(checked_dlcs)),
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.Yes,
        )
        if reply != ThemedMessageBox.StandardButton.Yes:
            return

        try:
            from utils.yaml.dlc import add_dlc_data_batch
            from utils.yaml_config_manager import get_user_config_path

            config_path = get_user_config_path()

            game_data = {
                "appid": str(self.app_id),
                "game_name": self.game_name,
                "selected_depots": selected_depots,
                "depots": self.depots or {},
                "is_dlc_only": is_dlc_only,
            }

            res = migrate_game_to_atom(
                game_data,
                auto_revert_goldberg=True,
                auto_revert_eos=True,
            )

            if not res.get("success"):
                ThemedMessageBox.critical(
                    self,
                    tr("AT0-M Transition Failed"),
                    tr("Failed to write the AT0-M configuration for '{0}':\n\n{1}\n\nNothing was changed. See the log for details.").format(self.game_name, res.get('error', 'Unknown error')),
                )
                return

            # If DLC data was selected, ensure DlcData is also injected
            if checked_dlcs and config_path and config_path.exists():
                add_dlc_data_batch(config_path, self.app_id, checked_dlcs)

            if is_dlc_only:
                from utils.settings import get_settings

                get_settings().setValue(f"dlc_only_mode/{self.app_id}", True)

            self._atom_registered = True
            self._config_written = True

            ThemedMessageBox.information(
                self,
                tr("AT0-M Registered"),
                tr("✓ Successfully transitioned '{0}' to AT0-M mode!\n\nPlease restart Steam now so Steam client can adopt the game files and update your library.\n\nAfter restarting, select your desired branch (Public/Beta/etc.) in Steam's library view.").format(self.game_name,),
            )
            super().accept()
        except Exception as exc:
            logger.error(tr('[DepotSelectionDialog] Could not move to AT0-M: {0}').format(exc), exc_info=True)
            ThemedMessageBox.critical(
                self,
                tr("AT0-M Transition Failed"),
                tr('Failed to register AT0-M configuration:\n\n{0}').format(exc,),
            )

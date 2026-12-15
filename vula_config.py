#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from vula_platform import (
    app_dir as _app_dir,
    log_upload_disabled_path as _log_upload_disabled_path,
)


def _load_env_file(env_file: Path) -> None:
    """Load simple KEY=VALUE pairs from .env into process environment."""
    if not env_file.exists():
        return
    try:
        with open(env_file, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception as e:
        print(f"Warning: failed to load .env file {env_file}: {e}")


APP_ROOT = Path(__file__).parent

def _read_app_version() -> tuple:
    vfile = APP_ROOT / "VERSION"
    try:
        raw = vfile.read_text(encoding="utf-8").strip()
        if raw:
            short = raw.lstrip("vV")
            return f"v{short}", short
    except Exception:
        pass
    return "v0.0.0-unknown", "0.0.0-unknown"


APP_VERSION, APP_VERSION_SHORT = _read_app_version()
API_BASE_URL = os.getenv("PRINTER_API_BASE_URL", "")
API_KEY = os.getenv("PRINTER_API_KEY", "")
DEFAULT_POS_POLL_INTERVAL_SECONDS = 5
DEFAULT_LABEL_LAYOUT = {
    "left_margin_dots": 30,
    "top_offset_dots":  0,
    "label_width_dots": 320,
    "barcode_narrow":   1,
    "barcode_wide":     2,
}

#: POS slip width, in characters per line at Font A (12 dots per character at
#: 203 dpi). 32 = 58 mm, 48 = 80 mm, 64 = 112 mm.
#:
#: Deliberately NOT raised to 48. No existing till has a pos_width_chars key in
#: settings.json, so a higher default would silently re-format every slip at
#: every deployment. Operators choose 80 mm in the POS slip layout dialog.
DEFAULT_SLIP_WIDTH_CHARS = 32

#: Hard bounds. Enforced at load (a hand-edited settings.json must not be able
#: to set 999 columns) and again in the layout dialog.
MIN_SLIP_WIDTH_CHARS = 24
MAX_SLIP_WIDTH_CHARS = 80
# Per-user state lives under vula_platform.app_dir():
#   Linux:   ~/.config/vula_print/
#   Windows: %APPDATA%\VulaPrint\
# vula_platform owns the platform decision; nothing here hard-codes a
# home-directory layout any more.
APP_CONFIG_FILE = _app_dir() / "settings.json"
APP_HISTORY_FILE = _app_dir() / "print_history.json"
APP_DB_FILE = _app_dir() / "print_jobs.db"

# Install-time hard-off for log upload (audit B.1 / M36). Written by
# install.sh --no-log-upload. Location is machine-scoped and owned by
# an administrator, so a standard user cannot silently re-enable
# uploads for a customer who declined them at install time:
#   Linux:   /etc/vula/log-upload-disabled          (root:root 0644)
#   Windows: %ProgramData%\Vula\log-upload-disabled (Administrators full,
#                                                     Users read)
# Removing it requires sudo / elevation.
LOG_UPLOAD_INSTALL_DISABLED_FILE = _log_upload_disabled_path()


def _install_log_upload_disabled() -> bool:
    """Check for the install-time log-upload opt-out flag.

    Audit N79: v1.1.875/v1.1.876 crashed the ENTIRE app on startup
    because Path.exists() raises PermissionError when the parent
    directory denies traversal — and /etc/vula is 0750 root:root.
    Every module that imports vula_config (vula_app, vula_http,
    vula_store, vula_log_uploader, everything) died at module load.
    The DB seed in install.sh failed with the same exception, so
    conn_1 was never written. A fresh client (Ubuntu, first install)
    was completely bricked: no app, no DB seed, no error visible to
    the operator beyond "app not opening."

    Two fixes applied together:
      1. install.sh now chmods /etc/vula to 0751 (traverse-only for
         non-root) so the .exists() call succeeds on well-behaved
         installs — the check works as intended.
      2. This try/except is defense-in-depth: if a future change
         reverts the perms, or a filesystem does something unusual,
         we default to "not disabled" instead of bricking the app.
         The UI toggle still governs log upload in that case.
    """
    try:
        return LOG_UPLOAD_INSTALL_DISABLED_FILE.exists()
    except OSError:
        # PermissionError is a subclass of OSError. If we can't stat
        # the file (unreadable parent dir, exotic fs, race), default
        # to "not disabled" — the UI toggle remains the authority.
        return False


LOG_UPLOAD_INSTALL_DISABLED = _install_log_upload_disabled()
MAX_STORE_CONNECTIONS = 4
PRINTER_ROLES = ("label", "pos_slip", "a4")


@dataclass
class StoreConnection:
    connection_id: str
    name: str
    api_base_url: str = ""
    api_key: str = ""
    printer_user_id: Optional[int] = None
    config_version: int = 0
    synced_config_version: int = 0
    # Registration print type as reported by /admin/api/printer-app/config
    # ("pos_slip" | "label" | "a4"). Empty until the first config fetch
    # succeeds, or when the server does not send it. Empty means "unknown"
    # and the connection polls every queue, exactly as it does today. Not
    # persisted: it is re-read from the server on every config fetch.
    print_type: str = ""

    pos_in_flight_ids: set = field(default_factory=set)
    pos_completion_retry_ids: set = field(default_factory=set)
    pos_eod_in_flight_ids: set = field(default_factory=set)
    pos_eod_completion_retry_ids: set = field(default_factory=set)

    pos_backoff_seconds: int = 1
    pos_backoff_until: float = 0.0
    # Wall-clock timestamp of the last EOD ensure-latest POST attempt
    # for this connection. POSPollWorker gates the POST on this —
    # otherwise every idle poll cycle (default 5s) hits the backend with
    # ensure-latest, i.e. 12 000 req/min at 1000-client scale. Not
    # persisted; hourly cadence across app restarts is acceptable.
    last_eod_ensure_at: float = 0.0

    last_status: str = "Not tested"
    last_connected: bool = False

    def is_configured(self) -> bool:
        return bool(self.api_base_url.strip() and self.api_key.strip())

    def to_settings_dict(self) -> Dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "name": self.name,
            "api_base_url": self.api_base_url,
            "api_key": self.api_key,
            "printer_user_id": self.printer_user_id,
        }

    @classmethod
    def from_settings_dict(cls, data: Dict[str, Any]) -> "StoreConnection":
        return cls(
            connection_id=data.get("connection_id") or f"conn_{uuid.uuid4().hex[:8]}",
            name=data.get("name") or "Store",
            api_base_url=(data.get("api_base_url") or "").strip(),
            api_key=(data.get("api_key") or "").strip(),
            printer_user_id=data.get("printer_user_id"),
        )

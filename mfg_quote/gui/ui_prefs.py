"""Fail-safe, atomic UTF-8 persistence for local UI preferences (config/ui_settings.json)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Optional

from mfg_quote import CONFIG_DIR
from mfg_quote.gui.styles import THEMES
from mfg_quote.updater import (
    DEFAULT_UPDATE_RELAY_URL,
    VALID_UPDATE_SOURCES,
    normalize_relay_url,
)

logger = logging.getLogger(__name__)

UI_SETTINGS_FILENAME = "ui_settings.json"
DEFAULT_THEME_ID = "dark_cad"


def _sanitize_relay_url(raw: object) -> str:
    if not isinstance(raw, str):
        return DEFAULT_UPDATE_RELAY_URL
    try:
        return normalize_relay_url(raw)
    except ValueError:
        return DEFAULT_UPDATE_RELAY_URL


def _sanitize_ignored_version(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64 or any(ord(ch) < 32 for ch in cleaned):
        return ""
    return cleaned


def _sanitize_active_db_path(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned:
        return ""
    if cleaned.startswith(("\\\\", "//", "\\/", "/\\")):
        return ""
    p = Path(cleaned)
    if p.drive.startswith(("\\\\", "//")):
        return ""
    return cleaned


@dataclass
class UiPrefs:
    """Persisted user-local UI layout, storage sync, and appearance preferences."""

    theme: str = DEFAULT_THEME_ID
    show_kpi_strip: bool = True
    show_log_drawer: bool = False
    sync_drawing_folder_docs: bool = True
    active_db_path: str = ""
    update_source: str = "auto"
    update_relay_url: str = DEFAULT_UPDATE_RELAY_URL
    auto_check_updates: bool = True
    include_prereleases: bool = False
    ignored_update_version: str = ""

    def sanitized(self) -> "UiPrefs":
        theme = self.theme if (isinstance(self.theme, str) and self.theme in THEMES) else DEFAULT_THEME_ID
        show_kpi = self.show_kpi_strip if isinstance(self.show_kpi_strip, bool) else True
        show_log = self.show_log_drawer if isinstance(self.show_log_drawer, bool) else False
        sync_docs = (
            self.sync_drawing_folder_docs
            if isinstance(self.sync_drawing_folder_docs, bool)
            else True
        )
        db_path = _sanitize_active_db_path(self.active_db_path)
        upd_src = (
            self.update_source
            if (isinstance(self.update_source, str) and self.update_source in VALID_UPDATE_SOURCES)
            else "auto"
        )
        upd_relay = _sanitize_relay_url(self.update_relay_url)
        auto_upd = self.auto_check_updates if isinstance(self.auto_check_updates, bool) else True
        inc_pre = self.include_prereleases if isinstance(self.include_prereleases, bool) else False
        ignored_ver = _sanitize_ignored_version(self.ignored_update_version)
        return UiPrefs(
            theme=theme,
            show_kpi_strip=show_kpi,
            show_log_drawer=show_log,
            sync_drawing_folder_docs=sync_docs,
            active_db_path=db_path,
            update_source=upd_src,
            update_relay_url=upd_relay,
            auto_check_updates=auto_upd,
            include_prereleases=inc_pre,
            ignored_update_version=ignored_ver,
        )


def ui_settings_path(config_dir: Optional[Path] = None) -> Path:
    """Resolve the local ui_settings.json path inside config_dir (defaults to CONFIG_DIR)."""
    return (config_dir or CONFIG_DIR) / UI_SETTINGS_FILENAME


def load_ui_prefs(config_dir: Optional[Path] = None) -> UiPrefs:
    """Load UI preferences safely; falls back to defaults on missing, corrupt, or invalid data."""
    target = ui_settings_path(config_dir)
    if not target.is_file():
        return UiPrefs()

    try:
        raw_text = target.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read UI settings from %s (%s); using defaults.", target, exc)
        return UiPrefs()

    if not isinstance(data, dict):
        logger.warning("Invalid UI settings root type in %s; using defaults.", target)
        return UiPrefs()

    raw_theme = data.get("theme", DEFAULT_THEME_ID)
    theme = raw_theme if (isinstance(raw_theme, str) and raw_theme in THEMES) else DEFAULT_THEME_ID

    raw_kpi = data.get("show_kpi_strip", True)
    show_kpi = raw_kpi if isinstance(raw_kpi, bool) else True

    raw_log = data.get("show_log_drawer", False)
    show_log = raw_log if isinstance(raw_log, bool) else False

    raw_sync = data.get("sync_drawing_folder_docs", True)
    sync_docs = raw_sync if isinstance(raw_sync, bool) else True

    db_path = _sanitize_active_db_path(data.get("active_db_path", ""))

    raw_upd_src = data.get("update_source", "auto")
    upd_src = (
        raw_upd_src
        if (isinstance(raw_upd_src, str) and raw_upd_src in VALID_UPDATE_SOURCES)
        else "auto"
    )
    upd_relay = _sanitize_relay_url(data.get("update_relay_url", DEFAULT_UPDATE_RELAY_URL))

    raw_auto_upd = data.get("auto_check_updates", True)
    auto_upd = raw_auto_upd if isinstance(raw_auto_upd, bool) else True

    raw_inc_pre = data.get("include_prereleases", False)
    inc_pre = raw_inc_pre if isinstance(raw_inc_pre, bool) else False

    ignored_ver = _sanitize_ignored_version(data.get("ignored_update_version", ""))

    return UiPrefs(
        theme=theme,
        show_kpi_strip=show_kpi,
        show_log_drawer=show_log,
        sync_drawing_folder_docs=sync_docs,
        active_db_path=db_path,
        update_source=upd_src,
        update_relay_url=upd_relay,
        auto_check_updates=auto_upd,
        include_prereleases=inc_pre,
        ignored_update_version=ignored_ver,
    )


def save_ui_prefs(prefs: UiPrefs, config_dir: Optional[Path] = None) -> Optional[Path]:
    """Atomically write validated UI preferences as UTF-8 JSON; returns None on I/O failure."""
    clean = prefs.sanitized()
    target = ui_settings_path(config_dir)
    payload = json.dumps(
        {
            "theme": clean.theme,
            "show_kpi_strip": clean.show_kpi_strip,
            "show_log_drawer": clean.show_log_drawer,
            "sync_drawing_folder_docs": clean.sync_drawing_folder_docs,
            "active_db_path": clean.active_db_path,
            "update_source": clean.update_source,
            "update_relay_url": clean.update_relay_url,
            "auto_check_updates": clean.auto_check_updates,
            "include_prereleases": clean.include_prereleases,
            "ignored_update_version": clean.ignored_update_version,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    tmp_path: Optional[Path] = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(
            prefix=".ui_settings_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    except OSError as exc:
        logger.warning("Failed to save UI settings to %s: %s", target, exc)
        return None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

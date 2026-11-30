"""Public entry point for AppData path helpers (todos / history / state / uploads).

AppData is the process-memory area of the three-zone path split (agent /
workspace / AppData).  The implementation stays in ``psi_agent._appdata``,
which is a leaf module on purpose so Session and Gateway can both import it
without a cycle; this module is the supported name for product lines.
"""

from __future__ import annotations

from psi_agent._appdata import (
    UploadRecord,
    appdata_history_path,
    appdata_schedule_approvals_path,
    appdata_state_dir,
    appdata_state_latest_path,
    appdata_todo_path,
    appdata_todo_segments_path,
    appdata_ui_prefs_path,
    appdata_uploads_path,
    is_authorized_upload,
    is_upload_path,
    iter_upload_records,
    legacy_history_path,
    legacy_state_dir,
    legacy_state_latest_path,
    legacy_todo_path,
    legacy_upload_disposition,
    parse_upload_record,
    resolve_appdata_root,
    resolve_history_read_path,
    resolve_state_read_path,
    resolve_todo_read_path,
    upload_record_for_path,
    uploads_root_dir,
    verify_upload_bytes,
)

__all__ = [
    "UploadRecord",
    "appdata_history_path",
    "appdata_schedule_approvals_path",
    "appdata_state_dir",
    "appdata_state_latest_path",
    "appdata_todo_path",
    "appdata_todo_segments_path",
    "appdata_ui_prefs_path",
    "appdata_uploads_path",
    "is_authorized_upload",
    "is_upload_path",
    "iter_upload_records",
    "legacy_history_path",
    "legacy_state_dir",
    "legacy_state_latest_path",
    "legacy_todo_path",
    "legacy_upload_disposition",
    "parse_upload_record",
    "resolve_appdata_root",
    "resolve_history_read_path",
    "resolve_state_read_path",
    "resolve_todo_read_path",
    "upload_record_for_path",
    "uploads_root_dir",
    "verify_upload_bytes",
]

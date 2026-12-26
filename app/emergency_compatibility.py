from __future__ import annotations

import os
from typing import Any

from rem_card.app.emergency_metadata import EmergencySessionMetadata
from rem_card.app.emergency_paths import active_base_snapshot_path
from rem_card.app.emergency_validation import (
    SnapshotValidationResult,
    compatible_emergency_schema,
    emergency_storage_compatible,
    snapshot_matches_metadata,
    validate_medical_db_snapshot,
)
from rem_card.app.startup_db_guard import _compare_client_versions
from rem_card.app.version import APP_VERSION


SUPPORTED_EMERGENCY_METADATA_SCHEMA_VERSION = 1


def remote_schema_compatible(
    root: str, session: EmergencySessionMetadata, remote: SnapshotValidationResult,
) -> bool:
    recorded = int(session.schema_version or 0)
    if recorded == remote.schema_version:
        return emergency_storage_compatible(remote)
    # Resolve a legacy number against the frozen local base, never against
    # the current operblock migrations on a possibly upgraded server.
    sid = session.emergency_session_id
    if not sid or sid in (".", "..") or os.path.basename(sid) != sid:
        return False
    path = active_base_snapshot_path(root, sid)
    if not session.base_snapshot_hash or os.path.normcase(path) != os.path.normcase(session.base_snapshot_path):
        return False
    base = validate_medical_db_snapshot(path)
    return (
        snapshot_matches_metadata(base, recorded, session.base_snapshot_hash)
        and compatible_emergency_schema(base, remote)
    )


def emergency_metadata_compatibility_error(
    metadata: Any,
    *,
    current_app_version: str = APP_VERSION,
    supported_metadata_schema_version: int = SUPPORTED_EMERGENCY_METADATA_SCHEMA_VERSION,
) -> str:
    try:
        metadata_schema_version = int(getattr(metadata, "metadata_schema_version", 1) or 1)
    except (TypeError, ValueError):
        return "emergency metadata schema version is invalid"
    if metadata_schema_version > int(supported_metadata_schema_version or 1):
        return "emergency metadata schema version is newer than current client"

    metadata_app_version = str(getattr(metadata, "app_version", "") or "").strip()
    if metadata_app_version and _compare_client_versions(str(current_app_version or ""), metadata_app_version) < 0:
        return "emergency metadata app_version is newer than current client"
    return ""


def emergency_metadata_compatible(metadata: Any, *, current_app_version: str = APP_VERSION) -> bool:
    return not emergency_metadata_compatibility_error(metadata, current_app_version=current_app_version)

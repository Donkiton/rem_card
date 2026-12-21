from __future__ import annotations

from typing import Any


class SyncCoordinator:
    FULL_REFRESH_REASONS = {
        "gap_detected",
        "cursor_moved_backwards",
        "empty_change_rows",
        "partial_change_rows",
        "recovery",
        "manual_refresh",
    }

    FULL_REFRESH_SOURCE_PREFIXES = (
        "manual_refresh:",
        "database_rotation",
    )

    ENTITY_SCOPES = {
        "orders": {"orders", "balance"},
        "administrations": {"orders", "administrations", "balance"},
        "vitals": {"vitals"},
        "vital_settings": {"vitals"},
        "fluids": {"balance"},
        "diet_plan": {"diet"},
        "diet_plan_versions": {"diet", "balance"},
        "oral_intake_events": {"diet", "balance"},
        "diet_templates": {"diet"},
        "beds": {"beds", "patient_header"},
        "admissions": {"beds", "patient_header"},
        "patients": {"beds", "patient_header"},
        "patient_status_events": {"patient_status", "patient_header", "vitals", "balance"},
        "ivl_episodes": {"ivl"},
        "clinical_events": {"ivl"},
        "devices": {"ivl"},
        "respiratory_support": {"ivl"},
        "procedures": {"procedures"},
        "procedure_consents": {"procedures"},
        "procedure_cvc": {"procedures"},
        "procedure_lumbar_puncture": {"procedures"},
        "procedure_transfusion": {"procedures"},
        "lab_orders": {"lab_orders"},
        "drug_catalog": {"orders", "settings"},
        "drugs": {"orders", "settings"},
        "drug_groups": {"orders", "settings"},
        "dosage_forms": {"orders", "settings"},
        "administration_routes": {"orders", "settings"},
        "solvents": {"orders", "settings"},
        "order_templates": {"orders", "settings"},
        "lab_analysis": {"lab_orders", "settings"},
        "lab_analysis_templates": {"lab_orders", "settings"},
        "lab_materials": {"lab_orders", "settings"},
        "doctors": {"print", "settings"},
        "display_settings": {"display", "settings"},
        "background_settings": {"display", "settings"},
        "ui_backgrounds": {"display", "settings"},
        "style_settings": {"display", "settings"},
        "print_settings": {"print", "settings"},
        "print_templates": {"print", "settings"},
        "app_settings": {"display", "print", "settings"},
        "operations": {"patient_header"},
        "transfusions": {"balance"},
    }

    SOURCE_PREFIX_SCOPES = {
        "orders_": {"orders", "balance"},
        "doctor_order_mark:": {"orders", "administrations", "balance"},
        "nurse_order_mark:": {"orders", "administrations", "balance"},
        "nurse_order_panel_mark:": {"orders", "administrations", "balance"},
        "fluid": {"balance"},
        "balance": {"balance"},
        "diet": {"diet"},
        "oral_intake": {"diet", "balance"},
        "status_": {"patient_status", "patient_header", "vitals", "balance"},
        "doctor_create_empty_card:": {"vitals", "patient_header", "balance"},
        "ivl": {"ivl"},
        "vent": {"ivl"},
        "procedure": {"procedures"},
        "lab_order": {"lab_orders"},
        "patient_bed": {"beds", "patient_header"},
        "archive_": {"beds", "patient_header"},
        "emergency_notice": {"emergency_notice"},
    }

    VITALS_SNAPSHOT_SCOPES = {
        "vitals",
        "patient_header",
        "patient_status",
        "beds",
    }

    @classmethod
    def classify(cls, payload: dict[str, Any]) -> dict[str, Any]:
        result = dict(payload or {})
        changed_entities = cls._changed_entities(result)
        force_sources = cls._force_sources(result)
        scopes = cls._scopes_for_entities(changed_entities)
        scopes.update(cls._scopes_for_sources(force_sources))

        reason = str(result.get("reason") or "")
        gap_detected = bool(result.get("gap_detected"))
        forced = bool(result.get("forced"))
        explicit_full_refresh_source = any(
            source.startswith(cls.FULL_REFRESH_SOURCE_PREFIXES)
            for source in force_sources
        )

        full_refresh_required = (
            gap_detected
            or reason in cls.FULL_REFRESH_REASONS
            or (forced and explicit_full_refresh_source)
        )
        vitals_snapshot_required = full_refresh_required or bool(scopes.intersection(cls.VITALS_SNAPSHOT_SCOPES))
        card_snapshot_required = full_refresh_required

        result["sync_actions"] = {
            "changed_entities": sorted(changed_entities),
            "scopes": sorted(scopes),
            "full_refresh_required": bool(full_refresh_required),
            "card_snapshot_required": bool(card_snapshot_required),
            "vitals_snapshot_required": bool(vitals_snapshot_required),
            "orders_refresh": bool(full_refresh_required or scopes.intersection({"orders", "administrations"})),
            "diet_refresh": bool(full_refresh_required or "diet" in scopes),
            "balance_refresh": bool(full_refresh_required or "balance" in scopes),
            "beds_refresh": bool(full_refresh_required or "beds" in scopes),
            "patient_header_refresh": bool(full_refresh_required or "patient_header" in scopes),
            "emergency_notice_refresh": bool(full_refresh_required or "emergency_notice" in scopes),
            "status_refresh": bool(full_refresh_required or "patient_status" in scopes),
            "ivl_refresh": bool(full_refresh_required or "ivl" in scopes),
            "procedures_refresh": bool(full_refresh_required or "procedures" in scopes),
            "lab_orders_refresh": bool(full_refresh_required or "lab_orders" in scopes),
            "settings_refresh": bool("settings" in scopes),
            "display_refresh": bool("display" in scopes),
            "print_refresh": bool("print" in scopes),
        }
        return result

    @staticmethod
    def _changed_entities(payload: dict[str, Any]) -> set[str]:
        entities = {
            str(entity)
            for entity in (payload.get("changed_entities") or [])
            if entity is not None and str(entity)
        }
        if entities:
            return entities
        return {
            str(change.get("entity_name") or "")
            for change in (payload.get("changes") or [])
            if change.get("entity_name")
        }

    @staticmethod
    def _force_sources(payload: dict[str, Any]) -> list[str]:
        sources: list[str] = []
        raw_many = payload.get("force_sources") or []
        if isinstance(raw_many, (list, tuple, set)):
            sources.extend(str(item) for item in raw_many if item)
        raw_one = payload.get("force_source")
        if raw_one:
            sources.append(str(raw_one))
        return list(dict.fromkeys(sources))

    @classmethod
    def _scopes_for_entities(cls, entities: set[str]) -> set[str]:
        scopes: set[str] = set()
        for entity in entities:
            scopes.update(cls.ENTITY_SCOPES.get(entity, set()))
        return scopes

    @classmethod
    def _scopes_for_sources(cls, sources: list[str]) -> set[str]:
        scopes: set[str] = set()
        for source in sources:
            for prefix, mapped_scopes in cls.SOURCE_PREFIX_SCOPES.items():
                if source.startswith(prefix):
                    scopes.update(mapped_scopes)
        return scopes


def orders_notification_cursor(payload, admission_id):
    """Only an unambiguous change window can match a confirmed full orders read."""
    if (payload.get("gap_detected") or payload.get("reason")
            or (payload.get("sync_actions") or {}).get("full_refresh_required")):
        return 0
    sources = SyncCoordinator._force_sources(payload)
    if payload.get("forced"):
        if not sources or any(source != f"orders_finalize:{admission_id}" for source in sources):
            return 0
    elif sources or payload.get("scope") != "global" or "previous_change_id" not in payload:
        return 0
    changes = payload.get("changes") or []
    if not changes or not SyncCoordinator._changed_entities(payload).issubset({"orders", "administrations"}):
        return 0
    try:
        cursor = int(payload.get("last_change_id") or 0)
        previous = int(payload.get("previous_change_id"))
        if previous < 0 or cursor - previous != len(changes):
            return 0
        for expected, change in enumerate(changes, previous + 1):
            if (change.get("entity_name") not in {"orders", "administrations"}
                    or int(change.get("admission_id") or 0) != admission_id
                    or int(change.get("id") or 0) != expected or change.get("settings_change")):
                return 0
        return cursor
    except (TypeError, ValueError, OverflowError):
        return 0

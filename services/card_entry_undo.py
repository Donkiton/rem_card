"""Select and reverse a confirmed chart entry using the shared medical audit."""

import json
from datetime import datetime

from .concurrency import DataConflictError
from .vital_undo import VITAL_FIELDS


class UndoSelectionChanged(DataConflictError):
    """The displayed choice must be confirmed again."""


_UNDO_AUTHOR = "card_undo"
_VITAL_LABELS = dict(zip(VITAL_FIELDS, ("САД", "ДАД", "Пульс", "Температура", "SpO₂", "ЧДД", "ЦВД")))
_OUTPUT_LABELS = {
    "urine": "Диурез", "drain_output": "Дренажи", "ng_output": "Зонд",
    "stool": "Стул", "other_output": "Прочее выведение",
}
_ORAL_LABELS = {
    "event_time": "Время", "amount_ml": "Объём, мл", "entry_kind": "Вид записи",
    "meal_name": "Приём пищи", "note": "Примечание",
    "planned_item_key": "Пункт плана", "plan_version_id": "Версия плана",
}
_SECTIONS = {
    "vitals": (_VITAL_LABELS, VITAL_FIELDS),
    "fluids": (_OUTPUT_LABELS, (*_OUTPUT_LABELS, "iv_input", "oral_input", "food")),
    "oral_intake_events": (_ORAL_LABELS, (*_ORAL_LABELS, "shift_start", "action_id")),
}


def preview_card_entry_undo(db, admission_id, table):
    return db.run_read_operation(
        lambda cursor: _select_entry(cursor, admission_id, table), source="chart_undo_preview",
    )


def _select_entry(cursor, admission_id, table):
    labels, row_fields = _SECTIONS[table]
    oral = table == "oral_intake_events"
    revision_key = "version" if oral else "revision"
    time_key = "event_time" if oral else "datetime"
    changed = " OR ".join(
        f"json_extract(a.before_json, '$.{field}') IS NOT json_extract(a.after_json, '$.{field}')"
        for field in labels
    )
    if table == "vitals":
        added = " OR ".join(f"json_extract(a.after_json, '$.{field}') IS NOT NULL" for field in labels)
        source = ""
    elif table == "fluids":
        added = "1"
        # 'balance' identifies the hourly-output writer for both UI roles.
        source = "AND a.changed_by = 'balance'"
    else:
        added = "1"
        source = ""

    watermark = cursor.execute(
        "SELECT MAX(id) FROM medical_audit_log WHERE admission_id = ? AND table_name = ?",
        (admission_id, table),
    ).fetchone()[0]
    entry = cursor.execute(
        f"""
        SELECT a.* FROM medical_audit_log AS a
        LEFT JOIN {table} AS live ON live.id = a.row_id AND live.admission_id = a.admission_id
        WHERE a.admission_id = ? AND a.table_name = ?
          AND a.changed_by IS NOT ? AND a.changed_by IS NOT ?
          {source}
          AND ((live.id IS NOT NULL AND (
                    (a.action_type = 'insert' AND ({added}))
                    OR (a.action_type = 'update' AND ({changed}))))
               OR (live.id IS NULL AND a.action_type = 'undoable_delete' AND NOT EXISTS (
                    SELECT 1 FROM medical_audit_log AS newer
                    WHERE newer.table_name = a.table_name AND newer.row_id = a.row_id AND newer.id > a.id
                      AND newer.action_type IN ('insert', 'update', 'delete')
               )))
          AND NOT EXISTS (
              SELECT 1 FROM medical_audit_log AS undone
              WHERE undone.operation_id = a.operation_id AND undone.action_type = 'undo'
          )
          AND NOT EXISTS (
              SELECT 1 FROM medical_audit_log AS legacy
              WHERE legacy.table_name = a.table_name AND legacy.row_id = a.row_id AND legacy.id > a.id
                AND legacy.changed_by IN ('vital_undo', 'balance_undo') AND legacy.action_type = 'update'
          )
        ORDER BY a.id DESC LIMIT 1
        """,
        (admission_id, table, _UNDO_AUTHOR, "vital_undo"),
    ).fetchone()
    if entry is None:
        return None

    before = json.loads(entry["before_json"]) if entry["before_json"] else None
    deleting = entry["action_type"] == "undoable_delete"
    if deleting:
        when = datetime.fromisoformat(before[time_key]).strftime("%d.%m.%Y %H:%M")
        return {
            "token": (entry["operation_id"], watermark), "row_id": entry["row_id"],
            "description": f"{when}\nОбъём: {_value(before['amount_ml'])} мл",
            "before": before, "current": None,
        }
    after = json.loads(entry["after_json"])
    fields = tuple(field for field in row_fields if before is None or before[field] != after[field])
    live = cursor.execute(
        f"SELECT * FROM {table} WHERE id = ? AND admission_id = ?", (entry["row_id"], admission_id)
    ).fetchone()
    latest = cursor.execute(
        """
        SELECT after_json FROM medical_audit_log
        WHERE table_name = ? AND row_id = ? AND action_type IN ('insert', 'update', 'delete')
        ORDER BY id DESC LIMIT 1
        """,
        (table, entry["row_id"]),
    ).fetchone()
    current = json.loads(latest["after_json"]) if latest and latest["after_json"] else {}
    checked_fields = row_fields if before is None else fields
    if (
        any(live[field] != current.get(field) for field in (*row_fields, time_key, revision_key))
        or any(live[field] != after[field] for field in (*checked_fields, time_key))
    ):
        raise DataConflictError("Запись изменилась. Отмена по истории недоступна, обновите карту.")

    display_fields = tuple(field for field in fields if field in labels)
    if before is None:
        empty = (None, "") if table != "fluids" else (None, 0)
        display_fields = tuple(field for field in display_fields if after[field] not in empty)
    details = [
        f"{labels[field]}: {_value(after[field])}" + (
            f" → {_value(before[field])}" if before is not None else ""
        )
        for field in (display_fields or tuple(labels))
    ]
    when = datetime.fromisoformat(after[time_key]).strftime("%d.%m.%Y %H:%M")
    return {
        "token": (entry["operation_id"], watermark),
        "description": f"{when}\n" + "\n".join(details),
        "row_id": entry["row_id"],
        "before": before,
        "current": dict(live),
        "fields": fields,
        "revision_key": revision_key,
    }


def _value(value):
    if value is None:
        return "—"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def undo_card_entry(db, admission_id, table, token, actor):
    with db.remcard_transaction(source="chart_undo") as cursor:
        operation_id, watermark = token
        latest_id = cursor.execute(
            "SELECT MAX(id) FROM medical_audit_log WHERE admission_id = ? AND table_name = ?",
            (admission_id, table),
        ).fetchone()[0]
        if latest_id != watermark:
            raise UndoSelectionChanged("Данные изменились во время подтверждения.")
        entry = _select_entry(cursor, admission_id, table)
        if entry is None or entry["token"][0] != operation_id:
            raise UndoSelectionChanged("Данные изменились во время подтверждения.")
        before = entry["before"]
        current = entry["current"]
        row_id = entry["row_id"]
        if current is None:
            _restore_deleted_fact(cursor, before)
        else:
            _reverse_live_entry(cursor, table, entry)
        restored = cursor.execute(
            f"SELECT * FROM {table} WHERE id = ? AND admission_id = ?", (row_id, admission_id)
        ).fetchone()
        cursor.execute(
            """
            INSERT INTO medical_audit_log (
                operation_id, table_name, row_id, admission_id, action_type, changed_by, before_json, after_json
            ) VALUES (?, ?, ?, ?, 'undo', ?, ?, ?)
            """,
            (operation_id, table, row_id, admission_id, actor,
             json.dumps(current) if current is not None else None,
             json.dumps(dict(restored)) if restored is not None else None),
        )


def _reverse_live_entry(cursor, table, entry):
    before, current = entry["before"], entry["current"]
    revision = entry["revision_key"]
    predicate = f" WHERE id = ? AND admission_id = ? AND {revision} IS ?"
    identity = (current["id"], current["admission_id"], current[revision])
    if before is None:
        cursor.execute(f"DELETE FROM {table}" + predicate, identity)
    else:
        fields = entry["fields"]
        assignments = ", ".join(f"{field} = ?" for field in fields)
        cursor.execute(
            f"UPDATE {table} SET {assignments}, {revision} = COALESCE({revision}, 0) + 1,"
            " last_modified_by = ?, updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')" + predicate,
            (*[before[field] for field in fields], _UNDO_AUTHOR, *identity),
        )
    if cursor.rowcount != 1:
        raise UndoSelectionChanged("Данные изменились во время подтверждения.")


def _restore_deleted_fact(cursor, before):
    fields = ("id", "admission_id", *_SECTIONS["oral_intake_events"][1])
    cursor.execute(
        f"INSERT INTO oral_intake_events ({', '.join(fields)}, version, last_modified_by, updated_at)"
        f" VALUES ({', '.join('?' for _ in fields)}, ?, ?, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))",
        (*[before[field] for field in fields], int(before["version"] or 0) + 1, _UNDO_AUTHOR),
    )

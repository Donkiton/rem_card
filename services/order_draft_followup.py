"""Reconcile a later order draft with the exact result of an earlier save."""

from copy import deepcopy
from datetime import datetime

from rem_card.data.dto.remcard_dto import AdministrationDTO
from rem_card.services.order_service import OrderService


def administration_from_row(rd: dict) -> AdministrationDTO:
    planned_dt = datetime.fromisoformat(rd['planned_time'])
    actual_raw = rd.get('actual_time')
    actual_dt = datetime.fromisoformat(actual_raw) if actual_raw else None
    return AdministrationDTO(
        id=rd['id'],
        order_id=rd['order_id'],
        chain_id=rd.get('chain_id'),
        big_chain_id=rd.get('big_chain_id'),
        cell_role=rd['cell_role'],
        planned_time=planned_dt,
        actual_time=actual_dt,
        performer_id=rd.get('performer_id'),
        status=rd['status'],
        version=rd.get('version', 0) or 0,
        is_committed=rd.get('is_committed', 0),
        comment=rd.get('comment') or "",
        volume_ml=rd.get('volume_ml', 0.0),
        updated_at=rd.get('updated_at'),
        last_modified_by=rd.get('last_modified_by')
    )


def visible_draft_orders(payload):
    deleted = set(payload["deleted_order_ids"])
    return [order for order in payload["orders"] if order.id not in deleted]


def draft_cell_shape(admin):
    shape = OrderService._draft_admin_shape(admin)
    return None if shape is None or shape[0] == "deleted" else shape


def draft_changes_after_submission(submitted, orders, admin_map):
    old_admins = submitted["admin_map"]
    keys = {
        key for key in old_admins.keys() | admin_map.keys()
        if draft_cell_shape(old_admins.get(key)) != draft_cell_shape(admin_map.get(key))
    }
    return orders != visible_draft_orders(submitted), keys


def rebase_followup_draft(submitted, desired, projection, ids):
    """Apply edits made after submission to the version confirmed by that write."""
    visible = visible_draft_orders(desired)
    changed_orders, changed_cells = draft_changes_after_submission(submitted, visible, desired["admin_map"])
    committed = {order.id: order for order in projection["orders"]}
    submitted_orders = {order.id: order for order in visible_draft_orders(submitted)}
    admins = {
        OrderService._draft_admin_key(row["order_id"], row["planned_time"]): administration_from_row(row)
        for row in projection["admin_rows"]
    }
    baseline = dict(admins)
    written = set(projection["written_admin_keys"])
    saved_chains = {}
    for key, old in submitted["admin_map"].items():
        saved = admins.get((ids.get(key[0], key[0]), key[1]))
        if (
            saved and saved.big_chain_id
            and str(old.big_chain_id or "").startswith(("optimistic:", "local-copy:"))
        ):
            saved_chains[(key[0], old.big_chain_id)] = saved.big_chain_id

    orders = []
    seen_ids = set()
    for order in visible:
        order_id = ids.get(order.id, order.id)
        saved = committed.get(order_id)
        if saved is not None and order == submitted_orders.get(order.id):
            orders.append(deepcopy(saved))
        else:
            updated = deepcopy(order)
            updated.id = order_id
            if saved is not None:
                updated.revision = saved.revision
            orders.append(updated)
        seen_ids.add(order_id)
    deleted = set(committed).difference(seen_ids)
    dirty = set()
    for old_key in changed_cells:
        key = (ids.get(old_key[0], old_key[0]), old_key[1])
        if key[0] not in seen_ids:
            continue
        admin = desired["admin_map"].get(old_key)
        if draft_cell_shape(admin) is None:
            admins.pop(key, None)
        else:
            admin = deepcopy(admin)
            admin.order_id = key[0]
            admin.big_chain_id = saved_chains.get((old_key[0], admin.big_chain_id), admin.big_chain_id)
            admins[key] = admin
        dirty.add(key)
        if key not in written:
            # The first save only authorizes replacing the versions it wrote.
            prior = submitted["baseline_admin_map"].get(old_key)
            if prior is None:
                baseline.pop(key, None)
            else:
                baseline[key] = prior

    return {
        "orders": orders + [committed[order_id] for order_id in sorted(deleted)],
        "deleted_order_ids": tuple(sorted(deleted)),
        "admin_map": {key: value for key, value in admins.items() if key[0] in seen_ids},
        "dirty_admin_keys": tuple(sorted(dirty)),
        "baseline_admin_map": baseline,
        "expected_revisions": {order_id: order.revision for order_id, order in committed.items()},
        "expected_active_order_ids": tuple(sorted(committed)),
    }, changed_orders

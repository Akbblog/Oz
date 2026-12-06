"""Manage the stages of a private CRM pipeline without losing its records."""

from __future__ import annotations

from typing import Any, Dict

from .common import CRMError, begin_write, chunks, clean_text, db_ts, fetch_all, fetch_one, for_update, invalid, new_id, not_found, placeholders, utcnow
from .records import add_event
from .workspace import stage_api, stages


def _lock(cur, ws):
    pipe = fetch_one(cur, "SELECT id FROM crm_pipelines WHERE id = ? AND workspace_id = ?" + for_update(),
                     (ws["pipeline_id"], ws["id"]))
    if pipe is None:
        raise not_found()


def _ordered(cur, ws):
    return stages(cur, ws["id"], ws["pipeline_id"])


def _find(cur, ws, stage_id):
    row = fetch_one(cur, "SELECT id, stage_key, name, position, outcome_kind, active FROM crm_stages "
                    "WHERE id = ? AND workspace_id = ? AND pipeline_id = ? AND active = 1",
                    (stage_id, ws["id"], ws["pipeline_id"]))
    if row is None:
        raise not_found()
    return row


def _compact(cur, ws):
    for position, stage in enumerate(_ordered(cur, ws)):
        cur.execute("UPDATE crm_stages SET position = ? WHERE id = ? AND workspace_id = ?",
                    (position, stage["id"], ws["id"]))


def list_stages(conn, ws):
    cur = conn.cursor()
    result = []
    for stage in _ordered(cur, ws):
        count = fetch_one(cur, "SELECT COUNT(*) AS n FROM crm_records WHERE workspace_id = ? AND stage_id = ?",
                          (ws["id"], stage["id"]))
        dependent = fetch_one(cur, "SELECT COUNT(*) AS n FROM crm_records "
                              "WHERE workspace_id = ? AND (stage_id = ? OR last_open_stage_id = ?)",
                              (ws["id"], stage["id"], stage["id"]))
        result.append({**stage_api(stage), "record_count": int(count["n"]), "dependent_count": int(dependent["n"])})
    return {"stages": result}


def create(conn, ws, body: Dict[str, Any]):
    name = clean_text(body.get("name"), "Stage name", 120, required=True)
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        current = _ordered(cur, ws)
        if len(current) >= 20:
            raise invalid("A pipeline can have at most 20 stages.")
        if any(s["name"].casefold() == name.casefold() for s in current):
            raise CRMError(409, "A stage with that name already exists.", "duplicate_stage")
        won = next((s for s in current if s["outcome_kind"] == "won"), None)
        position = int(won["position"]) if won else len(current)
        stage_id = new_id()
        cur.execute("INSERT INTO crm_stages (id, workspace_id, pipeline_id, stage_key, name, position, outcome_kind, active, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'open', 1, ?)",
                    (stage_id, ws["id"], ws["pipeline_id"], "custom_" + stage_id.replace("-", "")[:32], name,
                     position, db_ts(utcnow())))
        # New open stage sits immediately before Won.
        order = [s["id"] for s in current if s["outcome_kind"] != "won"] + [stage_id]
        if won:
            order.append(won["id"])
        for i, sid in enumerate(order):
            cur.execute("UPDATE crm_stages SET position = ? WHERE id = ?", (i, sid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return list_stages(conn, ws)


def rename(conn, ws, stage_id: str, body: Dict[str, Any]):
    name = clean_text(body.get("name"), "Stage name", 120, required=True)
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        _find(cur, ws, stage_id)
        if any(s["id"] != stage_id and s["name"].casefold() == name.casefold() for s in _ordered(cur, ws)):
            raise CRMError(409, "A stage with that name already exists.", "duplicate_stage")
        cur.execute("UPDATE crm_stages SET name = ? WHERE id = ? AND workspace_id = ?", (name, stage_id, ws["id"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return list_stages(conn, ws)


def reorder(conn, ws, body: Dict[str, Any]):
    ids = body.get("stage_ids")
    if not isinstance(ids, list) or any(not isinstance(s, str) for s in ids):
        raise invalid("stage_ids must be an ordered list of stage IDs.")
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        current = _ordered(cur, ws)
        if len(ids) != len(current) or set(ids) != {s["id"] for s in current}:
            raise CRMError(409, "The stages changed. Reload and try again.", "stages_changed")
        won = next((s for s in current if s["outcome_kind"] == "won"), None)
        if won and ids[-1] != won["id"]:
            raise invalid("Won must remain the last stage.")
        for i, sid in enumerate(ids):
            cur.execute("UPDATE crm_stages SET position = ? WHERE id = ? AND workspace_id = ?", (i, sid, ws["id"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return list_stages(conn, ws)


def delete(conn, ws, user, stage_id: str, body: Dict[str, Any]):
    replacement_id = body.get("replacement_stage_id")
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        stage = _find(cur, ws, stage_id)
        if stage["outcome_kind"] == "won":
            raise invalid("Won is required and cannot be deleted.")
        others = [s for s in _ordered(cur, ws) if s["id"] != stage_id and s["outcome_kind"] == "open"]
        if not others:
            raise invalid("Keep at least one open stage.")
        records = fetch_all(cur, "SELECT id, stage_id, last_open_stage_id FROM crm_records "
                            "WHERE workspace_id = ? AND (stage_id = ? OR last_open_stage_id = ?)",
                            (ws["id"], stage_id, stage_id))
        if records:
            if not isinstance(replacement_id, str) or replacement_id not in {s["id"] for s in others}:
                raise invalid("Choose another open stage to receive these records.")
            now = utcnow()
            now_s = db_ts(now)
            for record in records:
                cur.execute("UPDATE crm_records SET stage_id = ?, last_open_stage_id = ?, updated_at = ?, version = version + 1 "
                            "WHERE id = ? AND workspace_id = ?",
                            (replacement_id if record["stage_id"] == stage_id else record["stage_id"],
                             replacement_id if record["last_open_stage_id"] == stage_id else record["last_open_stage_id"],
                             now_s, record["id"], ws["id"]))
                changed_current = record["stage_id"] == stage_id
                add_event(cur, ws["id"], record["id"], user["id"],
                          "stage_changed" if changed_current else "updated",
                          {"stage_id" if changed_current else "last_open_stage_id": stage_id},
                          {"stage_id" if changed_current else "last_open_stage_id": replacement_id,
                           "reason": "stage_deleted"}, now)
        cur.execute("UPDATE crm_stages SET active = 0 WHERE id = ? AND workspace_id = ?", (stage_id, ws["id"]))
        _compact(cur, ws)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"moved_records": len(records), **list_stages(conn, ws)}


def move_all(conn, ws, user, stage_id: str, body: Dict[str, Any]):
    """Move every record the board shows in one stage to another stage.

    The same records as `clear`: open and not archived. Each one is changed
    exactly as if it had been moved alone (history entry included), so a move
    to Won marks them won and remembers the stage they came from.
    """
    target_id = body.get("to_stage_id")
    if not isinstance(target_id, str) or not target_id:
        raise invalid("to_stage_id is required.")
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        stage = _find(cur, ws, stage_id)
        if stage["outcome_kind"] == "won":
            raise invalid("Won records cannot be moved together. Reopen a record to move it.")
        if target_id == stage_id:
            raise invalid("Choose a different stage.")
        target = next((s for s in _ordered(cur, ws) if s["id"] == target_id), None)
        if target is None:
            raise invalid("Choose another stage of this pipeline.")
        to_won = target["outcome_kind"] == "won"
        rows = fetch_all(cur, "SELECT id FROM crm_records WHERE workspace_id = ? AND stage_id = ? "
                         "AND outcome = 'open' AND archived_at IS NULL" + for_update(), (ws["id"], stage_id))
        ids = [r["id"] for r in rows]
        now = utcnow()
        now_s = db_ts(now)
        for part in chunks(ids, 200):
            marks = placeholders(len(part))
            if to_won:
                cur.execute("UPDATE crm_records SET stage_id = ?, last_open_stage_id = ?, outcome = 'won', closed_at = ?, "
                            f"updated_at = ?, version = version + 1 WHERE workspace_id = ? AND id IN ({marks})",
                            (target_id, stage_id, now_s, now_s, ws["id"], *part))
            else:
                cur.execute("UPDATE crm_records SET stage_id = ?, last_open_stage_id = ?, updated_at = ?, "
                            f"version = version + 1 WHERE workspace_id = ? AND id IN ({marks})",
                            (target_id, target_id, now_s, ws["id"], *part))
        for record_id in ids:
            if to_won:
                add_event(cur, ws["id"], record_id, user["id"], "won", {"stage_id": stage_id, "outcome": "open"},
                          {"stage_id": target_id, "outcome": "won", "reason": "stage_moved"}, now)
            else:
                add_event(cur, ws["id"], record_id, user["id"], "stage_changed", {"stage_id": stage_id},
                          {"stage_id": target_id, "stage_key": target["stage_key"], "reason": "stage_moved"}, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"moved_records": len(ids), **list_stages(conn, ws)}


_RECORD_CHILD_TABLES = ("crm_activities", "crm_notes", "crm_events", "crm_record_tags",
                        "crm_source_links", "crm_people")


def clear(conn, ws, user, stage_id: str):
    """Permanently remove every record the board shows in one stage.

    That is the stage's open records (won records for Won) that are not
    archived: exactly the number on the column. Lost and archived records and
    the scraped search results are left alone, and the stage itself stays.
    """
    begin_write(conn)
    try:
        cur = conn.cursor()
        _lock(cur, ws)
        stage = _find(cur, ws, stage_id)
        outcome = "won" if stage["outcome_kind"] == "won" else "open"
        rows = fetch_all(cur, "SELECT id, company_id FROM crm_records WHERE workspace_id = ? AND stage_id = ? "
                         "AND outcome = ? AND archived_at IS NULL" + for_update(),
                         (ws["id"], stage_id, outcome))
        ids = [r["id"] for r in rows]
        for part in chunks(ids, 200):
            marks = placeholders(len(part))
            for table in _RECORD_CHILD_TABLES:
                cur.execute(f"DELETE FROM {table} WHERE workspace_id = ? AND record_id IN ({marks})",
                            (ws["id"], *part))
            cur.execute(f"DELETE FROM crm_records WHERE workspace_id = ? AND id IN ({marks})", (ws["id"], *part))
        # A business with no record left goes too, as when one record is deleted.
        companies = sorted({r["company_id"] for r in rows if r["company_id"]})
        for part in chunks(companies, 200):
            marks = placeholders(len(part))
            used = {r["company_id"] for r in fetch_all(
                cur, f"SELECT DISTINCT company_id FROM crm_records WHERE workspace_id = ? AND company_id IN ({marks})",
                (ws["id"], *part))}
            orphans = [c for c in part if c not in used]
            if orphans:
                marks = placeholders(len(orphans))
                cur.execute(f"DELETE FROM crm_people WHERE workspace_id = ? AND company_id IN ({marks})",
                            (ws["id"], *orphans))
                cur.execute(f"DELETE FROM crm_companies WHERE workspace_id = ? AND id IN ({marks})",
                            (ws["id"], *orphans))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"deleted_records": len(ids), **list_stages(conn, ws)}

"""Pipeline stage management keeps records reachable and workspaces isolated."""

from tests.crm_fixtures import crm  # noqa: F401


def test_stage_management_and_record_transfer(crm):
    a = crm.user("stage-owner")
    original = a.ok(a.get("/stages"))["stages"]
    new = a.ok(a.post("/stages", {"name": "Follow up"}))["stages"]
    added = next(s for s in new if s["name"] == "Follow up")
    assert new[-1]["outcome_kind"] == "won"

    renamed = a.ok(a.patch(f"/stages/{added['id']}", {"name": "Negotiating"}))["stages"]
    assert any(s["id"] == added["id"] and s["name"] == "Negotiating" for s in renamed)
    order = [added["id"], *[s["id"] for s in original]]
    reordered = a.ok(a.put("/stages/reorder", {"stage_ids": order}))["stages"]
    assert [s["id"] for s in reordered] == order
    assert a.get("/workspace").json()["pipeline"]["stages"][0]["id"] == added["id"]

    record = a.new_record("My business")
    rid = record["id"]
    current_version = a.record(rid)["version"]
    a.ok(a.post(f"/records/{rid}/stage", {"stage_id": added["id"], "version": current_version}))
    assert a.record(rid)["stage"]["id"] == added["id"]
    assert a.post(f"/stages/{added['id']}/delete", {}).status_code == 422
    destination = original[0]["id"]
    deleted = a.ok(a.post(f"/stages/{added['id']}/delete", {"replacement_stage_id": destination}))
    assert deleted["moved_records"] == 1
    assert a.record(rid)["stage"]["id"] == destination
    assert all(s["id"] != added["id"] for s in deleted["stages"])


def test_stage_restrictions_and_workspace_scope(crm):
    a = crm.user("stage-a")
    b = crm.user("stage-b")
    stages = a.ok(a.get("/stages"))["stages"]
    won = stages[-1]
    assert a.post(f"/stages/{won['id']}/delete", {}).status_code == 422
    assert a.put("/stages/reorder", {"stage_ids": list(reversed([s["id"] for s in stages]))}).status_code == 422
    assert b.patch(f"/stages/{stages[0]['id']}", {"name": "Stolen"}).status_code == 404
    assert b.post(f"/stages/{stages[0]['id']}/delete", {}).status_code == 404


def test_clear_stage_removes_only_what_the_board_shows(crm):
    a = crm.user("clear-a")
    b = crm.user("clear-b")
    stages = a.ok(a.get("/stages"))["stages"]
    first, second, won = stages[0], stages[1], stages[-1]

    doomed = [a.new_record(f"Doomed {i}")["id"] for i in range(3)]
    a.ok(a.post(f"/records/{doomed[0]}/notes", {"body": "call back"}))
    kept_other = a.new_record("Other stage")["id"]
    a.ok(a.post(f"/records/{kept_other}/stage", {"stage_id": second["id"], "version": a.record(kept_other)["version"]}))
    kept_archived = a.new_record("Archived")["id"]
    a.ok(a.post(f"/records/{kept_archived}/archive", {}))
    kept_lost = a.new_record("Lost")["id"]
    a.ok(a.post(f"/records/{kept_lost}/lost", {"custom_reason": "No budget"}))
    theirs = b.new_record("Not yours")["id"]

    # Another account cannot clear this stage.
    assert b.post(f"/stages/{first['id']}/clear").status_code == 404

    cleared = a.ok(a.post(f"/stages/{first['id']}/clear"))
    assert cleared["deleted_records"] == 3
    assert [s["id"] for s in cleared["stages"]] == [s["id"] for s in stages]
    for rid in doomed:
        assert a.get(f"/records/{rid}").status_code == 404
    for rid in (kept_other, kept_archived, kept_lost):
        assert a.get(f"/records/{rid}").status_code == 200
    assert b.get(f"/records/{theirs}").status_code == 200
    board = {s["stage"]["id"]: s["count"] for s in a.ok(a.get("/pipeline"))["stages"]}
    assert board[first["id"]] == 0 and board[second["id"]] == 1

    # Clearing again, or clearing an empty Won, is a harmless no-op.
    assert a.ok(a.post(f"/stages/{first['id']}/clear"))["deleted_records"] == 0
    assert a.ok(a.post(f"/stages/{won['id']}/clear"))["deleted_records"] == 0
    assert a.post("/stages/nope/clear").status_code == 404

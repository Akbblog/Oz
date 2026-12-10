"""Buying a package by request while card payments are closed.

The user picks a package and sends a request; staff see what was asked and how
to reach the user, tell them how to pay, and approving the request after the
payment arrives grants the package's credits.
"""

from datetime import datetime

from fastapi.testclient import TestClient

from tests.test_admin_role_safety import PW, _h, _user  # noqa: F401


def _package(conn, name="Growth", credits=2500, cents=10000, active=1):
    cur = conn.cursor()
    cur.execute("INSERT INTO credit_packages (name, credits, base_price_cents, display_price_cents, "
                "discount_percentage, is_active, is_featured, created_at) VALUES (?, ?, ?, ?, 0, ?, 0, ?)",
                (name, credits, cents, cents, active, datetime.now().isoformat()))
    conn.commit()
    return cur.lastrowid


def _balance(conn, uid):
    cur = conn.cursor()
    cur.execute("SELECT credit_balance FROM users WHERE id = ?", (uid,))
    return int(cur.fetchone()[0] or 0)


def test_a_package_request_reaches_staff_and_approval_grants_its_credits(db_connection):
    from main import app

    buyer = _user(db_connection, "buyer1")
    _user(db_connection, "boss1", "owner")
    cur = db_connection.cursor()
    cur.execute("UPDATE users SET phone = ? WHERE id = ?", ("+923001234567", buyer))
    db_connection.commit()
    growth = _package(db_connection)
    hidden = _package(db_connection, name="Old", active=0)
    client = TestClient(app)
    user, boss = _h(client, "buyer1"), _h(client, "boss1")

    assert client.post("/api/credits/request", json={"package_id": 999999}, headers=user).status_code == 404
    assert client.post("/api/credits/request", json={"package_id": hidden}, headers=user).status_code == 404
    # The price and the credits come from the server; what the client claims is ignored.
    sent = client.post("/api/credits/request", headers=user, json={
        "package_id": growth, "amount_requested": 999999, "reason": "free credits please",
        "contact": "  +92 300 1234567 (WhatsApp) ", "message": "Can I pay\nby bank transfer?"})
    assert sent.status_code == 200 and sent.json()["amount_requested"] == 2500

    again = client.post("/api/credits/request", json={"package_id": growth}, headers=user)
    assert again.status_code == 400 and "already have a request waiting" in again.json()["detail"]

    mine = client.get("/api/credits/requests", headers=user).json()["requests"]
    assert len(mine) == 1 and mine[0]["status"] == "pending" and mine[0]["amount_requested"] == 2500

    waiting = client.get("/api/admin/credits/requests", headers=boss).json()["requests"]
    assert len(waiting) == 1
    row = waiting[0]
    assert row["username"] == "buyer1" and row["email"] == "buyer1@example.com" and row["phone"] == "+923001234567"
    assert row["amount_requested"] == 2500
    assert row["reason"] == ("Package request: Growth, 2,500 credits, US$100.00 to pay. "
                             "contact: +92 300 1234567 (WhatsApp). message: Can I pay by bank transfer?")

    assert _balance(db_connection, buyer) == 0
    assert client.post(f"/api/admin/credits/requests/{row['id']}/approve", headers=boss).status_code == 200
    assert _balance(db_connection, buyer) == 2500
    assert client.get("/api/credits/requests", headers=user).json()["requests"][0]["status"] == "approved"


def test_a_free_form_request_still_works_and_needs_a_sane_amount(db_connection):
    from main import app

    _user(db_connection, "asker1")
    client = TestClient(app)
    user = _h(client, "asker1")
    for bad in ({}, {"amount_requested": 0}, {"amount_requested": -5}, {"amount_requested": 10 ** 9}):
        assert client.post("/api/credits/request", json=bad, headers=user).status_code == 400, bad
    ok = client.post("/api/credits/request", json={"amount_requested": 300, "reason": "trial"}, headers=user)
    assert ok.status_code == 200 and ok.json()["amount_requested"] == 300

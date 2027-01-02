"""Real scoped master-data pages consumed by readAllPages retain all wire fields."""
import json

import pytest

from models import AuthAuditLog

from test_support.auth import ensure_test_user
from tests.factories import api_create_customer, api_create_product, api_create_supplier
from tests.integration.test_ledger_identity import _default, _new, _headers, _physical_snapshot

pytestmark = pytest.mark.integration


def _ok(result):
    assert result.status_code == 200, result.text
    return result.json()


def test_typed_master_pages_empty_nonempty_and_cross_ledger(client, db, fresh_tables):
    first = _default(client)
    second = _new(client, "decoder-page-second")
    assert first["id"] != second["id"]
    auth = ensure_test_user(db, account_id=first["id"], username="decoder-page-member",
                            password="synthetic-decoder-member-pass", role="user")
    assert auth.account_id == first["id"]
    login = _ok(client.post("/api/auth/login", json={
        "username": "decoder-page-member", "password": "synthetic-decoder-member-pass",
    }))
    member = {"Authorization": "Bearer " + login["access_token"]}
    cases = [
        ("customers", api_create_customer, {}),
        ("suppliers", api_create_supplier, {}),
        ("products", api_create_product, {"purchase_price": "13.25", "sale_price": "29.70"}),
    ]
    identities = {}
    params = {"page": 1, "page_size": 20}
    for domain, create, extra in cases:
        url = f"/api/{domain}"
        empty = _ok(client.request("GET", url, headers=_headers(second), bind_ledger=False, params=params))
        assert empty == {"items": [], "total": 0}
        a, _ = create(client, _headers(first), name=f"合成甲-{domain}", **extra)
        b, _ = create(client, _headers(second), name=f"合成乙-{domain}", **extra)
        assert a != b
        identities[domain] = (a, b)

    db.rollback()
    before = _physical_snapshot(db.get_bind())
    for domain, ids in identities.items():
        url = f"/api/{domain}"
        for book, own_id, foreign_id in ((first, ids[0], ids[1]), (second, ids[1], ids[0])):
            headers = _headers(book)
            result = _ok(client.request("GET", url, headers=headers, bind_ledger=False, params=params))
            assert set(result) == {"total", "items"} and result["total"] == 1
            row, = result["items"]
            assert type(row["id"]) is int and row["id"] == own_id and row["id"] != foreign_id
            # Compare the whole actual item, not only the new id contract:
            # existing detail DTO already expresses the true field shape.
            detail = _ok(client.request("GET", f"{url}/{own_id}", headers=headers, bind_ledger=False))
            assert detail == row
            assert _ok(client.request("GET", url, headers=headers, bind_ledger=False,
                                  params={"page": 2, "page_size": 20})) == {"items": [], "total": 1}
        allowed = _ok(client.request("GET", url, headers={**_headers(first), **member},
                                 bind_ledger=False, params=params))
        assert [row["id"] for row in allowed["items"]] == [ids[0]]
        blocked = client.request("GET", url, headers={**_headers(second), **member},
                             bind_ledger=False, params=params)
        assert blocked.status_code == 403, blocked.text
        assert blocked.json()["error"]["code"] == "ACCOUNT_ACCESS_DENIED", blocked.text
        assert "items" not in blocked.json()
    db.rollback()
    expected_tables = dict(before)
    actual_tables = dict(_physical_snapshot(db.get_bind()))
    old_audit = expected_tables.pop("auth_audit_logs")
    new_audit = actual_tables.pop("auth_audit_logs")
    assert actual_tables == expected_tables  # every other physical table, including business audits
    assert new_audit[:len(old_audit)] == old_audit
    additions = new_audit[len(old_audit):]
    assert len(additions) == len(cases)
    for values, (domain, _, _) in zip(additions, cases, strict=True):
        row = dict(zip((column.key for column in AuthAuditLog.__table__.columns), values, strict=True))
        # Guard denies before resolving a usable ledger identity; do not invent
        # one. The three actual refusal audits are the only allowed side effect.
        assert (row["event_type"], row["success"], row["account_id"]) == (
            "ACCOUNT_ACCESS_DENIED", False, second["id"])
        assert row["actor_user_id"] is None and row["actor_username"] is None
        assert row["source_ip"] == "testclient" and row["user_agent"] == "testclient"
        assert row["created_at"] is not None
        assert json.loads(row["detail"]) == {
            "method": "GET", "path": f"/api/{domain}", "code": "ACCOUNT_ACCESS_DENIED",
        }

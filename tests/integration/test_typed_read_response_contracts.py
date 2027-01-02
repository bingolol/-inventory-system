"""Actual authenticated HTTP response equality before/after model serialization."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from models_finance import AccountMove
from routers import projects
from schemas.attachment import ImageAttachmentListOut
from schemas.project import CollectableAdvancesOut
from services import attachments
from tests.integration.test_ledger_identity import _new, _scoped
from tests.integration.test_t1_attachment_authority import _PNG, _expense


def capture_real_source(monkeypatch, module, name):
    original = getattr(module, name)
    seen = []

    def record(*args, **kwargs):
        value = original(*args, **kwargs)
        seen.append(deepcopy(value))
        return value

    monkeypatch.setattr(module, name, record)
    return seen


def assert_source_roundtrip(response, seen):
    assert response.status_code == 200, response.text
    raw = seen[-1]
    assert response.json() == raw
    return raw


def test_image_list_preserves_exact_authorized_source_and_empty_state(client, db, monkeypatch):
    source = capture_real_source(monkeypatch, attachments, "list_images")
    a = _new(client, "typed-image-a")
    b = _new(client, "typed-image-b")
    ea = _expense(client, a)
    eb = _expense(client, b)
    path = "/api/attachments/images"
    params = {"business_type": "expense", "record_id": ea}
    empty = assert_source_roundtrip(_scoped(client, "GET", path, a, params=params), source)
    assert empty == {"items": [], "legacy_pending": False}
    uploaded = _scoped(client, "POST", "/api/upload/image", a, data=params,
                       files={"file": ("typed-a.png", _PNG, "image/png")})
    assert uploaded.status_code == 200, uploaded.text
    descriptor = uploaded.json()
    assert set(descriptor) == {"id", "image_url", "mime_type", "filename"}
    before = db.query(AccountMove).count()
    result = assert_source_roundtrip(_scoped(client, "GET", path, a, params=params), source)
    assert result == {"items": [descriptor], "legacy_pending": False}
    other = assert_source_roundtrip(
        _scoped(client, "GET", path, b, params={**params, "record_id": eb}), source)
    assert other == {"items": [], "legacy_pending": False}
    observed = len(source)
    denied = _scoped(client, "GET", path, b, params=params)
    assert denied.status_code == 404 and len(source) == observed, denied.text
    assert descriptor["id"] not in denied.text
    db.expire_all()
    assert db.query(AccountMove).count() == before


def _posted_advance(client, book, amount, name):
    response = _scoped(client, "POST", "/api/personal-advances", book, json={
        "advancer_name": name, "amount": amount, "advance_date": "2026-06-10",
        "debit_account_code": "4001", "description": "合成原始垫付",
    })
    assert response.status_code == 200, response.text
    return response.json()["entity_id"]


def test_collectable_advance_list_preserves_exact_authorized_source_and_empty_state(client, db, monkeypatch):
    source = capture_real_source(monkeypatch, projects, "collectable_advances")
    a = _new(client, "typed-advance-a")
    b = _new(client, "typed-advance-b")
    path = "/api/projects/collectable-advances"
    empty = assert_source_roundtrip(_scoped(client, "GET", path, a), source)
    assert empty["ledger_state"] == "ready" and empty["total"] == 0 and empty["items"] == []
    aid = _posted_advance(client, a, "123.45", "合成账套A")
    bid = _posted_advance(client, b, "87.65", "合成账套B")
    before = db.query(AccountMove).count()
    for book, expected, amount, name in ((a, aid, 123.45, "合成账套A"), (b, bid, 87.65, "合成账套B")):
        result = assert_source_roundtrip(_scoped(client, "GET", path, book), source)
        assert result["ledger_state"] == "ready" and result["total"] == 1 and result["note"]
        row, = result["items"]
        assert set(row) == {"id", "advance_no", "advancer_name", "amount", "advance_date",
                            "description", "voucher_ref", "collected_entry_id", "collectable"}
        assert row["id"] == expected and row["amount"] == amount and row["advancer_name"] == name
        assert row["collectable"] is True and row["collected_entry_id"] is None and row["voucher_ref"] > 0
    observed = len(source)
    mismatched = {**b, "ledger_uid": a["ledger_uid"]}
    denied = _scoped(client, "GET", path, mismatched)
    assert denied.status_code == 409 and len(source) == observed, denied.text
    assert "合成账套A" not in denied.text and "合成账套B" not in denied.text
    db.expire_all()
    assert db.query(AccountMove).count() == before


def test_typed_read_models_do_not_silently_drop_unknown_fields_or_invent_missing_values():
    images = {"items": [], "legacy_pending": False}
    advances = {"total": 0, "items": [], "ledger_state": "not_initialized", "note": "待核"}
    for model, source in ((ImageAttachmentListOut, images), (CollectableAdvancesOut, advances)):
        assert model.model_validate(source).model_dump(mode="json") == source
        with pytest.raises(ValidationError):
            model.model_validate({**source, "unexpected": "must not silently disappear"})
        with pytest.raises(ValidationError):
            model.model_validate({key: value for key, value in source.items() if key != "items"})


def test_openapi_registers_precise_read_contracts(client):
    document = client.get("/openapi.json").json()
    specs = {
        "/api/attachments/images": ("ImageAttachmentListOut", {"items", "legacy_pending"},
                                    "ImageAttachmentDescriptor", {"id", "image_url", "mime_type", "filename"}),
        "/api/projects/collectable-advances": ("CollectableAdvancesOut", {"total", "items", "ledger_state", "note"},
                                               "CollectableAdvanceCandidate", {"id", "advance_no", "advancer_name",
                                               "amount", "advance_date", "description", "voucher_ref",
                                               "collected_entry_id", "collectable"}),
    }
    schemas = document["components"]["schemas"]
    for path, (outer, keys, inner, item_keys) in specs.items():
        response = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert response["$ref"] == f"#/components/schemas/{outer}"
        assert set(schemas[outer]["properties"]) == set(schemas[outer]["required"]) == keys
        assert schemas[outer]["properties"]["items"]["items"]["$ref"] == f"#/components/schemas/{inner}"
        assert set(schemas[inner]["properties"]) == set(schemas[inner]["required"]) == item_keys

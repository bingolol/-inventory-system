"""Actual local tax declaration receipts, including version replay; never file taxes."""
from copy import deepcopy
import json

import pytest
from pydantic import TypeAdapter

from routers import tax_declaration
from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


OLD_DICT_WIRE = TypeAdapter(dict)
PATHS = {"vat": "/api/tax/declare", "surcharge": "/api/tax/surcharge-declaration",
         "income_tax": "/api/tax/income-tax-declaration"}
PERIOD = "2026-Q2"


def _json(value):
    # JSON-level equivalence includes integer vs floating-point vs string
    # values, exact nulls, all nested public metadata and array order.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _payload(kind, version, vat_id=None):
    common = {"period": PERIOD, "declared_at": f"2026-07-{15+version}",
              "source_evidence": f"合成{kind}实际原件{version}"}
    if kind == "vat":
        return {**common, "taxpayer_type": "small_scale", "declared_vat_l1": str(100 + 10*version)}
    if kind == "surcharge":
        return {**common, "vat_declaration_id": vat_id, "urban_construction_tax_l1": str(7-version),
                "education_surcharge_l1": str(3+version), "local_education_surcharge_l1": "2"}
    actual = str(100+20*version)
    return {**common, "actual_tax_payable": actual, "declared_prepaid_cumulative": "0",
            "tax_supplement": actual, "reduction_amount": "0", "special_business_prepaid": "0"}


def _post(client, book, kind, payload, original=None):
    params = {"force": original is not None} if kind != "surcharge" else {}
    data = {**payload, **({"expected_current_id": original, "revision_reason": "合成真实订正"} if original else {})}
    return _scoped(client, "POST", PATHS[kind], book, params=params, json=data)


@pytest.mark.parametrize("kind", ("vat", "surcharge", "income_tax"))
def test_actual_declaration_receipt_preserves_full_old_json_and_rejects_bad_replay_identity(
        client, db, monkeypatch, kind):
    book = _new(client, "tax-receipt-" + kind)
    original_dispatch = tax_declaration.dispatch
    captured = []

    def record(*args, **kwargs):
        result = original_dispatch(*args, **kwargs)
        captured.append(deepcopy(result))
        return result

    monkeypatch.setattr(tax_declaration, "dispatch", record)

    def checked(response):
        assert response.status_code == 200, response.text
        value = response.json()
        raw = {"ok": True, "data": captured[-1]}
        # Old FastAPI route was response_model=dict. Check the actual raw
        # command envelope with precisely that serializer, not a fake fixture.
        assert _json(value) == _json(OLD_DICT_WIRE.dump_python(raw, mode="json"))
        assert value["ok"] is True and type(value["data"]["id"]) is int and value["data"]["id"] > 0
        return value["data"]

    vat_id = None
    if kind == "surcharge":
        vat_id = checked(_post(client, book, "vat", _payload("vat", 0)))["id"]
    first = checked(_post(client, book, kind, _payload(kind, 0, vat_id)))
    old_id = first["id"]
    correction = _payload(kind, 1, vat_id)
    second = checked(_post(client, book, kind, correction, old_id))
    second_id = second["id"]
    assert second_id != old_id
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    active_replay = checked(_post(client, book, kind, correction, old_id))
    assert active_replay["id"] == second_id and active_replay["replayed"] is True
    assert active_replay["is_current"] is True
    assert _physical_snapshot(db.get_bind()) == before

    third = checked(_post(client, book, kind, _payload(kind, 2, vat_id), second_id))
    assert third["id"] not in (old_id, second_id)
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    inactive_replay = checked(_post(client, book, kind, correction, old_id))
    assert inactive_replay["id"] == second_id and inactive_replay["replayed"] is True
    assert inactive_replay["is_current"] is False and inactive_replay["state"] == "historical"
    assert _physical_snapshot(db.get_bind()) == before
    history = _scoped(client, "GET", "/api/tax/declaration-versions", book,
                      params={"period": PERIOD, "tax_type": kind})
    assert history.status_code == 200
    assert [row["id"] for row in history.json()] == [old_id, second_id, third["id"]]
    assert [row["is_current"] for row in history.json()] == [False, False, True]

    # Only corrupt the public projection of a real recognized historical
    # replay. The actual command still returns the authentic preserved row;
    # no source fact, declaration, journal, or authorization is mutated.
    for invalid in ("missing", "string", "boolean", "zero", "null"):
        def bad_public(*args, **kwargs):
            actual = original_dispatch(*args, **kwargs)
            assert actual["id"] == second_id and actual["replayed"] is True
            altered = dict(actual)
            if invalid == "missing":
                del altered["id"]
            else:
                altered["id"] = {"string": str(second_id), "boolean": True, "zero": 0, "null": None}[invalid]
            return altered

        with monkeypatch.context() as fault:
            fault.setattr(tax_declaration, "dispatch", bad_public)
            denied = _post(client, book, kind, correction, old_id)
            assert denied.status_code == 409, denied.text
            assert denied.json()["error"]["code"] == "DATA_INTEGRITY_ERROR"
            assert denied.json()["error"]["data"]["reason_code"] == "tax_declaration_receipt_invalid"
            assert "ok" not in denied.json()
        assert _physical_snapshot(db.get_bind()) == before
        assert checked(_post(client, book, kind, correction, old_id))["id"] == second_id
        assert _physical_snapshot(db.get_bind()) == before

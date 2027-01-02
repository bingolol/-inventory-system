"""Real isolated wire evidence for four retired response-key mismatch entries."""
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest

from routers import backup
from tests.factories import create_version, headers
from tests.integration.test_ledger_identity import _new, _physical_snapshot
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_red_invoice_lines import _post_red, _purchase_invoice, _red_items

pytestmark = pytest.mark.integration


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _business_snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))


def test_report_versions_list_uses_rows_not_a_save_receipt_root_id(client, db):
    assert _ok(client.get("/api/report-versions", headers=headers())) == {"items": []}
    saved = create_version(client)
    assert type(saved["id"]) is int
    other = _new(client, "合成报表列表隔离")
    before = _business_snapshot(db)
    listing = _ok(client.get("/api/report-versions", headers=headers()))
    detail = _ok(client.get(f"/api/report-versions/{saved['id']}", headers=headers()))
    assert listing == {"items": [detail]}
    assert detail["id"] == saved["id"] and type(detail["id"]) is int
    assert detail["period_start"] == saved["period_start"]
    assert detail["period_end"] == saved["period_end"]
    assert detail["stale"] is False
    assert _ok(client.get("/api/report-versions", headers=headers(other["id"]))) == {"items": []}
    rejected = client.get(f"/api/report-versions/{saved['id']}", headers=headers(other["id"]))
    assert rejected.status_code == 404 and rejected.json()["error"]["code"] == "REPORT_VERSION_NOT_FOUND"
    assert _business_snapshot(db) == before


def test_red_invoice_dialog_reads_paginated_list_and_direct_blue_invoice(client, db):
    _switch_to_general(client)
    blue, _ = _purchase_invoice(client, db)
    blue_id = blue.id
    raw_lines = _red_items(blue, [(0, 1, "-100.00", "-13.00", "-113.00")])
    red = _ok(_post_red(client, blue, raw_lines))
    red_id = red["data"]["id"]
    other = _new(client, "合成红票读回隔离")
    before = _business_snapshot(db)
    rows = []
    for page in (1, 2):
        result = _ok(client.get("/api/invoices", params={"page": page, "page_size": 1},
                                headers=_headers()))
        assert set(result) == {"items", "total", "summary"}
        assert result["total"] == 2 and len(result["items"]) == 1
        rows.extend(result["items"])
    assert {row["id"] for row in rows} == {blue_id, red_id}
    # Mirrors loadOptions' predicate after the real readAllPages decoder.
    choices = [row for row in rows if not row["is_red_invoice"] and
               row["red_status"] != "full" and isinstance(row["items"], list) and row["items"]]
    assert len(choices) == 1 and choices[0]["id"] == blue_id
    detail = _ok(client.get(f"/api/invoices/{blue_id}", headers=_headers()))
    assert detail == choices[0]
    assert detail["id"] == blue_id and detail["is_red_invoice"] is False
    assert "data" not in detail
    assert len(detail["items"]) == 2 and len({line["id"] for line in detail["items"]}) == 2
    for line, quantity in zip(detail["items"], (2, 1), strict=True):
        assert line["quantity"] == quantity
        assert Decimal(line["remaining_quantity"]) == quantity
        assert Decimal(line["remaining_without_tax"]) == 100 * quantity
        assert Decimal(line["remaining_tax"]) == 13 * quantity
        assert Decimal(line["remaining_with_tax"]) == 113 * quantity
    red_detail = _ok(client.get(f"/api/invoices/{red_id}", headers=_headers()))
    assert red_detail["is_red_invoice"] is True and red_detail["related_original_invoice_id"] == blue_id
    outside = _ok(client.get("/api/invoices", headers=headers(other["id"])))
    assert outside["items"] == [] and outside["total"] == 0
    rejected = client.get(f"/api/invoices/{blue_id}", headers=headers(other["id"]))
    assert rejected.status_code == 404 and rejected.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert _business_snapshot(db) == before


def test_hot_backup_success_and_failure_use_separate_actual_envelopes(client, db, tmp_path, monkeypatch):
    root = tmp_path / "archives"
    monkeypatch.setattr(backup, "DB_PATH", db.bind.url.database)
    monkeypatch.setattr(backup, "BACKUP_ROOT", str(root))
    monkeypatch.setattr(backup, "UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(backup, "PDFS_DIR", str(tmp_path / "pdfs"))

    result = _ok(client.post("/api/backup/hot", headers=headers()))
    assert set(result) == {"status", "backup_file", "size_kb", "message"}
    assert result["status"] == "ok" and result["message"]
    archive_path = root / result["backup_file"]
    assert archive_path.is_file() and Path(result["backup_file"]).name == result["backup_file"]
    with ZipFile(archive_path) as archive:
        assert archive.testzip() is None and "inventory.db" in archive.namelist()
    listed = _ok(client.get("/api/backup/list", headers=headers()))
    assert len(listed) == 1 and listed[0]["filename"] == result["backup_file"]
    assert listed[0]["size_kb"] == result["size_kb"]
    original = archive_path.read_bytes()

    # Fail an actual HTTP operation using a missing synthetic source, not a
    # manufactured success response or a real user database.
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(backup, "DB_PATH", str(missing))
    failed = client.post("/api/backup/hot", headers=headers())
    assert failed.status_code == 500, failed.text
    error = failed.json()
    assert "detail" not in error and "backup_file" not in error
    assert error["error"]["code"] == "INTERNAL_ERROR" and error["error"]["message"]
    assert not missing.exists() and list(root.iterdir()) == [archive_path]
    assert archive_path.read_bytes() == original
    assert _ok(client.get("/api/backup/list", headers=headers())) == listed

"""真实发票PDF暂存HTTP返回契约：只发不透明原件引用，不改业务或权限。"""
from hashlib import sha256
from pathlib import Path

import pytest

from ledger_identity import LEDGER_UID_HEADER, valid_ledger_uid
from models import User
from models_attachments import BusinessPdfOriginal
from services.attachments import PDF_REF
from test_support.auth import TEST_ADMIN_USERNAME
from tests.integration.test_ledger_identity import _headers, _new, _scoped
from tests.integration.test_red_invoice_lines import _business_rows
from workspace import get_pdfs_dir, get_test_run_id, get_workspace_root

pytestmark = pytest.mark.integration
PDF = b"%PDF-1.4\n% isolated synthetic contract evidence\n%%EOF\n"


def _files():
    # Only inspect files within the authorized isolated test workspace.
    assert get_test_run_id()
    root = Path(get_pdfs_dir()).resolve()
    assert root.is_relative_to(Path(get_workspace_root()).resolve())
    return root, {path.relative_to(root).as_posix()
                  for path in root.rglob("*") if path.is_file()}


def _post(client, book, content=PDF):
    return _scoped(client, "POST", "/api/invoices/upload", book,
                   files={"file": ("synthetic-contract.pdf", content, "application/pdf")})


def test_pdf_upload_returns_only_private_reference_and_preserves_business(client, db, fresh_tables):
    first = _new(client, "pdf-contract-owner")
    before = dict(_business_rows(db))
    root, files_before = _files()
    response = _post(client, first)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"pdf_path"}
    ref = response.json()["pdf_path"]
    assert isinstance(ref, str) and ref.startswith(PDF_REF)
    ident = ref[len(PDF_REF):]
    assert valid_ledger_uid(ident)
    db.expire_all()
    row = db.get(BusinessPdfOriginal, ident)
    assert row is not None and row.account_id == first["id"] and row.ledger_uid == first["ledger_uid"]
    assert row.uploader_id == db.query(User.id).filter_by(username=TEST_ADMIN_USERNAME).scalar()
    assert row.invoice_id is None and row.digest == sha256(PDF).hexdigest()
    assert row.stored_name == ident + ".pdf"
    relative = f"{row.ledger_uid}/{row.stored_name}"
    assert (root / relative).read_bytes() == PDF
    assert _files()[1] - files_before == {relative}
    after = dict(_business_rows(db))
    assert set(before) == set(after)
    assert len(after["business_pdf_originals"]) == len(before["business_pdf_originals"]) + 1
    assert {key for key in before if before[key] != after[key]} == {"business_pdf_originals"}


@pytest.mark.parametrize("scenario,expected_status,expected_code", [
    ("invalid_pdf", 422, "VALIDATION_ERROR"),
    ("foreign_uid", 409, "LEDGER_IDENTITY_MISMATCH"),
    ("invalid_login", 401, "AUTH_TOKEN_INVALID"),
])
def test_invalid_pdf_or_identity_does_not_stage_file_or_change_business(
        client, db, fresh_tables, scenario, expected_status, expected_code):
    first = _new(client, "pdf-contract-denied-owner")
    second = _new(client, "pdf-contract-denied-other")
    before = _business_rows(db)
    files_before = _files()
    if scenario == "invalid_pdf":
        result = _post(client, first, b"not a PDF file")
        assert result.status_code == 422, result.text
    else:
        headers = _headers(first)
        if scenario == "foreign_uid":
            assert first["ledger_uid"] != second["ledger_uid"]
            headers[LEDGER_UID_HEADER] = second["ledger_uid"]
        else:
            assert scenario == "invalid_login"
            headers["Authorization"] = "Bearer invalid-synthetic-token"
        result = client.request("POST", "/api/invoices/upload", bind_ledger=False,
                                headers=headers,
                                files={"file": ("denied.pdf", PDF, "application/pdf")})
        assert result.status_code == expected_status, result.text
    assert result.status_code == expected_status, result.text
    assert result.json()["error"]["code"] == expected_code
    assert "pdf_path" not in result.json()
    assert _business_rows(db) == before
    assert _files() == files_before

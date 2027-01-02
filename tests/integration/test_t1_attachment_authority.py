"""真实合成附件只按当前授权账套与账内原记录，替换/删除保留原件。"""
from base64 import b64decode
from pathlib import Path

from models_attachments import BusinessImageAttachment
from models_finance import AccountMove
from tests.integration.test_ledger_identity import _new, _scoped
from workspace import get_uploads_dir


_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/YoNfJkAAAAASUVORK5CYII=")


def _expense(client, book, **extra):
    response = _scoped(client, "POST", "/api/expenses", book, json={
        "category": "办公用品", "functional_category": "管理费用", "expense_date": "2026-08-01",
        "amount": "58", "payment_method": "company", "payment_status": "unpaid", **extra,
    })
    assert response.status_code == 200, response.text
    return response.json()["entity_id"]


def _binary_preview(response, body, mime):
    assert response.status_code == 200, response.text
    assert response.content == body and response.content
    assert response.headers["Content-Type"].split(";", 1)[0] == mime
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def _hidden_original(response, body, code):
    assert response.status_code == 404, response.text
    assert response.headers["Content-Type"].split(";", 1)[0] == "application/json"
    assert response.json()["error"]["code"] == code
    assert body not in response.content


def test_owned_registered_image_receipt_and_nonmutating_read(client, db):
    book = _new(client, "t1-image-owner")
    other = _new(client, "t1-image-other")
    item = _expense(client, book)
    initial_moves = db.query(AccountMove).count()
    payload = {"business_type": "expense", "record_id": str(item)}
    file = {"file": ("假账测试图片.png", _PNG, "image/png")}
    # Uploaded bytes and declared image MIME must agree. Neither a mismatched
    # image nor active HTML can become an authorized original.
    owned_folder = Path(get_uploads_dir()) / book["ledger_uid"]
    originals_before = set(owned_folder.glob("*"))
    rows_before = db.query(BusinessImageAttachment).count()
    for invalid in (("wrong.jpg", _PNG, "image/jpeg"),
                    ("active.html", b"<html>not an image</html>", "text/html")):
        blocked = _scoped(client, "POST", "/api/upload/image", book,
                          data=payload, files={"file": invalid})
        assert blocked.status_code == 422, blocked.text
        assert blocked.json()["error"]["code"] == "VALIDATION_ERROR"
        assert db.query(BusinessImageAttachment).count() == rows_before
        assert set(owned_folder.glob("*")) == originals_before
        assert db.query(AccountMove).count() == initial_moves
    attached = _scoped(client, "POST", "/api/upload/image", book, data=payload, files=file)
    assert attached.status_code == 200, attached.text
    image = attached.json()
    assert image["image_url"] == "/api/attachments/images/" + image["id"]

    visible = _scoped(client, "GET", "/api/attachments/images", book, params=payload)
    assert visible.json() == {"items": [image], "legacy_pending": False}
    assert image["mime_type"] == "image/png"
    seen = _scoped(client, "GET", image["image_url"], book)
    _binary_preview(seen, _PNG, image["mime_type"])
    _hidden_original(_scoped(client, "GET", image["image_url"], other), _PNG, "ORDER_NOT_FOUND")

    replacement = _scoped(client, "PUT", "/api/upload/image", book,
                          data={**payload, "old_image_url": image["image_url"]}, files=file)
    assert replacement.status_code == 200, replacement.text
    another = replacement.json()
    assert another["id"] != image["id"]
    previous = db.get(BusinessImageAttachment, image["id"])
    assert previous.retired_at is not None
    assert (Path(get_uploads_dir()) / book["ledger_uid"] / previous.stored_name).read_bytes() == _PNG
    removed = _scoped(client, "DELETE", "/api/upload/image", book, params={"image_url": another["image_url"]})
    assert removed.status_code == 200, removed.text
    assert _scoped(client, "GET", "/api/attachments/images", book, params=payload).json()["items"] == []
    assert db.query(AccountMove).count() == initial_moves


def test_private_temp_has_no_auto_binding_and_same_original_retries_return_one(client, db):
    from test_support.auth import ensure_test_user, test_auth_headers as auth_headers
    from tests.integration.test_ledger_identity import _headers

    book = _new(client, "t1-stage-owner")
    other = _new(client, "t1-stage-other")
    another_member = ensure_test_user(db, account_id=book["id"], username="fixture-image-viewer",
                                      password="fake-member-image-password", role="user")
    file = {"file": ("合法暂存.png", _PNG, "image/png")}
    saved = _scoped(client, "POST", "/api/upload/image", book,
                    data={"business_type": "expense", "record_id": "0"}, files=file)
    assert saved.status_code == 200, saved.text
    stage = saved.json()
    assert stage["mime_type"] == "image/png"
    _binary_preview(_scoped(client, "GET", stage["image_url"], book), _PNG, stage["mime_type"])
    private_viewer = auth_headers(db=db, username=another_member.username)
    denied = client.request("GET", stage["image_url"], bind_ledger=False,
                            headers={**_headers(book), **private_viewer})
    _hidden_original(denied, _PNG, "ORDER_NOT_FOUND")
    _hidden_original(_scoped(client, "GET", stage["image_url"], other), _PNG, "ORDER_NOT_FOUND")
    item = _expense(client, book)
    path = stage["image_url"] + "/bind"
    request = {"business_type": "expense", "record_id": item}
    assert _scoped(client, "POST", path, other, json=request).status_code == 404
    assert db.get(BusinessImageAttachment, stage["id"]).entity_id is None
    for _ in range(2):
        response = _scoped(client, "POST", path, book, json=request)
        assert response.status_code == 200 and response.json() == stage, response.text
    db.expire_all()
    persisted = db.get(BusinessImageAttachment, stage["id"])
    assert persisted.entity_id == item and persisted.ledger_uid == book["ledger_uid"]
    listed = _scoped(client, "GET", "/api/attachments/images", book,
                     params={"business_type": "expense", "record_id": 0})
    assert listed.status_code == 200 and listed.json()["items"] == []


def test_invoice_pdf_bound_by_actual_posting_and_read_on_same_scope(client):
    first = _new(client, "t1-approved-pdf")
    second = _new(client, "t1-other-pdf")
    blob = b"%PDF-1.4\n% synthetic source document\n%%EOF\n"
    staged = _scoped(client, "POST", "/api/invoices/upload", first,
                     files={"file": ("假票原件.pdf", blob, "application/pdf")})
    assert staged.status_code == 200, staged.text
    ref = staged.json()["pdf_path"]
    assert ref.startswith("owned-pdf:")
    product = _scoped(client, "POST", "/api/products", first, json={
        "name": "PDF合成服务", "sku": "pdf-staged-product", "unit": "次", "track_inventory": False,
        "purchase_price": 0, "sale_price": 100, "min_stock": 0, "initial_stock": 0,
    })
    assert product.status_code == 200, product.text
    customer = _scoped(client, "POST", "/api/customers", first,
                       json={"name": "真实假客户", "confirm_duplicate_name": False})
    assert customer.status_code == 200, customer.text
    invoice = _scoped(client, "POST", "/api/invoices", first, json={
        "invoice_no": "T1OWNEDPDF00001", "direction": "out", "invoice_type": "ordinary",
        "amount_without_tax": "100.00", "amount_with_tax": "101.00", "tax_amount": "1.00",
        "tax_rate": "0.01", "counterparty_name": "真实假客户", "buyer_name": "真实假客户",
        "partner_id": customer.json()["entity_id"],
        "issue_date": "2026-07-01", "business_date": "2026-07-01", "is_red_invoice": False,
        "pdf_path": ref, "certification_status": "n_a", "sale_order_action": "auto_create",
        "items": [{"product_id": product.json()["entity_id"], "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.01", "tax_amount": "1.00", "amount_with_tax": "101.00"}],
    })
    assert invoice.status_code == 200, invoice.text
    ident = invoice.json()["data"]["id"]
    path = f"/api/invoices/{ident}/pdf"
    content = _scoped(client, "GET", path, first)
    _binary_preview(content, blob, "application/pdf")
    _hidden_original(_scoped(client, "GET", path, second), blob, "INVOICE_NOT_FOUND")


def test_same_fake_original_is_single_draft_across_real_http_and_mcp(client, db, tmp_path, monkeypatch):
    from models import Invoice, InvoiceIntake
    from mcp_server import account_context, tools
    from test_support.auth import test_auth_headers
    from workspace import get_pdfs_dir

    book = _new(client, "t1-original-intake-workflow")
    other = _new(client, "t1-original-intake-other")
    content = b"%PDF-1.4 synthetic evidence only"
    original = tmp_path / "synthetic-inbound.pdf"
    original.write_bytes(content)
    http = _scoped(client, "POST", "/api/intakes/upload", book,
                   files={"file": (original.name, content, "application/pdf")})
    assert http.status_code == 200, http.text
    draft = http.json()
    ref = draft["file_path"]
    assert ref == f"/api/intakes/{draft['id']}/file" and not draft["duplicate"]
    assert _scoped(client, "GET", ref, book).content == content
    assert _scoped(client, "GET", ref, other).status_code == 404
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", test_auth_headers(db=db)["Authorization"][7:])
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"instance_id": identity["instance_id"], "account_id": book["id"],
                               "ledger_uid": book["ledger_uid"]})
    replay = tools.upload_invoice_intake({"file_path": str(original)})
    assert replay["duplicate"] and replay["id"] == draft["id"] and replay["file_path"] == ref
    row = db.query(InvoiceIntake).filter_by(account_id=book["id"]).one()
    retained = Path(get_pdfs_dir()) / row.file_path.removeprefix("owned-intake:")
    assert row.file_path.startswith(f"owned-intake:{book['ledger_uid']}/")
    assert retained.read_bytes() == content and list(retained.parent.iterdir()) == [retained]
    assert db.query(Invoice).count() == 0


def test_verified_image_only_in_independent_copy_then_real_bound_read(client, db, monkeypatch, request):
    from contextlib import closing
    from dataclasses import replace
    from hashlib import sha256
    import sqlite3
    from tempfile import TemporaryDirectory

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import database
    from migrations.verified_legacy_images import ReviewedImage, migrate_reviewed_images
    from models import Expense, User
    from services import attachments
    from workspace import get_workspace_root

    book = _new(client, "t1-approved-original")
    another = _new(client, "t1-approved-original-other")
    legacy_ref = "/uploads/images/explicitly-reviewed-old-file.png"
    item = _expense(client, book, image_url=legacy_ref)
    admin_id = db.query(User.id).filter_by(role="admin").scalar()
    assert db.get(Expense, item).image_url == legacy_ref
    staging = TemporaryDirectory(dir=Path(get_workspace_root()).parent, prefix="inventory-stage-verified-")
    request.addfinalizer(staging.cleanup)
    stage = Path(staging.name)
    snapshot = stage / "inventory.db"
    src = Path(db.get_bind().url.database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(src, uri=True)) as real_source, closing(sqlite3.connect(snapshot)) as independent:
        real_source.backup(independent)
    images = stage / "uploads" / "images"
    images.mkdir(parents=True)
    old = images / "explicitly-reviewed-old-file.png"
    old.write_bytes(_PNG)
    checked = ReviewedImage(book["id"], book["ledger_uid"], "expense", item, legacy_ref, sha256(_PNG).hexdigest())
    expected_snapshot = sha256(snapshot.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="无法唯一核实"):
        migrate_reviewed_images(stage, (replace(checked, sha256="0" * 64),),
                                expected_snapshot_sha256=expected_snapshot, approving_admin_id=admin_id)
    assert old.read_bytes() == _PNG and sha256(snapshot.read_bytes()).hexdigest() == expected_snapshot
    assert list(images.iterdir()) == [old]

    reviewed = migrate_reviewed_images(stage, (checked,),
                                        expected_snapshot_sha256=expected_snapshot, approving_admin_id=admin_id)
    assert len(reviewed) == 1 and old.read_bytes() == _PNG
    assert db.query(BusinessImageAttachment).count() == 0  # 原库未写一次
    engine = create_engine(f"sqlite:///{snapshot}", connect_args={"check_same_thread": False})
    try:
        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
        monkeypatch.setattr(attachments, "get_uploads_dir", lambda: str(images))
        legacy_query = {"business_type": "expense", "record_id": item}
        visible = _scoped(client, "GET", "/api/attachments/images", book, params=legacy_query)
        assert visible.status_code == 200, visible.text
        payload = visible.json()
        assert not payload["legacy_pending"] and [row["id"] for row in payload["items"]] == reviewed
        protected = payload["items"][0]["image_url"]
        assert _scoped(client, "GET", protected, book).content == _PNG
        assert _scoped(client, "GET", protected, another).status_code == 404
        assert _scoped(client, "GET", legacy_ref, book).status_code == 404
    finally:
        engine.dispose()

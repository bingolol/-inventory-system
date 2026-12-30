"""集成测试：资料收件、查重与确认入账（任务03）

覆盖：上传只生成草稿、同文件重传、补全票面、票号关联/冲突、确认入账与幂等。
"""

from pathlib import Path
import uuid

import pytest
from test_support.auth import TEST_ADMIN_USERNAME

from database import SessionLocal
from models import (
    BankTransaction,
    Inventory,
    Invoice,
    InvoiceIntake,
    OperationLog,
    PurchaseOrder,
    StockMove,
)
from models_finance import AccountMove
from helpers import add_order_action, get_account_id, get_entity_id, make_headers, order_lines

PDF_A = b"%PDF-1.4\nintake sample A\n%%EOF"
PDF_B = b"%PDF-1.4\nintake sample B\n%%EOF"
PDF_C = b"%PDF-1.4\nintake sample C\n%%EOF"


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _upload(client, content=None, name="sample.pdf"):
    """默认每次生成不同内容，避免同类测试之间共享同一条收件"""
    content = content or (b"%PDF-1.4\n" + uuid.uuid4().hex.encode() + b"\n%%EOF")
    return client.post(
        "/api/intakes/upload",
        files={"file": (name, content, "application/pdf")},
        headers=_headers(),
    )


def _patch(client, intake_id, payload):
    return client.patch(f"/api/intakes/{intake_id}", json=payload, headers=_headers())


def _post(client, intake_id, order=None):
    return client.post(f"/api/intakes/{intake_id}/post", json=order, headers=_headers())


def _order():
    """_full_draft 票面的订单去向：蓝票入账时必须给出建单动作。"""
    return order_lines(amount_with_tax="11050.00", tax_amount="109.41", tax_rate="0.01")


def _notes(client, intake_id, payload):
    return client.patch(f"/api/intakes/{intake_id}/notes", json=payload, headers=_headers())


def _create_invoice(client, invoice_no):
    response = client.post("/api/invoices", json=add_order_action({
        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": "0.01",
        "amount_without_tax": "100.00",
        "tax_amount": "1.00",
        "amount_with_tax": "101.00",
        "counterparty_name": "虚构供应商",
        "issue_date": "2026-09-20",
    }), headers=_headers())
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _accounting_snapshot(db):
    """备注更正前后必须完全一致的账务相关快照"""
    invoice = db.query(Invoice).order_by(Invoice.id).first()
    return {
        "invoice_count": db.query(Invoice).count(),
        "invoice": None if invoice is None else (
            invoice.id,
            invoice.invoice_no,
            str(invoice.amount_without_tax_l1),
            str(invoice.tax_amount_l1),
            str(invoice.amount_with_tax_l1),
            invoice.notes or "",
        ),
        "purchase_orders": db.query(PurchaseOrder).count(),
        "inventories": db.query(Inventory).count(),
        "stock_moves": db.query(StockMove).count(),
        "account_moves": db.query(AccountMove).count(),
        "bank_transactions": db.query(BankTransaction).count(),
    }


def _full_draft(invoice_no):
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "counterparty_name": "虚构供应商",
        "issue_date": "2026-09-28",
        "tax_rate": "0.01",
        "amount_with_tax": "11050.00",
        "tax_amount": "109.41",
    }


@pytest.mark.integration
class TestIntakeUpload:
    def test_upload_creates_pending_draft_without_invoice(self, client):
        """上传只生成待补全草稿，不创建正式发票"""
        response = _upload(client)
        assert response.status_code == 200, response.text
        data = response.json()

        assert data["status"] == "pending"
        assert data["invoice_id"] is None
        assert data["invoice_no"] is None
        assert data["source"] == "upload"
        # 注意：这 7 个字段名是生产 schema 的副本，生产端没有导出成常量。
        # 新增/删除必填字段时必须同步改这里，否则本断言会以「清单不符」的形式红。
        # 整票税率不在清单里：它是单税率摘要，混合税率的票没有，草稿阶段不追问。
        assert set(data["missing_fields"]) == {
            "invoice_no", "direction", "invoice_type", "counterparty_name",
            "issue_date", "amount_with_tax", "tax_amount",
        }, data["missing_fields"]
        assert data["file_path"] == f"/api/intakes/{data['id']}/file"
        stored = client.get(data["file_path"], headers=_headers())
        assert stored.status_code == 200 and stored.content.startswith(b"%PDF-")

        db = SessionLocal()
        try:
            assert db.query(Invoice).count() == 0
            assert db.query(InvoiceIntake).count() == 1
        finally:
            db.close()

    def test_upload_same_file_returns_existing_record(self, client):
        """同一文件重传返回已有收件，不新增记录"""
        first = _upload(client, content=PDF_A).json()
        second = _upload(client, content=PDF_A, name="sample-a-copy.pdf")

        assert second.status_code == 200, second.text
        data = second.json()
        assert data["id"] == first["id"]
        assert data["duplicate"] is True

        db = SessionLocal()
        try:
            assert db.query(InvoiceIntake).filter(
                InvoiceIntake.id == first["id"]
            ).count() == 1
        finally:
            db.close()

    def test_upload_rejects_non_pdf(self, client):
        """非PDF原件被拒绝"""
        response = client.post(
            "/api/intakes/upload",
            files={"file": ("note.txt", b"not a pdf", "text/plain")},
            headers=_headers(),
        )
        assert response.status_code == 422


@pytest.mark.integration
class TestIntakeDraft:
    def test_patch_completes_draft_and_computes_untaxed_amount(self, client):
        """补全票面字段后缺失项清空，不含税金额按价税合计减税额派生"""
        intake_id = _upload(client).json()["id"]

        response = _patch(client, intake_id, _full_draft("DRAFT-0001"))
        assert response.status_code == 200, response.text
        data = response.json()

        assert data["missing_fields"] == []
        assert data["status"] == "pending"
        assert data["amount_without_tax"] == "10940.59"

    def test_patch_rejects_tax_larger_than_total(self, client):
        """税额大于价税合计时拒绝，不生成负数不含税金额"""
        intake_id = _upload(client).json()["id"]

        response = _patch(client, intake_id, {
            "amount_with_tax": "100.00",
            "tax_amount": "101.00",
        })
        assert response.status_code == 422

    def test_list_returns_uploaded_record(self, client):
        """收件箱列表可查询到刚上传的资料"""
        intake_id = _upload(client).json()["id"]

        response = client.get("/api/intakes", headers=_headers())
        assert response.status_code == 200, response.text
        data = response.json()
        # 单页场景 total == len(items) 是分页不变式，恒真；真判据是「刚上传的这条在列表里」
        assert any(item["id"] == intake_id for item in data["items"]), \
            f"刚上传的收件 {intake_id} 不在列表里：{[i['id'] for i in data['items']]}"


@pytest.mark.integration
class TestIntakeDuplicateInvoice:
    def test_invoice_no_matching_existing_invoice_links(self, client):
        """补全的票号命中正式发票时关联已有发票，不新建"""
        headers = _headers()
        created = client.post("/api/invoices", json=add_order_action({
            "certification_status": 'n_a', "is_red_invoice": False,
            "invoice_no": "LINK-0001",
            "direction": "in",
            "invoice_type": "ordinary",
            "tax_rate": "0.01",
            "amount_without_tax": "100.00",
            "tax_amount": "1.00",
            "amount_with_tax": "101.00",
            "counterparty_name": "虚构供应商",
            "issue_date": "2026-09-20",
        }), headers=headers)
        assert created.status_code == 200, created.text
        invoice_id = get_entity_id(created.json())

        intake_id = _upload(client).json()["id"]
        response = _patch(client, intake_id, {"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "LINK-0001"})
        assert response.status_code == 200, response.text
        data = response.json()

        assert data["status"] == "linked"
        assert data["invoice_id"] == invoice_id

        db = SessionLocal()
        try:
            assert db.query(Invoice).count() == 1
        finally:
            db.close()

    def test_abnormal_invoice_no_text_hits_normalized_invoice(self, client):
        """round2 V1/F6 钉子：收件票号原文带空格/小写仍命中归一化后的正式发票。

        正式发票落库前统一归一化（NFKC + 去所有空白 + 大写）；收件命中检测按同一
        归一化比对——原文「f6 ab 123」要 LINKED 到发票「F6AB123」，而不是漏判成
        新票、重录时才撞 409 票号重复。"""
        headers = _headers()
        created = client.post("/api/invoices", json=add_order_action({
            "certification_status": 'n_a', "is_red_invoice": False,
            "invoice_no": "F6AB123",
            "direction": "in",
            "invoice_type": "ordinary",
            "tax_rate": "0.01",
            "amount_without_tax": "100.00",
            "tax_amount": "1.00",
            "amount_with_tax": "101.00",
            "counterparty_name": "虚构供应商",
            "issue_date": "2026-09-20",
        }), headers=headers)
        assert created.status_code == 200, created.text
        invoice_id = get_entity_id(created.json())

        intake_id = _upload(client).json()["id"]
        response = _patch(client, intake_id, {
            "certification_status": 'n_a', "is_red_invoice": False,
            "invoice_no": " f6 ab 123 "})
        assert response.status_code == 200, response.text
        data = response.json()

        assert data["status"] == "linked", data
        assert data["invoice_id"] == invoice_id

        db = SessionLocal()
        try:
            intake = db.query(InvoiceIntake).filter(InvoiceIntake.id == intake_id).one()
            assert intake.invoice_no == "f6 ab 123", (
                "收件表存 strip 后原文（_clean_text），内部空白与大小写不改写；"
                "归一化只发生在落库与命中比对侧")
            assert db.query(Invoice).filter(
                Invoice.invoice_no == "F6AB123").count() == 1, "命中关联不新建发票"
        finally:
            db.close()

    def test_same_invoice_no_in_another_intake_conflicts(self, client):
        """另一份收件已占用同一票号时返回冲突，不覆盖任何一方"""
        first_id = _upload(client, content=PDF_B, name="first.pdf").json()["id"]
        first_patch = _patch(client, first_id, {"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "DUP-0001"})
        assert first_patch.status_code == 200, first_patch.text

        second_id = _upload(client, content=PDF_C, name="second.pdf").json()["id"]
        response = _patch(client, second_id, {"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "DUP-0001"})

        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "INVOICE_DUPLICATE_NUMBER"
        assert error["data"]["existing_intake_id"] == first_id

        db = SessionLocal()
        try:
            second = db.query(InvoiceIntake).filter(InvoiceIntake.id == second_id).first()
            assert second.invoice_no is None
        finally:
            db.close()


@pytest.mark.integration
class TestIntakePosting:
    def test_post_requires_all_posting_fields(self, client):
        """票面未补齐时拒绝入账，不产生发票"""
        intake_id = _upload(client).json()["id"]

        response = _post(client, intake_id)
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert "missing_fields" in error["data"]
        assert "invoice_no" in error["data"]["missing_fields"]

        db = SessionLocal()
        try:
            assert db.query(Invoice).count() == 0
            intake = db.query(InvoiceIntake).filter(InvoiceIntake.id == intake_id).first()
            assert intake.status == "pending"
        finally:
            db.close()

    def test_post_creates_invoice_preserving_face_values_and_is_idempotent(self, client):
        """确认入账生成正式发票，保留真实票号/开票日期/税额；重复调用不重复记账"""
        intake_id = _upload(client).json()["id"]
        _patch(client, intake_id, _full_draft("POST-0001"))

        first = _post(client, intake_id, _order())
        assert first.status_code == 200, first.text
        data = first.json()
        assert data["status"] == "posted"
        assert data["invoice_id"] is not None

        db = SessionLocal()
        try:
            invoice = db.query(Invoice).filter(Invoice.id == data["invoice_id"]).first()
            assert invoice.invoice_no == "POST-0001"
            assert invoice.issue_date_l1.strftime("%Y-%m-%d") == "2026-09-28"
            assert str(invoice.tax_amount_l1) == "109.41"
            assert str(invoice.amount_without_tax_l1) == "10940.59"
            assert db.query(Invoice).count() == 1
        finally:
            db.close()

        second = _post(client, intake_id, _order())
        assert second.status_code == 200, second.text
        assert second.json()["status"] == "posted"
        assert second.json()["invoice_id"] == data["invoice_id"]

        db = SessionLocal()
        try:
            assert db.query(Invoice).count() == 1
        finally:
            db.close()

    def test_posted_intake_cannot_be_edited(self, client):
        """已入账的收件不可再改票面草稿"""
        intake_id = _upload(client).json()["id"]
        _patch(client, intake_id, _full_draft("POST-0002"))
        assert _post(client, intake_id, _order()).status_code == 200

        response = _patch(client, intake_id, {"counterparty_name": "另一个名称"})
        assert response.status_code == 422

    def test_intake_file_can_be_downloaded(self, client):
        """原件可按收件 id 取回核对"""
        intake_id = _upload(client, content=PDF_B).json()["id"]

        response = client.get(f"/api/intakes/{intake_id}/file", headers=_headers())
        assert response.status_code == 200
        assert response.content == PDF_B


class TestDeleteIntake:
    """未入账草稿与关联事实可以取消，原件保留用于核对，不再可通过已撤记录读取。"""

    def test_delete_pending_intake_removes_facts_draft_but_retains_original(self, client):
        from workspace import get_pdfs_dir

        data = _upload(client, content=PDF_C).json()
        intake_id = data["id"]
        assert client.get(data["file_path"], headers=_headers()).content == PDF_C
        with SessionLocal() as db:
            referral = db.get(InvoiceIntake, intake_id).file_path
        assert referral.startswith("owned-intake:")
        retained = Path(get_pdfs_dir()) / referral.removeprefix("owned-intake:")
        assert retained.read_bytes() == PDF_C
        saved = client.patch(f"/api/intakes/{intake_id}/business/facts", headers=_headers(),
            json={"expected_revision": 0, "changes": {"business_kind": "sale"}})
        assert saved.status_code == 200, saved.text

        response = client.delete(f"/api/intakes/{intake_id}", headers=_headers())
        assert response.status_code == 200, response.text
        body = response.json()
        assert body == {"intake_id": intake_id, "removed_facts": 1, "original_file_removed": False}
        assert retained.read_bytes() == PDF_C
        assert client.get(data["file_path"], headers=_headers()).status_code == 404
        assert client.get(f"/api/intakes/{intake_id}", headers=_headers()).status_code == 404
        biz = client.get(f"/api/intakes/{intake_id}/business", headers=_headers())
        assert biz.status_code == 404  # 收件行已删除，业务事实随之不存在

    def test_delete_posted_intake_is_refused(self, client):
        """已入账资料不能删除，走正式冲销更正流程"""
        intake_id = _upload(client).json()["id"]
        _patch(client, intake_id, _full_draft("DELETE-0001"))
        assert _post(client, intake_id, _order()).status_code == 200

        response = client.delete(f"/api/intakes/{intake_id}", headers=_headers())
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "INTAKE_BUSINESS_LOCKED"
        assert client.get(f"/api/intakes/{intake_id}", headers=_headers()).status_code == 200


@pytest.mark.integration
class TestIntakeNoteCorrection:
    """已关联收件只更正备注：记录前后值、原因和操作者，不触碰任何账务实体"""

    def test_linked_intake_note_correction_is_audited_without_touching_accounting(self, client):
        invoice_id = _create_invoice(client, "NOTE-LINK-0001")
        intake_id = _upload(client).json()["id"]
        linked = _patch(client, intake_id, {

            "certification_status": 'n_a', "is_red_invoice": False,
            "invoice_no": "NOTE-LINK-0001",
            "notes": "关联前旧提示",
        })
        assert linked.status_code == 200, linked.text
        assert linked.json()["status"] == "linked"

        db = SessionLocal()
        try:
            before = _accounting_snapshot(db)
        finally:
            db.close()

        response = _notes(client, intake_id, {
            "notes": "已关联设备发票，旧提示作废",
            "reason": "关联后旧提示容易误导",
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["notes"] == "已关联设备发票，旧提示作废"
        assert data["status"] == "linked"
        assert data["invoice_id"] == invoice_id

        db = SessionLocal()
        try:
            intake = db.query(InvoiceIntake).filter(InvoiceIntake.id == intake_id).first()
            assert intake.notes == "已关联设备发票，旧提示作废"
            log = db.query(OperationLog).filter(
                OperationLog.account_id == get_account_id(),
                OperationLog.operation == "update_notes",
                OperationLog.entity_type == "invoice_intake",
                OperationLog.entity_id == intake_id,
            ).order_by(OperationLog.id.desc()).first()
            assert log is not None
            assert "关联前旧提示" in log.detail
            assert "已关联设备发票，旧提示作废" in log.detail
            assert "关联后旧提示容易误导" in log.detail
            assert log.operator == TEST_ADMIN_USERNAME
            assert log.created_at is not None
            after = _accounting_snapshot(db)
        finally:
            db.close()

        assert after == before

    def test_linked_intake_face_and_link_fields_stay_locked(self, client):
        _create_invoice(client, "NOTE-LOCK-0001")
        intake_id = _upload(client).json()["id"]
        assert _patch(client, intake_id, {"certification_status": 'n_a', "is_red_invoice": False, "invoice_no": "NOTE-LOCK-0001"}).status_code == 200

        face_update = _patch(client, intake_id, {"counterparty_name": "另一个名称"})
        assert face_update.status_code == 422, face_update.text
        assert face_update.json()["error"]["code"] == "INTAKE_BUSINESS_LOCKED"

        extra_field = _notes(client, intake_id, {

            "certification_status": 'n_a', "is_red_invoice": False,
            "notes": "只改备注",
            "reason": "核对关联说明",
            "invoice_no": "NOTE-HACK-0001",
        })
        assert extra_field.status_code == 422, extra_field.text
        assert extra_field.json()["error"]["code"] == "VALIDATION_ERROR"

        db = SessionLocal()
        try:
            intake = db.query(InvoiceIntake).filter(InvoiceIntake.id == intake_id).first()
            assert intake.invoice_no == "NOTE-LOCK-0001"
            assert intake.counterparty_name is None
            assert intake.status == "linked"
        finally:
            db.close()

    def test_pending_intake_legacy_patch_keeps_updating_notes_without_reason(self, client):
        """待补全收件仍走原补全入口，无需更正原因，行为不变"""
        intake_id = _upload(client).json()["id"]

        response = _patch(client, intake_id, {"notes": "待补全草稿备注"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "pending"
        assert response.json()["notes"] == "待补全草稿备注"

    def test_note_correction_requires_non_blank_reason(self, client):
        intake_id = _upload(client).json()["id"]
        assert _patch(client, intake_id, {"notes": "原备注"}).status_code == 200

        rejected = _notes(client, intake_id, {"notes": "新备注", "reason": "   "})
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "INTAKE_NOTE_REASON_REQUIRED"

        db = SessionLocal()
        try:
            assert db.query(InvoiceIntake).filter(
                InvoiceIntake.id == intake_id
            ).first().notes == "原备注"
        finally:
            db.close()

        accepted = _notes(client, intake_id, {"notes": "新备注", "reason": "补充关联说明"})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["notes"] == "新备注"

    def test_posted_intake_note_correction_is_refused(self, client):
        intake_id = _upload(client).json()["id"]
        _patch(client, intake_id, _full_draft("NOTE-POST-0001"))
        assert _post(client, intake_id, _order()).status_code == 200

        response = _notes(client, intake_id, {"notes": "入账后改备注", "reason": "尝试更正"})
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "INTAKE_BUSINESS_LOCKED"

        db = SessionLocal()
        try:
            intake = db.query(InvoiceIntake).filter(InvoiceIntake.id == intake_id).first()
            assert intake.status == "posted"
            assert (intake.notes or "") == ""
            assert db.query(OperationLog).filter(
                OperationLog.account_id == get_account_id(),
                OperationLog.operation == "update_notes",
                OperationLog.entity_id == intake_id,
            ).count() == 0
        finally:
            db.close()

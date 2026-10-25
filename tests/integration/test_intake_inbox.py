"""集成测试：资料收件、查重与确认入账（任务03）

覆盖：上传只生成草稿、同文件重传、补全票面、票号关联/冲突、确认入账与幂等。
"""

import os
import uuid

import pytest

from database import SessionLocal
from models import Invoice, InvoiceIntake
from helpers import get_account_id, get_entity_id, make_headers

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


def _post(client, intake_id):
    return client.post(f"/api/intakes/{intake_id}/post", headers=_headers())


def _full_draft(invoice_no):
    return {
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
        assert set(data["missing_fields"]) == {
            "invoice_no", "direction", "invoice_type", "counterparty_name",
            "issue_date", "tax_rate", "amount_with_tax", "tax_amount",
        }
        assert os.path.isfile(data["file_path"])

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
        assert data["total"] == len(data["items"])
        assert any(item["id"] == intake_id for item in data["items"])


@pytest.mark.integration
class TestIntakeDuplicateInvoice:
    def test_invoice_no_matching_existing_invoice_links(self, client):
        """补全的票号命中正式发票时关联已有发票，不新建"""
        headers = _headers()
        created = client.post("/api/invoices", json={
            "invoice_no": "LINK-0001",
            "direction": "in",
            "invoice_type": "ordinary",
            "tax_rate": "0.01",
            "amount_without_tax": "100.00",
            "tax_amount": "1.00",
            "amount_with_tax": "101.00",
            "counterparty_name": "虚构供应商",
            "issue_date": "2026-09-20",
        }, headers=headers)
        assert created.status_code == 200, created.text
        invoice_id = get_entity_id(created.json())

        intake_id = _upload(client).json()["id"]
        response = _patch(client, intake_id, {"invoice_no": "LINK-0001"})
        assert response.status_code == 200, response.text
        data = response.json()

        assert data["status"] == "linked"
        assert data["invoice_id"] == invoice_id

        db = SessionLocal()
        try:
            assert db.query(Invoice).count() == 1
        finally:
            db.close()

    def test_same_invoice_no_in_another_intake_conflicts(self, client):
        """另一份收件已占用同一票号时返回冲突，不覆盖任何一方"""
        first_id = _upload(client, content=PDF_B, name="first.pdf").json()["id"]
        first_patch = _patch(client, first_id, {"invoice_no": "DUP-0001"})
        assert first_patch.status_code == 200, first_patch.text

        second_id = _upload(client, content=PDF_C, name="second.pdf").json()["id"]
        response = _patch(client, second_id, {"invoice_no": "DUP-0001"})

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

        first = _post(client, intake_id)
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

        second = _post(client, intake_id)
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
        assert _post(client, intake_id).status_code == 200

        response = _patch(client, intake_id, {"counterparty_name": "另一个名称"})
        assert response.status_code == 422

    def test_intake_file_can_be_downloaded(self, client):
        """原件可按收件 id 取回核对"""
        intake_id = _upload(client, content=PDF_B).json()["id"]

        response = client.get(f"/api/intakes/{intake_id}/file", headers=_headers())
        assert response.status_code == 200
        assert response.content == PDF_B


class TestDeleteIntake:
    """删除功能：仅未入账草稿可删，事实草稿与原件文件一并清除，审计日志保留"""

    def test_delete_pending_intake_removes_facts_draft_and_original_file(self, client):
        data = _upload(client).json()
        intake_id = data["id"]
        file_path = data["file_path"]
        assert file_path and os.path.exists(file_path)
        saved = client.patch(f"/api/intakes/{intake_id}/business/facts", headers=_headers(),
            json={"expected_revision": 0, "changes": {"business_kind": "sale"}})
        assert saved.status_code == 200, saved.text

        response = client.delete(f"/api/intakes/{intake_id}", headers=_headers())
        assert response.status_code == 200, response.text
        body = response.json()
        assert body == {"intake_id": intake_id, "removed_facts": 1, "original_file_removed": True}
        assert not os.path.exists(file_path)
        assert client.get(f"/api/intakes/{intake_id}", headers=_headers()).status_code == 404
        biz = client.get(f"/api/intakes/{intake_id}/business", headers=_headers())
        assert biz.status_code == 404  # 收件行已删除，业务事实随之不存在

    def test_delete_posted_intake_is_refused(self, client):
        """已入账资料不能删除，走正式冲销更正流程"""
        intake_id = _upload(client).json()["id"]
        _patch(client, intake_id, _full_draft("DELETE-0001"))
        assert _post(client, intake_id).status_code == 200

        response = client.delete(f"/api/intakes/{intake_id}", headers=_headers())
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "INTAKE_BUSINESS_LOCKED"
        assert client.get(f"/api/intakes/{intake_id}", headers=_headers()).status_code == 200

"""MCP 补全收件票面草稿：补齐后预演不再被 INTAKE_FACE_INCOMPLETE 拦下。

判据：与网页 PATCH /api/intakes/{id} 同一命令入口；只传要改的字段、未传的保持；
票面补齐后业务预演能进入下一步（不再因票面缺字段被拒）。
"""
import uuid
from datetime import datetime

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id

NEW_TOOLS = ("update_invoice_intake",)
PDF = b"%PDF-1.4\nfictitious face completion\n%%EOF"


@pytest.fixture
def mcp(client, fresh_tables, db):
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _upload(tools, tmp_path):
    """上传一份原件，得到一个票面字段全空的草稿。

    工具入参是本机文件路径（HTTP 侧才是 multipart），所以先落一个临时 PDF。
    """
    pdf = tmp_path / f"fictitious-{uuid.uuid4().hex[:8]}.pdf"
    pdf.write_bytes(PDF)
    created = tools.upload_invoice_intake({"file_path": str(pdf)})
    # 上传返回的是扁平票面回执（IntakeOut 序列化），不是 {"ok":..., "intake":...} 信封
    assert created["id"], created
    return created["id"]


class Test工具契约:
    def test_工具已登记且参数从模型派生(self, mcp):
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        schema = next(t for t in tools.TOOL_TEMPLATES
                      if t["name"] == "update_invoice_intake")["inputSchema"]
        assert schema["required"] == ["intake_id"]
        assert "invoice_no" in schema["properties"]
        assert "amount_with_tax" in schema["properties"]


class Test补全票面:
    def test_补齐必填票面字段(self, mcp, tmp_path):
        tools, db = mcp
        intake_id = _upload(tools, tmp_path)

        updated = tools.update_invoice_intake({
            "intake_id": intake_id,
            "invoice_no": "FICT-001",
            "direction": "out",
            "invoice_type": "special",
            "counterparty_name": "虚构客户",
            "issue_date": "2026-06-20",
            "tax_rate": "0.13",
            "amount_with_tax": "1130.00",
            "tax_amount": "130.00",
        })
        assert updated["ok"] is True, updated

        db.expire_all()
        row = db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first()
        assert row is not None
        assert row.invoice_no == "FICT-001"
        assert row.direction == "out"
        assert row.counterparty_name == "虚构客户"

    def test_只传一个字段其它保持(self, mcp, tmp_path):
        """未传的字段保持不变，不被清空。"""
        tools, db = mcp
        intake_id = _upload(tools, tmp_path)
        tools.update_invoice_intake({
            "intake_id": intake_id, "invoice_no": "FICT-002",
            "direction": "in",
        })

        tools.update_invoice_intake({"intake_id": intake_id,
                                     "counterparty_name": "虚构供应商"})

        db.expire_all()
        row = db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first()
        assert row.invoice_no == "FICT-002", "未传的 invoice_no 必须保持"
        assert row.direction == "in", "未传的 direction 必须保持"
        assert row.counterparty_name == "虚构供应商"

    def test_一个字段都不传明确拒绝(self, mcp, tmp_path):
        tools, _ = mcp
        intake_id = _upload(tools, tmp_path)
        with pytest.raises(BusinessError) as empty:
            tools.update_invoice_intake({"intake_id": intake_id})
        assert empty.value.code == ErrorCode.VALIDATION_ERROR

    def test_草稿不存在明确拒绝(self, mcp):
        tools, _ = mcp
        with pytest.raises(BusinessError):
            tools.update_invoice_intake({"intake_id": 999999, "invoice_no": "X"})

    def test_补齐票面后业务预演不再缺票面(self, mcp, tmp_path):
        """核心判据：票面补齐后，预演不再被 INTAKE_FACE_INCOMPLETE 拦。"""
        tools, _ = mcp
        intake_id = _upload(tools, tmp_path)

        # 补票面前预演：应被票面缺字段拦下（错误码钉在「票面不完整」这一支）
        with pytest.raises(BusinessError) as before:
            tools.preview_intake_business({"intake_id": intake_id})
        assert "INCOMPLETE" in before.value.code.value, before.value.code

        tools.update_invoice_intake({
            "intake_id": intake_id,
            "invoice_no": "FICT-003",
            "direction": "in",
            "invoice_type": "special",
            "counterparty_name": "虚构供应商",
            "seller_name": "虚构供应商",
            "buyer_name": "本公司",
            "issue_date": "2026-06-21",
            "tax_rate": "0.13",
            "amount_with_tax": "565.00",
            "tax_amount": "65.00",
        })

        # 补票面后预演：票面这一关过了（可能因业务事实未填报别的错，但不再是票面缺）
        try:
            result = tools.preview_intake_business({"intake_id": intake_id})
        except BusinessError as err:
            assert err.code != ErrorCode.INTAKE_FACE_INCOMPLETE, (
                f"票面已补齐，不应再报票面不完整：{err.data}")
        else:
            assert result.get("ok") is True, result


class Test日期口径:
    def test_带时区的开票日期按北京日期落库(self, mcp, tmp_path):
        """2026-12-07T16:30:00Z 在北京已是 12-08，落库必须是 12-08 零点。

        按 UTC 截取会记到 12-07：跨月时整张票进错月份，报表与申报都跟着错。
        """
        tools, db = mcp
        intake_id = _upload(tools, tmp_path)

        tools.update_invoice_intake({
            "intake_id": intake_id,
            "issue_date": "2026-12-07T16:30:00Z",
            "business_date": "2026-12-07T20:00:00-05:00",
        })

        db.expire_all()
        row = db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first()
        assert row.issue_date == datetime(2026, 12, 8, 0, 0)
        assert row.business_date == datetime(2026, 12, 8, 0, 0)
        assert row.issue_date.tzinfo is None, "库里的时间列不带时区"

    def test_只给YYYYMMDD同样被接受(self, mcp, tmp_path):
        """契约写 YYYY-MM-DD，就真的接受 YYYY-MM-DD。"""
        tools, db = mcp
        intake_id = _upload(tools, tmp_path)

        tools.update_invoice_intake({"intake_id": intake_id,
                                     "issue_date": "2026-12-08"})

        db.expire_all()
        row = db.query(models.InvoiceIntake).filter(
            models.InvoiceIntake.id == intake_id).first()
        assert row.issue_date == datetime(2026, 12, 8, 0, 0)

    def test_认不出的日期明确拒绝(self, mcp, tmp_path):
        tools, _ = mcp
        intake_id = _upload(tools, tmp_path)
        with pytest.raises(BusinessError):
            tools.update_invoice_intake({"intake_id": intake_id,
                                         "issue_date": "2026年12月8日"})

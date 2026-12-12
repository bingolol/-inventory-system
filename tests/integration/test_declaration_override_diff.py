"""申报覆盖前必须报差异：只说「已存在」等于让用户盲确认。

同一属期重复申报会删掉旧快照、按新口径重建，旧值此后不可见（增值税还会先
冲红该属期的转出未交增值税凭证）。因此拒绝时要把「旧值 → 本次会写入的值」
逐项交回调用方，由调用方报给用户，用户确认后才允许带 force=True 覆盖。

增值税与原所得税两处原先还各用一套错误码：增值税给「禁止重复申报，请先冲销」
（但它本来就支持 force 覆盖），所得税给「如需覆盖请传 force=True」。本文件
同时钉住「两处同一个码、同一个动作」。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers
from mcp_server import tools

VAT_PERIOD = "2026-Q2"
INCOME_PERIOD = "2026-Q3"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始：dispatch 会真实提交，不重建就会互相污染。"""
    yield


def _bind_account():
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account(
        {"account_id": get_account_id(), "instance_id": identity["instance_id"]})


def _declare_vat(client, **overrides):
    # force 在 HTTP 入口是查询参数，放请求体里会被忽略（MCP 工具走 arguments）
    force = overrides.pop("force", False)
    payload = {"period": VAT_PERIOD, "taxpayer_type": "small_scale"}
    payload.update(overrides)
    return client.post(
        "/api/tax/declare", json=payload, headers=headers(),
        params={"force": "true"} if force else None)


def _declare_income(client, **overrides):
    force = overrides.pop("force", False)
    payload = {"period": INCOME_PERIOD, "special_business_prepaid": 0}
    payload.update(overrides)
    return client.post(
        "/api/tax/income-tax-declaration", json=payload, headers=headers(),
        params={"force": "true"} if force else None)


def _override_error(response):
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED.value, error
    assert error["action"] == "user_confirm", error
    return error["data"]


def _changes_by_field(data):
    return {row["field"]: row for row in data["changes"]}


def _out_invoice(invoice_no, revenue, rate):
    """申报后补开一张销项普票：让重算的销售额与销项真的变化。"""
    import models
    from database import SessionLocal

    tax = (revenue * rate).quantize(Decimal("0.01"))
    session = SessionLocal()
    try:
        session.add(models.Invoice(
            account_id=get_account_id(), invoice_no=invoice_no, direction="out",
            invoice_type="ordinary", tax_rate_l1=rate,
            amount_without_tax_l1=revenue, tax_amount_l1=tax,
            amount_with_tax_l1=revenue + tax,
            issue_date_l1=datetime(2026, 5, 20),
            counterparty_name="虚构客户", seller_name="测试账本",
            buyer_name="虚构客户",
            certification_status_l3="n_a", change_type_l1="normal",
            is_red_invoice=False, review_status_l1="not_required",
        ))
        session.commit()
    finally:
        session.close()


class TestVAT覆盖差异:
    def test_覆盖被拒时列出新旧逐项差异(self, client):
        created = _declare_vat(client, declared_vat_l1="100.00")
        assert created.status_code == 200, created.text

        data = _override_error(_declare_vat(client, declared_vat_l1="150.00"))

        changes = _changes_by_field(data)
        assert changes["declared_vat_l1"] == {
            "field": "declared_vat_l1",
            "label": "实际申报增值税",
            "old": 100.0,
            "new": 150.0,
            "delta": 50.0,
        }, changes.get("declared_vat_l1")
        # 旧快照标识、旧值、本次会写入的值都要给全，前端才能预填确认弹窗
        assert data["declaration_id"] == created.json()["data"]["id"]
        assert data["existing"]["declared_vat_l1"] == 100.0
        assert data["incoming"]["declared_vat_l1"] == 150.0
        # 覆盖不只改数字：冲红旧转账凭证这件事必须在确认前说清
        assert any("转出未交增值税凭证" in item for item in data["side_effects"])

    def test_无金额差异的重复提交仍要求确认(self, client):
        first = _declare_vat(client, declared_vat_l1="100.00")
        assert first.status_code == 200, first.text

        data = _override_error(_declare_vat(client, declared_vat_l1="100.00"))

        # 数字一模一样，但仍会删旧快照重建：changes 为空不等于可以跳过确认
        assert data["changes"] == []
        assert data["declaration_id"] == first.json()["data"]["id"]

    def test_税额变化时差异带上建议应纳(self, client):
        _declare_vat(client)
        _out_invoice("OVR-001", Decimal("10000.00"), Decimal("0.01"))

        changes = _changes_by_field(_override_error(_declare_vat(client)))

        assert changes["total_revenue_l1"]["old"] == 0.0
        assert changes["total_revenue_l1"]["new"] == 10000.0
        assert changes["output_tax_l1"]["new"] == 100.0

    def test_允许覆盖后只留一条快照且金额为新值(self, client):
        created = _declare_vat(client, declared_vat_l1="100.00")
        assert created.status_code == 200, created.text

        forced = _declare_vat(client, declared_vat_l1="150.00", force=True)
        assert forced.status_code == 200, forced.text
        assert forced.json()["data"]["declared_vat_l1"] == 150.0

        rows = [row for row in client.get(
            "/api/tax/declarations", headers=headers()).json()
            if row["period"] == VAT_PERIOD]
        assert len(rows) == 1, rows
        assert Decimal(str(rows[0]["declared_vat_l1"])) == Decimal("150.00")


class Test所得税覆盖差异:
    def test_覆盖被拒时列出官方事实差异(self, client):
        created = _declare_income(
            client, actual_tax_payable="100.00",
            declared_prepaid_cumulative="20.00", tax_supplement="80.00")
        assert created.status_code == 200, created.text

        data = _override_error(_declare_income(
            client, actual_tax_payable="250.00",
            declared_prepaid_cumulative="20.00", tax_supplement="230.00"))

        changes = _changes_by_field(data)
        assert changes["actual_tax_payable_l1"]["old"] == 100.0
        assert changes["actual_tax_payable_l1"]["new"] == 250.0
        assert changes["actual_tax_payable_l1"]["delta"] == 150.0
        assert changes["tax_supplement_l1"]["delta"] == 150.0
        # 第30行没变（20 → 20），不进差异列表
        assert "declared_prepaid_cumulative_l1" not in changes
        assert data["declaration_id"] == created.json()["data"]["declaration"]["id"]
        # 所得税覆盖不动凭证，副作用说明里要讲明
        assert any("不影响已生成的凭证" in item for item in data["side_effects"])

    def test_旧值缺失改成数字时差额留空(self, client):
        created = _declare_income(client)
        assert created.status_code == 200, created.text

        data = _override_error(_declare_income(
            client, actual_tax_payable="0", tax_supplement="0"))

        changes = _changes_by_field(data)
        # 从「未录入」变成 0 是变化，但差额无从计算，不能填 0 冒充
        assert changes["actual_tax_payable_l1"]["old"] is None
        assert changes["actual_tax_payable_l1"]["new"] == 0.0
        assert changes["actual_tax_payable_l1"]["delta"] is None

    def test_拿不到本次金额时不伪造零差异(self, db):
        from commands.base import dispatch
        from commands.tax_declaration_commands import (
            DeclareIncomeTax, prepare_income_tax_declaration)

        dispatch(DeclareIncomeTax(
            account_id=get_account_id(), operator="user", period=INCOME_PERIOD,
            special_business_prepaid=Decimal("0")), db)

        with pytest.raises(BusinessError) as failure:
            prepare_income_tax_declaration(db, get_account_id(), INCOME_PERIOD, False)

        data = failure.value.data
        assert data["changes"] == []
        # 空 changes 不能被读成「没有差异」：必须写明为什么对不了
        assert "无法逐项对比" in data["incoming_unavailable"]


class TestMCP预览同样报差异:
    def test_增值税dry_run带出覆盖差异(self, client):
        created = _declare_vat(client, declared_vat_l1="100.00")
        assert created.status_code == 200, created.text
        _bind_account()

        preview = tools.declare_vat({
            "period": VAT_PERIOD, "taxpayer_type": "small_scale",
            "declared_vat_l1": "150.00", "dry_run": True,
        })

        assert preview["existing_declaration"]["id"] == created.json()["data"]["id"]
        override = preview["override"]
        assert override["declaration_id"] == created.json()["data"]["id"]
        changes = _changes_by_field(override)
        assert changes["declared_vat_l1"]["delta"] == 50.0

    def test_所得税dry_run带出覆盖差异(self, client):
        created = _declare_income(
            client, actual_tax_payable="100.00",
            declared_prepaid_cumulative="20.00", tax_supplement="80.00")
        assert created.status_code == 200, created.text
        _bind_account()

        preview = tools.declare_income_tax({
            "period": INCOME_PERIOD, "special_business_prepaid": 0,
            "actual_tax_payable": "250.00",
            "declared_prepaid_cumulative": "20.00",
            "tax_supplement": "230.00",
            "dry_run": True,
        })

        assert preview["existing_declaration"]["period"] == INCOME_PERIOD
        changes = _changes_by_field(preview["override"])
        assert changes["tax_supplement_l1"]["old"] == 80.0
        assert changes["tax_supplement_l1"]["new"] == 230.0

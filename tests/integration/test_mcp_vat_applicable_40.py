"""Issue #40 — MCP vat/applicable 资源与统一政策函数一致。"""
from datetime import date, datetime
from decimal import Decimal

from helpers import get_account_id
from models_finance import VATDeclaration


def _declaration(db, period, revenue, start, end):
    db.add(VATDeclaration(
        account_id=get_account_id(), period=period, taxpayer_type="small_scale",
        total_revenue_l1=revenue, output_tax_l1=Decimal("0"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("0"),
        carry_forward_l1=Decimal("0"),
        period_start=start, period_end=end,
    verification_status='pending',
    ))
    db.commit()


def _use_account():
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(), "instance_id": identity["instance_id"],
    })


def test_mcp_vat_applicable_2026_boundary_is_exclusive(client, db):
    from mcp_server import resources
    _use_account()
    _declaration(db, "2027-Q2", Decimal("300000"), date(2027, 4, 1), date(2027, 6, 30))

    result = resources.read_resource("accounting://policy/vat/applicable?period=2027-Q2")

    assert result["policy_period"] == "2026-2027"
    assert result["threshold_inclusive"] is False
    assert result["is_at_or_above_threshold"] is True
    assert result["ordinary_exempt"] is False
    assert result["official_urls"]


def test_mcp_vat_applicable_2025_boundary_is_inclusive(client, db):
    from mcp_server import resources
    _use_account()
    _declaration(db, "2024-Q2", Decimal("300000"), date(2024, 4, 1), date(2024, 6, 30))

    result = resources.read_resource("accounting://policy/vat/applicable?period=2024-Q2")

    assert result["policy_period"] == "2023-2025"
    assert result["threshold_inclusive"] is True
    assert result["is_at_or_above_threshold"] is False
    assert result["ordinary_exempt"] is True
    assert "含本数" in result["threshold_rule_text"]


def test_mcp_vat_applicable_uses_period_taxpayer_type(client, db):
    """现已转一般：回溯 2024-Q3 仍按当时的小规模身份解释。"""
    from mcp_server import resources
    from models import Account, TaxpayerTypeHistory

    _use_account()
    account = db.query(Account).filter(Account.id == get_account_id()).one()
    account.taxpayer_type_l3 = "general"
    db.add(TaxpayerTypeHistory(
        account_id=account.id, taxpayer_type_l3="small_scale", effective_period="2024-01",
        effective_date=date(2024, 1, 1), basis="测试身份变更",
        confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
    db.add(TaxpayerTypeHistory(
        account_id=account.id, taxpayer_type_l3="general", effective_period="2026-01",
        effective_date=date(2026, 1, 1), basis="测试身份变更",
        confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
    db.flush()
    _declaration(db, "2024-Q3", Decimal("300000"), date(2024, 7, 1), date(2024, 9, 30))

    result = resources.read_resource("accounting://policy/vat/applicable?period=2024-Q3")

    assert result["taxpayer_type"] == "small_scale"
    assert result["policy_period"] == "2023-2025"
    assert result["threshold_inclusive"] is True
    assert result["is_at_or_above_threshold"] is False
    assert result["ordinary_exempt"] is True

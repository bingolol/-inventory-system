"""Issue #172 — MCP 政策所属期禁猜今天 + 代扣个税 hint 逐分守恒。

G-15/G-16 的 includes 只有 backend/**，mcp_server 从未被这两条规则扫到，
所以这里锁两处真实口径：
1. accounting://policy/vat 不传 ref_date 时不得回退到今天的政策。
2. create_payment 的 accounting_hint 里三个金额必须逐分满足 应发 = 实发 + 代扣。
"""
import re
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id


def _use_account():
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(), "instance_id": identity["instance_id"],
    })


def test_vat_policy_resource_without_ref_date_is_rejected(client, db):
    """缺 ref_date 必须报错，不能用 date.today() 猜所属期。"""
    from mcp_server import resources

    with pytest.raises(BusinessError) as exc:
        resources.read_resource("accounting://policy/vat")

    assert exc.value.code is ErrorCode.VAT_POLICY_REF_DATE_REQUIRED
    assert "ref_date" in exc.value.message
    assert "{" not in exc.value.message and "}" not in exc.value.message


def test_vat_policy_resource_with_ref_date_uses_that_period(client, db):
    """显式历史所属期按当期政策返回，不受今天影响。"""
    from mcp_server import resources

    result = resources.read_resource("accounting://policy/vat?ref_date=2025-06-30")

    assert result["ref_date"] == "2025-06-30"
    assert result["small_scale_policy_period"] == "2023-2025"


def test_salary_payment_hint_amounts_are_cent_exact(client, db):
    """hint 里的应发/实发/代扣逐分守恒，且不出现浮点长尾。"""
    from mcp_server import tools

    from models import BankAccount

    _use_account()
    bank = BankAccount(account_id=get_account_id(), bank_name="工资预演测试账户",
                       account_number="SYN-172", balance_l4=Decimal("0"))
    db.add(bank)
    db.commit()
    result = tools.create_payment({
        "payment_type": "salary",
        "bank_account_id": bank.id,
        "related_entity_type": "expense",
        "related_entity_id": 1,
        "amount": 0.1,
        "withholding_tax_amount": 0.2,
        "payment_method": "company",
        "payment_date": "2026-06-30",
        "dry_run": True,
    })

    hint = result["accounting_hint"]
    match = re.search(
        r"代扣个税\s*([\d.]+)\s*\(应发=([\d.]+),\s*实发=([\d.]+)\)", hint)
    assert match, f"hint 金额格式不符: {hint}"

    withheld, gross, net = (Decimal(g) for g in match.groups())
    assert gross == net + withheld, f"应发 {gross} ≠ 实发 {net} + 代扣 {withheld}"
    assert (gross, net, withheld) == (Decimal("0.30"), Decimal("0.10"), Decimal("0.20")), \
        f"hint 金额未量化到分: {hint}"

"""交付门槛：一个助手从空账本走完一轮真实录账会话。

这不是单元测试，是「助手能不能交付给用户」的整条链：开工 → 主档 → 采购 →
入库 → 销售 → 出库 → 回款 → 费用 → 往来余额 → 报表 → 待办。每一步都按
助手真实会传的参数调用，出错就停在出错那一步，并说清是哪一步。

为什么要有它：`list_sale_orders` 曾读 `SaleOrder.partner_id`（模型上只有
`customer_id`），每次调用都抛 AttributeError；单个工具各自都有用例，但没有人
从头走一遍，所以一直没人发现。整链跑通才算可交付。
"""
import pytest

from helpers import get_account_id


@pytest.fixture
def mcp(fresh_tables):
    """选中默认账本，返回 tools 模块（与助手的调用入口同一层）。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools
    finally:
        account_context._current_account_id = 0


def _call(tools, label, tool, arguments):
    """调一步；失败时把步骤名带进错误里，不用猜是哪一步断的。"""
    try:
        return tool(arguments)
    except Exception as exc:  # noqa: BLE001
        detail = getattr(exc, "message", str(exc))
        code = getattr(exc, "code", type(exc).__name__)
        raise AssertionError(f"会话在「{label}」被卡住: [{code}] {detail}") from exc


def test_一轮完整录账会话从空账本走到报表(mcp):
    tools = mcp

    enums = _call(tools, "查合法值", tools.get_enums,
                  {"names": ["payment_method", "functional_category"]})
    assert enums["values"]["expense_functional_categories"] == ["销售费用", "管理费用", "财务费用", "税金及附加"]

    _call(tools, "建供应商", tools.setup_basic_data, {"suppliers": ["会话供应商甲"]})
    _call(tools, "建客户", tools.add_customer, {"name": "会话客户甲"})
    product = _call(tools, "建商品", tools.add_product, {
        "name": "会话商品甲", "sku": "SESSION-1", "category": "商品",
        "unit": "个", "track_inventory": True})
    product_id = product["product"]["id"]

    purchase_args = {
        "supplier_name": "会话供应商甲", "purchase_date": "2026-03-02",
        "issue_date": "2026-03-02", "invoice_no": "SESSION-P-1",
        "invoice_type": "special", "amount_with_tax": 1130, "tax_amount": 130,
        "payment_method": "company", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": 100, "tax_rate": 0.13}],
    }
    dry = _call(tools, "采购预演", tools.create_purchase_order_with_invoice,
                dict(purchase_args, dry_run=True))
    assert dry["dry_run"] is True and dry["amount_with_tax"] == 1130.0

    purchase = _call(tools, "采购入账", tools.create_purchase_order_with_invoice, purchase_args)
    assert purchase["purchase_order_id"] and purchase["invoice_id"]

    stock = _call(tools, "查库存", tools.list_inventory_balances, {})
    assert stock["inventory"][0]["quantity"] == 10
    assert stock["inventory"][0]["total_value"] == 1130.0

    sale = _call(tools, "销售入账", tools.create_sale_order_with_invoice, {
        "customer_name": "会话客户甲", "sale_date": "2026-03-05",
        "issue_date": "2026-03-05", "invoice_no": "SESSION-S-1",
        "invoice_type": "ordinary", "amount_with_tax": 2020, "tax_amount": 20,
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 5,
                   "unit_price": 400, "tax_rate": 0.01}],
    })
    sale_order_id = sale["sale_order_id"]

    stock = _call(tools, "查库存出库后", tools.list_inventory_balances, {})
    assert stock["inventory"][0]["quantity"] == 5

    # 收款前先按助手的方式查单：这条路径曾经必崩
    orders = _call(tools, "查销售单", tools.list_sale_orders, {"limit": 5})
    assert orders["sale_orders"][0]["id"] == sale_order_id
    assert orders["sale_orders"][0]["customer_id"] is not None
    assert orders["has_more"] is False and orders["total"] == 1

    receipt = _call(tools, "收款", tools.create_receipt, {
        "sale_order_id": sale_order_id, "amount": 2020,
        "receipt_method": "company", "receipt_date": "2026-03-06",
    })
    assert receipt["ok"] is True

    _call(tools, "费用", tools.create_expense, {
        "category": "办公用品", "functional_category": "管理费用",
        "amount": 200, "expense_date": "2026-03-07",
        "payment_method": "company", "description": "纸张",
    })

    suppliers = _call(tools, "供应商对账", tools.list_partner_balances, {
        "party_type": "supplier", "start_date": "2026-01-01", "end_date": "2026-03-31"})
    assert suppliers["partner_balances"]["summary"]["total_current"] == 1130.0

    balance_sheet = _call(tools, "资产负债表", tools.get_balance_sheet, {"date": "2026-03-31"})
    summary = balance_sheet["summary"]
    assert summary["total_assets"] == pytest.approx(
        summary["total_liabilities"] + summary["total_equity"], abs=0.01)

    income = _call(tools, "利润表", tools.get_income_statement,
                   {"start_date": "2026-01-01", "end_date": "2026-03-31"})
    assert income["income_statement"]["revenue"]["value"] == 2000.0
    assert income["income_statement"]["administrative_expenses"]["value"] == 200.0

    recent = _call(tools, "最近操作", tools.list_recent_operations, {"limit": 5})
    assert recent["operations"][0]["created_at"]

    todos = _call(tools, "待办", tools.get_business_todos, {"as_of": "2026-03-31"})
    assert todos["items"]

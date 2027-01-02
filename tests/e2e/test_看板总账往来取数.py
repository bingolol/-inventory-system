"""专项测试：看板应收/应付接总账（#174）

原始故障：看板「别人欠我 / 我欠别人」在前端拉销售单与采购单列表
（`page_size: 1000`），筛未结单后 `reduce` 求和。两个错同时犯：
订单含税合计不是总账发生额，且订单数超过 1000 就静默少算。

票面要求应收再加 `1131`（未开票销售）。开工核实后端，该前提不成立：
- `1131` 不在 `CHART_OF_ACCOUNTS`，全仓 `backend/**/*.py` 零命中；
- 销售凭证无条件借 1122（`engine_journal._build_sale_order`），不看是否开票；
- `POST /api/sales` 已停用，销售只能由发票驱动（不存在无票收入兜底）。

所以判据**从账套派生**而不是照抄文档：应收真相源 = 账套里 `asset_receivable`
类型的全部科目借方余额之和。将来若真新增 1131，判据自动扩成两项，
看板或资产负债表少读一个就会红 —— 而不是把一个不存在的科目写成死断言。
"""
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from account_codes import ACCOUNTS_PAYABLE, CHART_OF_ACCOUNTS
# 必须调用时属性查找 database.SessionLocal（与 app 的 get_db 同一解析规则）：
# full 按字母序先收 e2e 再收 integration，后者在收集期把 database.SessionLocal
# 全局换到临时库；模块级 `from database import SessionLocal` 会绑在换库前的
# 工作区库上，直读断言与 HTTP 造数各看一个库（本文件 3 条并行红的根因）。
import database
from helpers import extract_data, get_entity_id
from utils import end_of_day
from crud.finance._snapshot import LedgerSnapshot

FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
DASHBOARD_SOURCE = FRONTEND_ROOT / "src" / "composables" / "useDashboardData.js"
DASHBOARD_VIEW = FRONTEND_ROOT / "src" / "views" / "Dashboard.vue"
# 两个看板共用同一个取数模块（#355）：财务总览也在链上，形态封锁对两页同时生效。
DASHBOARD_CHAIN_FILES = (
    DASHBOARD_SOURCE,
    DASHBOARD_VIEW,
    FRONTEND_ROOT / "src" / "views" / "FinancialOverview.vue",
)

# 票面归一表：看板往来字段 → 资产负债表响应键（1122 借方 / 2202 贷方）
EXPECTED_LEDGER_FIELD_KEYS = {
    "total_receivable": "accounts_receivable",
    "total_payable": "accounts_payable",
}

# 造一笔未收款销售（借 1122）与一笔挂账费用（贷 2202）的金额，
# 用来保证相等断言不是「空库两边都是 0」的永真
SALE_AMOUNT = Decimal("2345.67")
EXPENSE_AMOUNT = Decimal("456.78")
# 部分收款金额：收款后这张单派生成 partial（#179 起状态按累计净收款算，不再收款即 paid），
# 从 unpaid 集合里消失，旧看板口径会把剩余欠款整单漏掉，新口径按总账余额仍然计到
PARTIAL_RECEIPT = Decimal("1000.00")

_MAPPING_RE = re.compile(
    r"export const DASHBOARD_LEDGER_FIELD_KEYS\s*=\s*\{(?P<body>.*?)\n\}", re.S
)
_ENTRY_RE = re.compile(r"(?P<field>[\w]+)\s*:\s*['\"](?P<key>[^'\"]+)['\"]")


def _dashboard_ledger_field_keys():
    source = DASHBOARD_SOURCE.read_text(encoding="utf-8")
    match = _MAPPING_RE.search(source)
    assert match, (
        "看板取数映射 DASHBOARD_LEDGER_FIELD_KEYS 不在了：改看板往来来源时必须同步维护这张表，"
        "否则键名漂移又会被静默折算成 0（#169 的原始故障形态）"
    )
    return {m.group("field"): m.group("key") for m in _ENTRY_RE.finditer(match.group("body"))}


def _receivable_account_codes():
    """应收科目从账套派生，不从文档抄。"""
    return [code for code, _name, kind in CHART_OF_ACCOUNTS if kind == "asset_receivable"]


def _ledger_balances(db, account_id, query_date):
    """独立复算总账余额：应收 = 全部应收科目借方之和，应付 = 应付科目贷方余额。

    截止口径与 read_balance_sheet 一致（当日 end_of_day）。
    """
    cutoff = end_of_day(datetime.combine(query_date, datetime.min.time()))
    sn = LedgerSnapshot(db, account_id, bs_cutoff=cutoff)
    receivable = sum((sn.bal(code) for code in _receivable_account_codes()), Decimal("0"))
    payable = sn.crd(ACCOUNTS_PAYABLE)
    return receivable, payable


def _unpaid_orders(client):
    """旧口径的原料：看板曾经把这张「未结单」列表在前端 reduce 求和。"""
    orders = client.get("/api/sales", params={"page": 1, "page_size": 1000}).json()["items"]
    return {o["id"]: o for o in orders}, sum(
        (Decimal(str(o["total_price"])) for o in orders if o["payment_status"] == "unpaid"),
        Decimal("0"),
    ).quantize(Decimal("0.01"))


@pytest.fixture(scope="module")
def ar_ap_activity(client, account_id):
    """造出非零的应收与应付，并记录造数前后的两套口径。

    取数一律按「本次造数带来的增量」而不是绝对值：e2e 目录共用同一个测试库，
    同批别的模块（如 test_操作日志.py）也会留下未结销售单，绝对值比较会把它们的
    钱算进来，判据就随执行顺序漂。增量只含本票造的这张单，前后差才是可复现的。
    """
    tag = date.today().strftime("%Y%m%d%H%M%S")
    db = database.SessionLocal()
    try:
        receivable_before, _payable_before = _ledger_balances(db, account_id, date.today())
    finally:
        db.close()
    _orders_before, legacy_before = _unpaid_orders(client)

    product = client.post("/api/products", json={
        "purchase_price": "0.00", "min_stock": 0, "initial_stock": 0,
        "name": f"看板往来服务{tag}", "sku": f"DSH-SVC-{tag}",
        "unit": "次", "sale_price": "100.00", "track_inventory": False, "category": "服务",
    })
    assert product.status_code in (200, 201), product.text
    product_id = get_entity_id(product.json())

    customer = client.post("/api/customers", json={
        "name": f"看板往来客户{tag}", "confirm_duplicate_name": False,
    })
    assert customer.status_code == 200, customer.text
    customer_id = get_entity_id(customer.json())
    assert customer_id

    sale = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"DSH-OUT-{tag}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": str(SALE_AMOUNT), "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": f"看板往来客户{tag}", "seller_name": "本公司",
        "buyer_name": f"看板往来客户{tag}",
        "partner_id": customer_id,
        "issue_date": date.today().isoformat(), "sale_order_action": "auto_create",
        "business_date": date.today().isoformat(),
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": str(SALE_AMOUNT), "tax_rate": "0"}],
    })
    assert sale.status_code in (200, 201), sale.text
    sale_data = extract_data(sale.json())
    sale_order_id = sale_data.get("related_order_id") or get_entity_id(sale.json())
    assert sale_order_id, f"未取到自动生成销售单ID：{sale.json()}"

    bank = client.post("/api/bank-accounts", json={
        "bank_name": "看板往来银行", "account_number": f"DSH-BANK-{tag}", "balance": 0,
    })
    assert bank.status_code in (200, 201), bank.text
    bank_account_id = bank.json()["id"]

    receipt = client.post("/api/receipts", json={
        "receipt_method": 'company',
        "sale_order_id": sale_order_id,
        "amount": float(PARTIAL_RECEIPT),
        "receipt_date": date.today().isoformat(),
        "description": f"看板往来部分收款{tag}",
        "bank_account_id": bank_account_id,
    })
    assert receipt.status_code in (200, 201), receipt.text

    expense = client.post("/api/expenses", json={
        "payment_method": 'company', "payment_status": 'unpaid',
        "category": "办公用品", "functional_category": "管理费用",
        "amount": float(EXPENSE_AMOUNT), "expense_date": date.today().isoformat(),
        "description": f"看板往来挂账费用{tag}",
    })
    assert expense.status_code in (200, 201), expense.text

    db = database.SessionLocal()
    try:
        receivable, payable = _ledger_balances(db, account_id, date.today())
    finally:
        db.close()
    _orders_after, legacy_after = _unpaid_orders(client)
    return {
        "query_date": date.today(),
        "receivable": receivable,
        "payable": payable,
        "sale_order_id": sale_order_id,
        "receivable_before": receivable_before,
        "legacy_before": legacy_before,
        "legacy_after": legacy_after,
        "orders_after": _orders_after,
    }


def test_receivable_codes_derived_from_chart():
    """应收科目就是账套里的 asset_receivable 集合（当前只有 1122，1131 不存在）"""
    assert _receivable_account_codes(), "账套里没有任何 asset_receivable 科目，判据失去来源"
    chart_codes = [code for code, _name, _kind in CHART_OF_ACCOUNTS]
    assert "1131" not in chart_codes, (
        "1131 已进账套：docs/架构/单一真相源原则.md §2.3 那一行不再是空口径，"
        "必须同步扩资产负债表与看板取数（#159 与本票）"
    )


def test_dashboard_receivable_mapping_matches_ledger_columns():
    """看板往来字段映射逐字段等于票面归一表（总账 1122 借方 / 2202 贷方）"""
    assert _dashboard_ledger_field_keys() == EXPECTED_LEDGER_FIELD_KEYS


def test_dashboard_ledger_keys_exist_in_balance_sheet_response(client):
    """键对照：看板实际所读的每个键都在资产负债表真实响应里，缺一个就红"""
    response = client.get(
        "/api/financial-reports/balance-sheet",
        params={"date": date.today().isoformat()},
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    read_keys = set(_dashboard_ledger_field_keys().values())
    missing = sorted(read_keys - set(payload))
    assert not missing, f"看板取数键 {missing} 不在资产负债表响应里；实际返回键：{sorted(payload)}"

    # 家数两行原本从被截断的订单列表里去重得来，删掉列表调用后不得再有残留
    for stale_key in ("unpaid_customer_count", "unpaid_supplier_count"):
        assert stale_key not in read_keys


def test_dashboard_receivable_equals_ledger_balance(client, ar_ap_activity):
    """看板「别人欠我」== 总账应收科目借方余额（独立查 AccountMoveLine 复算）"""
    activity = ar_ap_activity
    query_date, receivable = activity["query_date"], activity["receivable"]
    assert receivable != 0, "造数失败：应收为 0 会让相等断言变成空库永真"

    response = client.get(
        "/api/financial-reports/balance-sheet", params={"date": query_date.isoformat()}
    )
    assert response.status_code == 200, response.text
    displayed = Decimal(str(response.json()["accounts_receivable"]))
    assert displayed == receivable.quantize(Decimal("0.01")), (
        f"看板应收 {displayed} 不等于总账应收余额 {receivable}"
    )


def test_dashboard_payable_equals_ledger_2202_credit(client, ar_ap_activity):
    """看板「我欠别人」== 总账 2202 贷方余额，不再是未付清采购单整单金额之和"""
    activity = ar_ap_activity
    query_date, payable = activity["query_date"], activity["payable"]
    assert payable != 0, "造数失败：应付为 0 会让相等断言变成空库永真"

    response = client.get(
        "/api/financial-reports/balance-sheet", params={"date": query_date.isoformat()}
    )
    assert response.status_code == 200, response.text
    displayed = Decimal(str(response.json()["accounts_payable"]))
    assert displayed == payable.quantize(Decimal("0.01")), (
        f"看板应付 {displayed} 不等于总账 2202 贷方余额 {payable}"
    )


def test_receivable_differs_from_unpaid_order_sum_after_partial_receipt(client, ar_ap_activity):
    """口径差证：收过部分款的销售单，旧口径会整单漏掉剩余欠款。

    这条不是为了断言旧算法等于某个数，而是为了让「看板应收 == 未结单合计」这种
    巧合相等的实现永远红 —— 全单未付时两个口径数值相同，只有收过款才能区分开。
    用增量（本次造数带来的差）而不是绝对值比较：同库别的模块也留未结单，绝对值
    会把它们的钱混进两边，判据随执行顺序漂。
    """
    activity = ar_ap_activity
    query_date, receivable, sale_order_id = (
        activity["query_date"], activity["receivable"], activity["sale_order_id"])
    target = activity["orders_after"].get(sale_order_id)
    assert target, f"未找到自动生成的销售单 {sale_order_id}"
    assert target["payment_status"] != "unpaid", (
        f"该单仍标记未收款（{target['payment_status']}），两个口径会恰好相等，判据退化成永真。"
        "注：cash_commands 收款后无条件置 paid，见本票报告的同类发现"
    )

    remaining = (SALE_AMOUNT - PARTIAL_RECEIPT).quantize(Decimal("0.01"))
    ledger_delta = (receivable - activity["receivable_before"]).quantize(Decimal("0.01"))
    legacy_delta = (activity["legacy_after"] - activity["legacy_before"]).quantize(Decimal("0.01"))

    # 新口径：这张单的剩余欠款全额进总账应收
    assert ledger_delta == remaining, (
        f"总账应收增量 {ledger_delta} 应等于剩余欠款 {remaining}（借 1122 {SALE_AMOUNT}，收款 {PARTIAL_RECEIPT}）"
    )
    # 旧口径：同一张单在未结单集合里一分钱都不剩
    assert legacy_delta == Decimal("0"), (
        f"旧口径的未结单合计增量 {legacy_delta} 应为 0 —— 一旦它开始计到部分收款的单，"
        "本判据的前提就变了，要重新核对收款后 payment_status 的写法"
    )

    displayed = Decimal(str(client.get(
        "/api/financial-reports/balance-sheet", params={"date": query_date.isoformat()}
    ).json()["accounts_receivable"]))
    assert displayed == receivable.quantize(Decimal("0.01")), (
        f"看板应收 {displayed} 应等于总账 {receivable}，而不是未结单口径"
    )


def test_dashboard_chain_has_no_order_list_amount_aggregation():
    """形态封锁：看板链路上不得再出现订单列表金额聚合与被截断的 page_size"""
    for path in DASHBOARD_CHAIN_FILES:
        source = path.read_text(encoding="utf-8")
        name = path.name
        assert "page_size: 1000" not in source, f"{name} 仍在用 page_size:1000 拉全量列表"
        assert "unpaid_customer_count" not in source, f"{name} 仍输出未回款客户家数"
        assert "unpaid_supplier_count" not in source, f"{name} 仍输出未付供应商家数"

    source = DASHBOARD_SOURCE.read_text(encoding="utf-8")
    assert "getPurchases" not in source, "useDashboardData.js 仍在拉采购单列表算金额"
    assert ".reduce(" not in source, "useDashboardData.js 仍有前端金额求和"

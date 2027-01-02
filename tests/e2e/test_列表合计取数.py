"""专项测试：列表「合计」一律由后端聚合，不得对已加载分页求和（#180）

原始故障形态（#174）：前端把「期间合计/筛选合计」显示成当前页 reduce 之和，
数据超过一页就静默少算。#174 已修好看板与费用页；本文件覆盖票面 8 处存量
（InvoiceList / useList / useMonthTotal / FundTransactions / BankAccounts /
VATReportSection / FixedAssetsTab / sales·purchases 合计行）：

- 后端为每处列表响应返回整个筛选集的 `summary`（查询侧 SQL 聚合）；
- 前端改读后端合计，标签与口径同步，英文内部标识不外泄；
- 每处造**超过一页**（21 条 > 默认 20，或 page_size=1）的数据，
  断言合计=全量之和而不是第一页之和（空库/单页通过不算覆盖）；
- 源码扫描护栏用**文件清单**锁死"取数链路不得出现列表金额聚合"；
- 与 #170 对齐：新字段必须出现在 OpenAPI 契约里且为必填。

判据形态照抄 `test_看板总账往来取数.py`（源码扫描）与 `test_费用页合计取数.py`
（后端合计与页面显示一致 + 增量断言防空库永真）。

票面 8 处的分页事实结论（默认 page_size=20，后端 total 为整个筛选集条数）：

| 位置 | 结论 | 本文件的判据 |
|------|------|--------------|
| `InvoiceList.vue` 三项合计 | 确认会少算（发票列表分页） | `test_invoice_list_summary_covers_whole_filter_not_the_page` + `frontend/tests/unit/useListSummary.test.js` |
| `useList.js` 通用合计行 | 确认会少算（销售/采购列表分页） | 上面两条 + `test_sales/purchases_list_summary_total_price_covers_all_orders` |
| `useMonthTotal.js` 本月合计 | 确认会少算（对已加载页 filter 后求和） | 已删除，`test_use_month_total_composable_is_gone` + 收/付款 `month_total` 用例 |
| `FundTransactions.vue` | 确认会少算（收支流水分页） | `test_receipts/payments_summary_amount_and_month_totals` |
| `BankAccounts.vue` 流入/流出 | 确认会少算，且旧参数 `limit` 后端不识别，实际只加载 20 条 | `test_bank_transactions_summary_covers_account_not_the_page` |
| `VATReportSection.vue` 涉及发票 | 全量集合内求和，条数不会少算，但口径与申报表无锁 | `test_tax_report_invoice_summary_caliber_locks` + 口径相等用例 |
| `FixedAssetsTab.vue` 原值/折旧 | 确认会少算（资产列表默认 20 条一页） | `test_fixed_assets_summary_covers_whole_filter_not_the_page` |
| `OrderListView.vue` / `useOrderForm.js` 明细合计 | **明确安全区**：录入、编辑行明细，不是分页响应；列表仅读 `getSummaries` | `test_order_list_view_quantity_reduce_stays_on_entry_form_lines` 锁死边界，防改成对列表求和 |
"""
import ast
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from helpers import extract_data, get_entity_id

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ROOT = REPO_ROOT / "frontend"
Q2 = Decimal("0.01")

# ── 造数规模：全部 > 默认 page_size=20，"本页之和 ≠ 全量之和"必然成立 ──
OVER_PAGE_COUNT = 21
OUT_UNIT = Decimal("11.11")     # 销项发票单价（0 税率，不含税=价税合计）
IN_UNIT = Decimal("13.13")      # 进项发票单价
RECEIPT_UNIT = Decimal("5.00")  # 单笔收款
RECEIPT_PREV = Decimal("7.77")  # 上月收款（月窗口判据）
PAYMENT_UNIT = Decimal("6.06")  # 单笔付款
PAYMENT_PREV = Decimal("7.00")   # 上月付款（不超过上月独立采购单的实际应付 13.13）
BANK_IN_COUNT = 11
BANK_IN_UNIT = Decimal("4.00")
BANK_OUT_COUNT = 10
BANK_OUT_UNIT = Decimal("6.00")
FA_UNIT = Decimal("1000.00")    # 固定资产原值

# 票面已改造的取数链路文件清单（源码扫描判据，不用注释作依据）。
# 新增列表页合计必须走后端 summary，并把文件登记到这里。
AGGREGATION_BANNED_FILES = (
    "src/composables/useList.js",
    "src/components/invoices/InvoiceList.vue",
    "src/views/FundTransactions.vue",
    "src/views/BankAccounts.vue",
    "src/views/Invoices.vue",
    "src/components/VATReportSection.vue",
    "src/components/FixedAssetsTab.vue",
)

# 同一清单的后端一侧：#180 改动过的列表/报表端点与 crud。
# 判据是"合计表达式不得引用被分页切片出来的名字"，用 AST 取，不看注释。
BACKEND_SUMMARY_FILES = (
    "backend/crud/orders.py",
    "backend/routers/bank_transactions.py",
    "backend/routers/fixed_assets.py",
    "backend/routers/invoices.py",
    "backend/routers/payments.py",
    "backend/routers/purchases.py",
    "backend/routers/receipts.py",
    "backend/routers/sales.py",
    "backend/routers/tax.py",
)

MONTH_FIRST = date.today().replace(day=1)
PREV_MONTH_FIRST = (MONTH_FIRST - timedelta(days=1)).replace(day=1)


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Q2)


def _snap(client, path, params=None):
    p = {"page": 1, "page_size": 1}
    p.update(params or {})
    response = client.get(path, params=p)
    assert response.status_code == 200, f"{path} -> {response.text[:400]}"
    return response.json()


def _quick_invoice(client, *, tag, index, direction, unit, product_id,
                   counterparty, partner_id, business_day):
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"180-{'OUT' if direction == 'out' else 'IN'}-{tag}-{index}",
        "direction": direction, "invoice_type": "ordinary",
        "amount_with_tax": str(unit), "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": counterparty,
        "seller_name": "本公司" if direction == "out" else counterparty,
        "buyer_name": counterparty if direction == "out" else "本公司",
        "issue_date": business_day.isoformat(),
        "business_date": business_day.isoformat(),
        "partner_id": partner_id,
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": str(unit), "tax_rate": "0"}],
    }
    if direction == "out":
        payload["sale_order_action"] = "auto_create"
    else:
        payload["purchase_order_action"] = "auto_create"
        payload["payment_method"] = "company"
        payload["purpose"] = "resale"
    response = client.post("/api/invoices/quick", json=payload)
    assert response.status_code in (200, 201), response.text[:600]
    body = response.json()
    data = extract_data(body) or {}
    entity = body.get("entity") or {}
    order_id = (data.get("related_order_id")
                or entity.get("sale_order_id") or entity.get("purchase_order_id"))
    assert order_id, f"未取到发票驱动自动生成的订单ID：{response.text[:400]}"
    return order_id


def _new_partner(client, collection, name):
    response = client.post(f"/api/{collection}", json={
        "name": name, "confirm_duplicate_name": False,
    })
    assert response.status_code in (200, 201), response.text
    return get_entity_id(response.json())


@pytest.fixture(scope="module")
def over_page_fixture(client, account_id):
    """造 8 条链路的「超过一页」数据，返回每条链路的 before/after 快照与期望增量。

    取增量而不是绝对值：同库别的应用用例也留数据，绝对值判据会随执行顺序漂
    （口径同 test_看板总账往来取数.py / test_费用页合计取数.py）。
    """
    tag = datetime.now().strftime("%m%d%H%M%S%f")

    product = client.post("/api/products", json={
        "min_stock": 0, "initial_stock": 0,
        "name": f"180分页合计服务{tag}", "sku": f"P180-{tag}",
        "unit": "次", "purchase_price": 0, "sale_price": "100.00", "track_inventory": False, "category": "服务",
    })
    assert product.status_code in (200, 201), product.text
    product_id = get_entity_id(product.json())

    # 收付款共用的资金银行账户（预存大额，避免付款时透支拒绝）
    cash_account = client.post("/api/bank-accounts", json={
        "bank_name": "180资金银行", "account_number": f"CASH{tag}", "balance": 0,
    })
    assert cash_account.status_code in (200, 201), cash_account.text
    cash_id = cash_account.json()["id"]
    fund = client.post("/api/bank-transactions", json={
        "bank_account_id": cash_id, "transaction_type": "inflow",
        "amount": "50000.00", "transaction_date": PREV_MONTH_FIRST.isoformat(),
        "description": "180资金注入",
    })
    assert fund.status_code in (200, 201), fund.text

    supplier_name = f"180分页合计供应商{tag}"
    supplier_id = _new_partner(client, "suppliers", supplier_name)
    # 上月收付款必须有上月真实原单。先建独立原单再取列表 before；
    # 后续入账仍是 21 笔本月 + 1 笔上月，不挪金额、不超收、不用本月原单倒签。
    prev_customer_name = f"180分页上月客户{tag}"
    prev_customer_id = _new_partner(client, "customers", prev_customer_name)
    prev_sale_order = _quick_invoice(
        client, tag=tag, index="prev", direction="out", unit=OUT_UNIT,
        product_id=product_id, counterparty=prev_customer_name,
        partner_id=prev_customer_id, business_day=PREV_MONTH_FIRST)
    prev_purchase_order = _quick_invoice(
        client, tag=tag, index="prev", direction="in", unit=IN_UNIT,
        product_id=product_id, counterparty=supplier_name,
        partner_id=supplier_id, business_day=PREV_MONTH_FIRST)

    before = {
        "invoices_out": _snap(client, "/api/invoices", {"direction": "out"}),
        "sales": _snap(client, "/api/sales"),
        "purchases": _snap(client, "/api/purchases"),
        "receipts": _snap(client, "/api/receipts"),
        "payments": _snap(client, "/api/payments"),
        "assets": _snap(client, "/api/fixed-assets", {"page_size": 20}),
        "tax_report": _snap(client, "/api/tax-report", {
            "year": date.today().year, "quarter": (date.today().month - 1) // 3 + 1}),
    }

    sale_order_ids = []
    for i in range(OVER_PAGE_COUNT):
        customer_name = f"180分页销方{tag}{i}"
        customer_id = _new_partner(client, "customers", customer_name)
        sale_order_ids.append(_quick_invoice(
            client, tag=tag, index=i, direction="out",
            unit=OUT_UNIT, product_id=product_id, counterparty=customer_name,
            partner_id=customer_id, business_day=date.today()))

    purchase_order_ids = []
    for i in range(OVER_PAGE_COUNT):
        purchase_order_ids.append(_quick_invoice(
            client, tag=tag, index=i, direction="in",
            unit=IN_UNIT, product_id=product_id, counterparty=supplier_name,
            partner_id=supplier_id, business_day=date.today()))

    # 银行流水链：独立账户、快照紧贴造数，收付款的银行流水不再混入该账户
    # （开户不允许录期初余额，先用一笔流入注资 500 防流出透支；快照按增量断言）
    bank_account = client.post("/api/bank-accounts", json={
        "bank_name": "180判据银行", "account_number": f"BANK{tag}", "balance": 0,
    })
    assert bank_account.status_code in (200, 201), bank_account.text
    bank_id = bank_account.json()["id"]
    seed = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id, "transaction_type": "inflow",
        "amount": "500.00", "transaction_date": f"{date.today().isoformat()}T00:00:00",
        "description": "180判据账户注资",
    })
    assert seed.status_code in (200, 201), seed.text
    bank_before = _snap(client, "/api/bank-transactions", {"bank_account_id": bank_id})
    for i in range(OVER_PAGE_COUNT):
        inflow = i < BANK_IN_COUNT
        tx = client.post("/api/bank-transactions", json={
            "bank_account_id": bank_id,
            "transaction_type": "inflow" if inflow else "outflow",
            "amount": str(BANK_IN_UNIT if inflow else BANK_OUT_UNIT),
            "transaction_date": f"{date.today().isoformat()}T00:00:00",
            "description": f"180流水判据{tag}-{i}",
        })
        assert tx.status_code in (200, 201), tx.text
    bank_after = _snap(client, "/api/bank-transactions", {"bank_account_id": bank_id})

    # 收款：1 笔上月 + 21 笔本月（各有真实原销售单和显式幂等键）
    prev_receipt = client.post("/api/receipts", json={
        "receipt_method": 'company',
        "sale_order_id": prev_sale_order,
        "amount": str(RECEIPT_PREV),
        "receipt_date": f"{PREV_MONTH_FIRST.isoformat()}T12:00:00",
        "description": f"180上月收款{tag}",
        "bank_account_id": cash_id,
        "idempotency_key": f"g180-r-{tag}-prev",
    })
    assert prev_receipt.status_code in (200, 201), prev_receipt.text[:400]
    for i in range(OVER_PAGE_COUNT):
        receipt = client.post("/api/receipts", json={
            "receipt_method": 'company',
            "sale_order_id": sale_order_ids[i],
            "amount": str(RECEIPT_UNIT),
            "receipt_date": f"{date.today().isoformat()}T12:00:00",
            "description": f"180收款判据{tag}-{i}",
            "bank_account_id": cash_id,
            "idempotency_key": f"g180-r-{tag}-{i}",
        })
        assert receipt.status_code in (200, 201), receipt.text[:400]
    # 付款：1 笔上月 + 21 笔本月（各有真实原采购单）
    prev_payment = client.post("/api/payments", json={
        "payment_method": 'company', "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": prev_purchase_order,
        "amount": str(PAYMENT_PREV),
        "payment_date": f"{PREV_MONTH_FIRST.isoformat()}T12:00:00",
        "description": f"180上月付款{tag}",
        "bank_account_id": cash_id,
        "idempotency_key": f"g180-p-{tag}-prev",
    })
    assert prev_payment.status_code in (200, 201), prev_payment.text[:400]
    for i in range(OVER_PAGE_COUNT):
        payment = client.post("/api/payments", json={
            "payment_method": 'company', "withholding_tax_amount": 0,
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": purchase_order_ids[i],
            "amount": str(PAYMENT_UNIT),
            "payment_date": f"{date.today().isoformat()}T12:00:00",
            "description": f"180付款判据{tag}-{i}",
            "bank_account_id": cash_id,
            "idempotency_key": f"g180-p-{tag}-{i}",
        })
        assert payment.status_code in (200, 201), payment.text[:400]
    for i in range(OVER_PAGE_COUNT):
        asset = client.post("/api/fixed-assets", json={
            "depreciation_method": '年限平均法', "tax_rate": 0, "payment_method": 'company',
            "asset_code": f"180-FA-{tag}-{i}", "name": f"180判据资产{i}",
            "category": "电子设备", "original_value": str(FA_UNIT),
            "salvage_rate": "0.05", "useful_life": 12,
            "start_date": date.today().isoformat(),
            "accumulated_depreciation": "0", "status": "在用",
        })
        assert asset.status_code in (200, 201), asset.text[:400]

    after = {
        "invoices_out": _snap(client, "/api/invoices", {"direction": "out"}),
        "sales": _snap(client, "/api/sales"),
        "purchases": _snap(client, "/api/purchases"),
        "receipts": _snap(client, "/api/receipts"),
        "payments": _snap(client, "/api/payments"),
        "assets": _snap(client, "/api/fixed-assets", {"page_size": 20}),
        "tax_report": _snap(client, "/api/tax-report", {
            "year": date.today().year, "quarter": (date.today().month - 1) // 3 + 1}),
    }
    return {"before": before, "after": after, "bank": (bank_before, bank_after),
            "bank_id": bank_id}


def _assert_pagination_acted(payload, expect_rows):
    """快照参数固定 page_size=1：后端合计覆盖整个筛选集、页面只回 1 行。

    两个方向都要钉：只回 1 行证明"截断"场景真的成立（否则合计=全量=本页，
    断言退化成永真）；total >= expect_rows 证明数据量确实超过一页。
    """
    assert len(payload["items"]) == 1, "分页本身应只返回 1 行，截断场景没成立"
    assert payload["total"] >= expect_rows, (
        f"筛选集应至少 {expect_rows} 条（超过默认 20 的一页），实际 {payload['total']}"
    )


# ── 1) 发票列表（InvoiceList.vue 的「筛选合计」）──

def test_invoice_list_summary_covers_whole_filter_not_the_page(over_page_fixture):
    before = over_page_fixture["before"]["invoices_out"]
    after = over_page_fixture["after"]["invoices_out"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT, (
        f"销项发票应新增 {OVER_PAGE_COUNT} 张（超过一页）：{before['total']} → {after['total']}"
    )
    _assert_pagination_acted(after, OVER_PAGE_COUNT)
    assert "summary" in after, f"/api/invoices 未返回 summary；实际键：{sorted(after)}"
    expected = (OUT_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    summary_delta = _money(after["summary"]["amount_with_tax"]) - _money(before["summary"]["amount_with_tax"])
    assert summary_delta == expected, (
        f"后端价税合计应加 {expected}，实际加 {summary_delta}"
    )
    without_delta = _money(after["summary"]["amount_without_tax"]) - _money(before["summary"]["amount_without_tax"])
    assert without_delta == expected, "不含税合计增量应等于全量新增发票之和"
    tax_delta = _money(after["summary"]["tax_amount"]) - _money(before["summary"]["tax_amount"])
    assert tax_delta == Decimal("0.00"), "0 税率批次税额合计增量应为 0"
    # 旧写法的产物：本页 1 行之和 ≠ 全量 21 行之和（相等说明分页没生效或数据不够）
    page_sum = sum(_money(i["amount_with_tax"]) for i in after["items"])
    assert page_sum != summary_delta, "本页之和恰好等于全量增量，判据退化成永真"


# ── 2) 销售/采购列表合计行（useList.summaryColumn='total_price'）──

def test_sales_list_summary_total_price_covers_all_orders(over_page_fixture):
    before = over_page_fixture["before"]["sales"]
    after = over_page_fixture["after"]["sales"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT
    _assert_pagination_acted(after, OVER_PAGE_COUNT)
    assert "summary" in after, f"/api/sales 未返回 summary；实际键：{sorted(after)}"
    expected = (OUT_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    delta = _money(after["summary"]["total_price"]) - _money(before["summary"]["total_price"])
    assert delta == expected, f"销售列表全量合计应加 {expected}，实际加 {delta}"
    page_sum = sum(_money(o["total_price"]) for o in after["items"])
    assert page_sum != delta, "第一页之和等于全量合计，说明分页判据没构造出来"


def test_purchases_list_summary_total_price_covers_all_orders(over_page_fixture):
    before = over_page_fixture["before"]["purchases"]
    after = over_page_fixture["after"]["purchases"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT
    _assert_pagination_acted(after, OVER_PAGE_COUNT)
    expected = (IN_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    delta = _money(after["summary"]["total_price"]) - _money(before["summary"]["total_price"])
    assert delta == expected, f"采购列表全量合计应加 {expected}，实际加 {delta}"
    page_sum = sum(_money(o["total_price"]) for o in after["items"])
    assert page_sum != delta, "第一页之和等于全量合计，说明分页判据没构造出来"


# ── 3+4) 收/付款列表（FundTransactions.vue：本月合计与全量合计）──

def test_receipts_summary_amount_and_month_totals(over_page_fixture):
    before = over_page_fixture["before"]["receipts"]
    after = over_page_fixture["after"]["receipts"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT + 1
    _assert_pagination_acted(after, OVER_PAGE_COUNT)
    all_delta = _money(after["summary"]["amount_total"]) - _money(before["summary"]["amount_total"])
    month_delta = _money(after["summary"]["month_total"]) - _money(before["summary"]["month_total"])
    assert all_delta == (RECEIPT_UNIT * OVER_PAGE_COUNT + RECEIPT_PREV).quantize(Q2)
    assert month_delta == (RECEIPT_UNIT * OVER_PAGE_COUNT).quantize(Q2), (
        "本月合计不得把上月收款算进来（月窗口由后端判定）"
    )
    assert all_delta != month_delta, "全量与本月增量相同说明上月那笔没构造成功"
    page_sum = sum(_money(r["amount"]) for r in after["items"])
    assert page_sum != all_delta, "本页之和等于全量合计，说明分页判据没构造出来"


def test_payments_summary_amount_and_month_totals(over_page_fixture):
    before = over_page_fixture["before"]["payments"]
    after = over_page_fixture["after"]["payments"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT + 1
    _assert_pagination_acted(after, OVER_PAGE_COUNT)
    all_delta = _money(after["summary"]["amount_total"]) - _money(before["summary"]["amount_total"])
    month_delta = _money(after["summary"]["month_total"]) - _money(before["summary"]["month_total"])
    assert all_delta == (PAYMENT_UNIT * OVER_PAGE_COUNT + PAYMENT_PREV).quantize(Q2)
    assert month_delta == (PAYMENT_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    assert all_delta != month_delta
    page_sum = sum(_money(p["amount"]) for p in after["items"])
    assert page_sum != all_delta, "本页之和等于全量合计，说明分页判据没构造出来"


# ── 5) 银行流水（BankAccounts.vue 累计流入/流出）──

def test_bank_transactions_summary_covers_account_not_the_page(over_page_fixture):
    bank_before, bank_after = over_page_fixture["bank"]
    assert bank_after["total"] - bank_before["total"] == OVER_PAGE_COUNT, (
        f"判据账户应新增 {OVER_PAGE_COUNT} 条流水（超过一页）"
    )
    _assert_pagination_acted(bank_after, OVER_PAGE_COUNT)
    inflow_delta = _money(bank_after["summary"]["inflow_total"]) - _money(
        bank_before["summary"]["inflow_total"])
    outflow_delta = _money(bank_after["summary"]["outflow_total"]) - _money(
        bank_before["summary"]["outflow_total"])
    assert inflow_delta == (BANK_IN_UNIT * BANK_IN_COUNT).quantize(Q2), (
        f"流入合计增量应为 {BANK_IN_UNIT * BANK_IN_COUNT}，实际 {inflow_delta}"
    )
    assert outflow_delta == (BANK_OUT_UNIT * BANK_OUT_COUNT).quantize(Q2), (
        f"流出合计增量应为 {BANK_OUT_UNIT * BANK_OUT_COUNT}，实际 {outflow_delta}"
    )
    # 旧写法的产物：page_size=1 时页面只有一行（最新一条是流出），
    # 本页流入之和 0 与全量 544 不等 —— 前端按页算会算出零流入
    page_inflow = sum(_money(t["amount"]) for t in bank_after["items"] if t["transaction_type"] == "inflow")
    assert page_inflow != _money(bank_after["summary"]["inflow_total"]), (
        "本页流入之和等于全量流入，判据退化成永真"
    )


# ── 6+7) 增值税报表「涉及发票」卡片（VATReportSection.vue，申报核对路径）──

def test_tax_report_invoice_summary_caliber_locks(client, over_page_fixture):
    before = over_page_fixture["before"]["tax_report"]
    after = over_page_fixture["after"]["tax_report"]
    assert "invoice_summary" in after, f"税报未返回 invoice_summary；实际键：{sorted(after)}"
    summary = after["invoice_summary"]
    assert summary["out_count"] - before["invoice_summary"]["out_count"] == OVER_PAGE_COUNT
    out_delta = _money(summary["out_amount_without_tax"]) - _money(
        before["invoice_summary"]["out_amount_without_tax"])
    assert out_delta == (OUT_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    # 口径一致（申报核对）：卡片销项合计 == 报表 output_total
    assert _money(summary["out_amount_without_tax"]) == _money(after["output_total"]), (
        "涉及发票卡片合计与报表 output_total 口径漂移"
    )
    # 前端旧写法是对 invoice_list 过滤 direction 求和：张数必须与列表同源
    out_rows = [i for i in after["invoice_list"] if i["direction"] == "out"]
    in_rows = [i for i in after["invoice_list"] if i["direction"] == "in"]
    assert summary["out_count"] == len(out_rows)
    assert summary["in_count"] == len(in_rows)
    assert _money(summary["in_amount_without_tax"]) == sum(
        (_money(i["amount_without_tax"]) for i in in_rows), Decimal("0"))


def test_invoice_list_summary_matches_tax_report_output_caliber(client, over_page_fixture):
    """发票页「筛选合计」与增值税报表销项口径一致（两处 effective_invoice 判据必须同步）。"""
    today = date.today()
    quarter = (today.month - 1) // 3 + 1
    invoices = _snap(client, "/api/invoices", {
        "direction": "out", "year": today.year, "quarter": quarter, "page_size": 1})
    report = _snap(client, "/api/tax-report", {"year": today.year, "quarter": quarter})
    assert _money(invoices["summary"]["amount_without_tax"]) == _money(
        report["invoice_summary"]["out_amount_without_tax"]), (
        "发票列表筛选合计与税报销项合计不等：#180 的口径锁定被破坏"
    )


# ── 8) 固定资产（FixedAssetsTab.vue 原值/累计折旧）──

def test_fixed_assets_summary_covers_whole_filter_not_the_page(over_page_fixture):
    before = over_page_fixture["before"]["assets"]
    after = over_page_fixture["after"]["assets"]
    assert after["total"] - before["total"] == OVER_PAGE_COUNT, (
        f"资产应新增 {OVER_PAGE_COUNT} 项（超过默认 20 的一页）"
    )
    assert len(after["items"]) == 20, "固定资产列表默认页应恰好 20 行"
    assert "summary" in after, f"/api/fixed-assets 未返回 summary；实际键：{sorted(after)}"
    expected = (FA_UNIT * OVER_PAGE_COUNT).quantize(Q2)
    delta = _money(after["summary"]["original_value_total"]) - _money(before["summary"]["original_value_total"])
    assert delta == expected, f"原值合计应加 {expected}，实际加 {delta}"
    depr_delta = _money(after["summary"]["accumulated_depreciation_total"]) - _money(
        before["summary"]["accumulated_depreciation_total"])
    assert depr_delta == Decimal("0.00"), "新建判据资产不带累计折旧，合计增量应为 0"
    page_sum = sum(_money(a["original_value"]) for a in after["items"])
    assert page_sum < delta, "第一页之和没有严格小于全量合计，超过一页的场景没构造出来"


# ── 9) 与 #170 对齐：新合计字段必须出现在 OpenAPI 契约里且必填 ──

CONTRACT_CASES = {
    "/api/invoices": ("InvoiceListResponse", "summary",
                      ["amount_without_tax", "tax_amount", "amount_with_tax"]),
    "/api/sales": ("SaleOrderListResponse", "summary", ["total_price"]),
    "/api/purchases": ("PurchaseOrderListResponse", "summary", ["total_price"]),
    "/api/receipts": ("ReceiptListResponse", "summary", ["amount_total", "month_total"]),
    "/api/payments": ("PaymentListResponse", "summary", ["amount_total", "month_total"]),
    "/api/bank-transactions": ("BankTransactionListResponse", "summary",
                               ["inflow_total", "outflow_total"]),
    "/api/fixed-assets": ("FixedAssetListResponse", "summary",
                          ["original_value_total", "accumulated_depreciation_total"]),
    "/api/tax-report": ("TaxReport", "invoice_summary",
                        ["out_count", "out_amount_without_tax", "in_count", "in_amount_without_tax"]),
    "/api/tax-report/monthly": ("TaxReportMonth", "invoice_summary",
                                ["out_count", "out_amount_without_tax", "in_count", "in_amount_without_tax"]),
}


def test_list_summary_fields_appear_in_openapi_contract(client):
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    for path, (model, key, expected_props) in CONTRACT_CASES.items():
        ref = spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith(f"/{model}"), f"{path} 的响应契约不是 {model}：{ref}"
        definition = schemas[model]
        assert key in definition["properties"], f"{path} 契约缺 {model}.{key}"
        assert key in definition.get("required", []), f"{model}.{key} 必须是必填字段，防止可省略后前端静默显示空合计"
        summary_model = definition["properties"][key]["$ref"].split("/")[-1]
        props = schemas[summary_model]["properties"]
        for name in expected_props:
            assert name in props, f"{summary_model} 契约缺字段 {name}"
            assert name in schemas[summary_model].get("required", []), f"{summary_model}.{name} 应为必填"


# ── 10) 源码扫描护栏：判据用文件清单，不用注释（形态照 test_看板总账往来取数.py）──

def test_list_total_chain_files_have_no_frontend_aggregation():
    for rel in AGGREGATION_BANNED_FILES:
        source = (FRONTEND_ROOT / rel).read_text(encoding="utf-8")
        assert ".reduce(" not in source, f"{rel} 仍在对已加载列表 reduce 求金额合计（#180 回归）"
        assert "useMonthTotal" not in source, f"{rel} 又引用了前端分页求和的 useMonthTotal"
        assert "本页合计" not in source, f"{rel} 出现「本页合计」却按期间合计口径展示，标签混用"


def test_use_month_total_composable_is_gone():
    path = FRONTEND_ROOT / "src" / "composables" / "useMonthTotal.js"
    assert not path.exists(), (
        "useMonthTotal 又回来了：它对已加载分页 filter+reduce 算本月合计（#180 判据），"
        "本月合计必须由后端 summary 返回"
    )


def test_frontend_total_pages_read_backend_summary_fields():
    """正向锚点：改造过的页面确实在读后端合计字段，而不是留着空壳。"""
    fund = (FRONTEND_ROOT / "src" / "views" / "FundTransactions.vue").read_text(encoding="utf-8")
    assert "month_total" in fund and "amount_total" in fund, "FundTransactions.vue 不再读后端收款/付款合计"
    assert "筛选合计" not in fund, (
        "FundTransactions.vue 没有筛选器，「筛选合计」标签名不副实（应改为收款合计/付款合计）"
    )
    assert "items.length + ' 笔'" not in fund, "FundTransactions.vue 的记录数仍在数已加载行数"
    bank = (FRONTEND_ROOT / "src" / "views" / "BankAccounts.vue").read_text(encoding="utf-8")
    assert "inflow_total" in bank and "outflow_total" in bank, "BankAccounts.vue 不再读后端流水合计"
    assert "本期收入" not in bank and "期间内" not in bank, (
        "BankAccounts.vue 合计口径是全账户累计，不得标注「本期/期间」"
    )
    assert "{limit:100}" not in bank, "BankAccounts.vue 又用后端不识别的 limit 参数拉流水"
    assets = (FRONTEND_ROOT / "src" / "components" / "FixedAssetsTab.vue").read_text(encoding="utf-8")
    assert "original_value_total" in assets, "FixedAssetsTab.vue 不再读后端原值合计"
    invoices = (FRONTEND_ROOT / "src" / "components" / "invoices" / "InvoiceList.vue").read_text(encoding="utf-8")
    assert "summary" in invoices and "筛选合计" in invoices, "InvoiceList.vue 筛选合计取数链路断开"
    vat = (FRONTEND_ROOT / "src" / "components" / "VATReportSection.vue").read_text(encoding="utf-8")
    assert "invoice_summary" in vat, "VATReportSection.vue 不再读后端涉及发票合计"
    use_list = (FRONTEND_ROOT / "src" / "composables" / "useList.js").read_text(encoding="utf-8")
    assert "summary.value" in use_list, "useList.js 合计行不再读后端 summary"
    invoices_view = (FRONTEND_ROOT / "src" / "views" / "Invoices.vue").read_text(encoding="utf-8")
    assert ":summary=\"summary\"" in invoices_view, (
        "Invoices.vue 没把后端 summary 传给 InvoiceList，发票页合计会显示成占位符"
    )
    assert "summary, loadData" in invoices_view, "Invoices.vue 不再从 useList 取 summary"


# ── 11) 后端侧扫描：合计表达式不得引用被分页切片出来的名字（同一清单的另一半）──

def _page_slice_names(value: ast.AST, already_paged: set[str]) -> bool:
    """赋值右值是否"只拿到一页"：下标切片 / offset().limit().all() / 带 skip|limit 的 crud 调用。"""
    if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Slice):
        return True
    if isinstance(value, ast.Call):
        calls = [node for node in ast.walk(value) if isinstance(node, ast.Call)]
        if any(_attr_tail(node.func) == "all" for node in calls) and any(
                _attr_tail(node.func) in ("offset", "limit") for node in calls):
            return True
        if any(kw.arg in ("skip", "limit", "page_size") for kw in value.keywords):
            return True
        if isinstance(value.func, ast.Name) and value.func.id in ("list", "sorted"):
            if any(isinstance(arg, ast.Name) and arg.id in already_paged for arg in value.args):
                return True
    return False


def _attr_tail(func: ast.AST) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _paged_bindings(tree: ast.Module) -> set[str]:
    """按源码顺序收集"被分页截断后"绑定的变量名（含 `total, orders = crud.list_...` 元组解包）。"""
    paged: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if value is not None and _page_slice_names(value, paged):
            for target in targets:
                if isinstance(target, ast.Name):
                    paged.add(target.id)
                elif isinstance(target, (ast.Tuple, ast.List)):
                    paged.update(el.id for el in target.elts if isinstance(el, ast.Name))
    return paged


def _sum_over_names(node: ast.AST) -> set[str]:
    """sum(...)/fsum(...) 调用里被引用的变量名（含生成式、推导式里的迭代源）。"""
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}


def test_backend_summary_chain_never_aggregates_a_page_slice():
    """#180 改动过的后端取数链路：合计必须由 SQL 聚合或全量集合得出。

    判据用文件清单 + AST，不看注释：把这些文件里"被分页截断出来的变量"再喂给
    sum()/fsum() 就是原始故障的后端形态（合计=第一页之和）。
    """
    files_with_pages = 0
    for rel in BACKEND_SUMMARY_FILES:
        path = REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        paged = _paged_bindings(tree)
        if paged:
            files_with_pages += 1
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _attr_tail(node.func) not in ("sum", "fsum"):
                continue
            if isinstance(node.func, ast.Attribute) and _attr_tail(node.func.value) in (
                    "func", "sqlfunc", "sql", "sqlalchemy"):
                continue  # SQL 侧聚合正是正确形态
            referenced = _sum_over_names(node) & paged
            assert not referenced, (
                f"{rel}:{node.lineno} 用 sum() 对分页结果 {sorted(referenced)} 求合计（#180 回归），"
                f"合计要按整个筛选集聚合"
            )
    # 防空转：清单里若识别不到分页绑定的文件数掉下 6，说明分页写法变了，扫描已失去意义
    assert files_with_pages >= 6, (
        f"只识别到 {files_with_pages} 个文件有分页绑定（清单 {len(BACKEND_SUMMARY_FILES)} 个）："
        "后端分页写法已变，本扫描判据需人工更新，不能留着空跑")


# ── 12) 票面第 8 处 OrderListView.vue：确认安全区并锁死边界 ──

def _order_summary_sources():
    return tuple((FRONTEND_ROOT / rel).read_text(encoding="utf-8") for rel in (
        "src/components/OrderListView.vue", "src/composables/useOrderForm.js",
        "src/composables/useOrderPage.js", "src/composables/useList.js",
    ))


def _assert_order_summary_boundary(view, form, page, use_list):
    """锁住实际列表读侧与实际表单合计侧，既不能分页求和，也不能删掉正向锚点。"""
    reduce_call = r"(?:\.\s*reduce|\[\s*['\"]reduce['\"]\s*\])\s*(?:\?\.)?\s*\("
    for label, source in (("订单视图", view), ("订单分页", page), ("列表取数", use_list)):
        assert not re.search(reduce_call, source), f"{label} 对已加载列表求和（#180 回归）"

    # 视图的 validItems 仍只能来自录入或编辑行；创建、编辑不消费 list.value。
    assert re.search(r"const f\s*=\s*JSON\.parse\(JSON\.stringify\(orderForm\.form\.value\)\)", view)
    assert re.search(r"const validItems\s*=\s*f\.items\.filter\(", view)
    assert re.search(r"const validItems\s*=\s*orderForm\.editForm\.value\.items\.filter\(", view)
    # 现由独立 useOrderForm 负责明细合计，sale 的 cents 只由真实编辑明细派生。
    assert re.search(r"const form\s*=\s*ref\(\{\s*id:\s*null,\s*items:", form)
    assert re.search(r"const editForm\s*=\s*ref\(\{\s*id:\s*null,\s*items:", form)
    targets = re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*)\s*\.\s*reduce\s*\(", form)
    assert len(re.findall(reduce_call, form)) == len(targets), "表单 reduce 出现不明来源"
    assert sorted(re.sub(r"\s+", "", target) for target in targets) == [
        "cents", "editForm.value.items", "form.value.items",
    ], "表单合计不得读取分页列表，且新建和两种编辑合计必须保留"
    assert re.search(r"const cents\s*=\s*editForm\.value\.items\.map\(saleLineCents\)", form), (
        "销售编辑 cents 不再来自本次编辑明细"
    )

    # 展示层实际 data=list 的表格仅使用共享 summary 取数；不可切换到本页算出的量。
    assert re.search(r'<el-table\b[^>]*:data="list"[^>]*:summary-method="getSummaries"', view)
    assert re.search(r"\bgetSummaries\b[\s\S]*?\}\s*=\s*useOrderPage\(", view)
    assert re.search(r"\bgetSummaries\b[\s\S]*?\}\s*=\s*useList\(", page)
    assert re.search(r"summaryColumn:\s*'total_price'", page), "订单列表必须读取后端总价合计列"
    assert re.search(r"const orderForm\s*=\s*useOrderForm\(", page)
    assert re.search(r"summary:\s*normalized\.summary\s*\?\?\s*page\.raw\.summary\s*\?\?\s*null", use_list)
    assert re.search(r"const summary\s*=\s*computed\(\(\)\s*=>\s*\(resource\.status\.value\s*===\s*'success'\s*\?\s*resource\.data\.value\.summary\s*:\s*null\)\)", use_list)
    summary_body = re.search(r"function getSummaries\(param\)\s*\{(.*?)\n\s*function search\(", use_list, re.S)
    assert summary_body, "getSummaries 真实渲染函数失踪"
    body = summary_body.group(1)
    assert re.search(r"const\s*\{\s*columns\s*\}\s*=\s*param", body)
    assert re.search(r"const backendTotal\s*=\s*summary\.value\s*\?\s*summary\.value\[summaryColumn\]\s*:\s*null", body), (
        "列表合计必须直接取后端 summary，不能回退到分页"
    )
    assert not re.search(r"\b(?:param\s*\.\s*data|list\s*\.\s*value|rows)\b", body), "getSummaries 读取分页行"


def test_order_list_view_quantity_reduce_stays_on_entry_form_lines():
    sources = _order_summary_sources()
    assert len(sources) == 4 and all(isinstance(source, str) and source.strip() for source in sources)
    _assert_order_summary_boundary(*sources)


@pytest.mark.parametrize("index, old, changed, message", [
    (0, "const highlightOrderId = ref(null)",
     "const highlightOrderId = list.value.reduce((sum, row) => sum + row.total_price, 0)", "订单视图"),
    (1, "form.value.items.reduce(", "list.value.reduce(", "表单合计不得读取分页列表"),
    (1, "editForm.value.items.map(saleLineCents)", "list.value.map(saleLineCents)", "销售编辑 cents"),
    (2, "summaryColumn: 'total_price'", "summaryColumn: 'loaded_rows'", "订单列表必须读取后端总价合计列"),
    (3, "summary.value ? summary.value[summaryColumn] : null",
     "param.data.map(row => row.total_price).length", "列表合计必须直接取后端 summary"),
])
def test_order_summary_boundary_detects_pagination_mutations(index, old, changed, message):
    original = _order_summary_sources()
    _assert_order_summary_boundary(*original)
    edited = list(original)
    assert old in edited[index], "变异必须命中实际源，不得空跑"
    edited[index] = edited[index].replace(old, changed, 1)
    assert edited[index] != original[index]
    with pytest.raises(AssertionError, match=message):
        _assert_order_summary_boundary(*edited)

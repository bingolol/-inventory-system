"""半年业务模拟测试 — 跨期因果链

时间跨度: 2026年1月 - 2026年6月
业务场景: 小规模纳税人企业，采购、销售、费用、发票按月推进

本文件的主体是「跨期因果链」：后一个月的结果依赖前一个月的写入，
最终落到一个数字级不变量上。已删除的是纯广度扫描型用例（打开某端点
看能否 200，参数还是错的），它们迁往各端点的权威文件——见 #201 Step 3。

不变量声明:
  - I-库存一致性: 六个月净量 = 入库合计 - 出库合计 = 1290
    （test_half_year_chain 每步钉增量、收尾钉总量）
  - I-库存非负: 并发出库不得超卖，终库存与成功单数自洽且 >= 0
    （test_concurrent_sales_cannot_oversell）
  - I-期初落库: 期初余额十个金额字段写入后按 API 原样读回
    （test_opening_balance_written_and_read_back）

税务报表不在本文件的不变量里：这里的季度申报用例跑在 class 级建库后的
空账本上，从未承担跨期税务因果；真正的承载者是 test_tax_check.py（精确到分
的销项/进项/应纳税额）与 test_会计准则校验.py（应纳 = max(销项-进项, 0) 恒等式）。
"""

import time
import pytest
from helpers import get_entity_id, extract_data, get_stock, make_headers

HEADERS = make_headers("e2e_test")
UNIQUE = str(int(time.time()))[-6:]


@pytest.fixture(scope="class")
def created_data(client):
    """class 级共享数据：创建基础数据，返回各 ID。

    conftest 的 _reset_db 是 class 级 autouse（每类重建全库），module 级播种
    会被第一个测试类的重置抹掉，所以必须与使用它的类同 scope 并晚于重置执行。
    """
    data = {}

    # 创建客户
    resp = client.post("/api/customers", json={"confirm_duplicate_name": False,
        "name": f"模拟客户-{UNIQUE}", "contact": "财务部", "phone": f"13800000001{UNIQUE}"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建客户失败: {resp.text}"
    data["customer_id"] = get_entity_id(resp.json())

    # 创建供应商
    resp = client.post("/api/suppliers", json={"confirm_duplicate_name": False,
        "name": f"模拟供应商-{UNIQUE}", "contact": "销售部", "phone": f"13800000002{UNIQUE}"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建供应商失败: {resp.text}"
    data["supplier_id"] = get_entity_id(resp.json())

    # 创建可追踪库存商品
    resp = client.post("/api/products", json={
        "min_stock": 0, "initial_stock": 0,
        "name": f"模拟商品-可追踪-{UNIQUE}", "sku": f"SIM-TRK-{UNIQUE}",
        "unit": "个", "purchase_price": 10.00, "sale_price": 20.00,
        "track_inventory": True, "category": "测试"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建可追踪商品失败: {resp.text}"
    data["product_track_id"] = get_entity_id(resp.json())

    # 创建不追踪库存商品（服务类）
    resp = client.post("/api/products", json={
        "min_stock": 0, "initial_stock": 0,
        "name": f"模拟服务-不追踪-{UNIQUE}", "sku": f"SIM-SVC-{UNIQUE}",
        "unit": "次", "purchase_price": 50.00, "sale_price": 100.00,
        "track_inventory": False, "category": "服务"
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建不追踪商品失败: {resp.text}"
    data["product_svc_id"] = get_entity_id(resp.json())

    return data


# ═══════════════════════════════════════════════════════════════
# 1. 期初余额写入并读回（I-期初落库）
# ═══════════════════════════════════════════════════════════════
class TestOpeningBalance:
    """2026 年期初余额：写入后必须原样读回。

    原来拆成两条（POST 一条、GET 一条）且 GET 只断 `len(data) > 0`——
    只要库里有任何一条期初记录就恒真，与本次写入的金额无关；而 POST
    放行 409 在 class 级建库下也不可能发生（每次都是空库）。
    合并成一条因果链并钉到数字：写进去的十个字段，读回来必须逐一对得上。

    不移交给别的文件：全仓 51 处 /api/opening-balances 访问点里，别处都是
    拿它当铺垫（写完就走），只有 golden 引擎在**模型层**校验 cash_balance_l1，
    没有任何用例从 **API 读回**校验过大额多字段期初，这条是唯一的一处。
    """

    def test_opening_balance_written_and_read_back(self, client):
        """POST 期初 → GET 读回，逐字段钉数字。"""
        payload = {
            "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0, "force": False,
            "date": "2026-01-01",
            "cash_balance": 50000.00,
            "bank_balance": 200000.00,
            "accounts_receivable": 30000.00,
            "inventory_value": 10000.00,
            "fixed_assets_original": 100000.00,
            "accumulated_depreciation": 20000.00,
            "accounts_payable": 15000.00,
            "tax_payable": 5000.00,
            "paid_in_capital": 300000.00,
            "retained_earnings": 50000.00,
        }
        resp = client.post("/api/opening-balances", json=payload, headers=HEADERS)
        # class 级建库后此处必然是首次创建，不是 409 已存在
        assert resp.status_code == 200, f"设置期初余额失败: {resp.status_code} {resp.text}"

        rows = client.get("/api/opening-balances", headers=HEADERS).json()
        assert len(rows) == 1, f"应只有一条期初记录，实际 {len(rows)} 条：{rows}"
        row = rows[0]
        assert row["date"] == "2026-01-01"
        # 期望值与 payload 分开写：若有人裁剪 payload，这里仍会红，
        # 而不是跟着少校验一个字段（覆盖只许变严不许变松）。
        expected_amounts = {

            "intangible_assets_original": 0, "accumulated_amortization": 0, "long_term_borrowings": 0,
            "cash_balance": 50000.00,
            "bank_balance": 200000.00,
            "accounts_receivable": 30000.00,
            "inventory_value": 10000.00,
            "fixed_assets_original": 100000.00,
            "accumulated_depreciation": 20000.00,
            "accounts_payable": 15000.00,
            "tax_payable": 5000.00,
            "paid_in_capital": 300000.00,
            "retained_earnings": 50000.00,
        }
        for field, expected in expected_amounts.items():
            assert row[field] == pytest.approx(expected), (
                f"期初字段 {field} 读回不符：写入 {payload[field]}，期望 {expected}，"
                f"实际读回 {row[field]}")


# ═══════════════════════════════════════════════════════════════
# 2. 跨期因果链：上半年逐月推进
# ═══════════════════════════════════════════════════════════════
# ── 上半年逐月计划：数字与原 7 个方法逐一对应，只换执行形态不换业务量 ──
# 主商品发票单价固定：采购 10.00 / 销售 20.00（与原用例一致）
MONTHLY_PLAN = [
    {  # 1月：唯一一笔带服务类商品（track_inventory=False，不入库存）的采购
        "abbr": "JAN", "purchase_date": "2026-01-05", "purchase_qty": 500,
        "service_qty": 10,
        "sale_date": "2026-01-10", "sale_qty": 100,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "房租", "amount": 5000.00,
                    "description": "1月办公室租金", "expense_date": "2026-01-15",
                    "has_invoice": True},
        # 季末月补一对进销项专用发票：各 1 件，净库存影响 0
        "special_in": {"amount": "5000.00", "issue_date": "2026-01-20"},
        "special_out": {"amount": "2000.00", "issue_date": "2026-01-25"},
    },
    {
        "abbr": "FEB", "purchase_date": "2026-02-03", "purchase_qty": 300,
        "sale_date": "2026-02-10", "sale_qty": 150,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "工资", "amount": 15000.00,
                    "description": "2月员工工资", "expense_date": "2026-02-15",
                    "has_invoice": False},
    },
    {
        "abbr": "MAR", "purchase_date": "2026-03-05", "purchase_qty": 400,
        "sale_date": "2026-03-10", "sale_qty": 200,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "水电", "amount": 1500.00,
                    "description": "3月水电费", "expense_date": "2026-03-15",
                    "has_invoice": True},
        "special_in": {"amount": "4000.00", "issue_date": "2026-03-20"},
        "special_out": {"amount": "4000.00", "issue_date": "2026-03-25"},
    },
    {
        "abbr": "APR", "purchase_date": "2026-04-05", "purchase_qty": 350,
        "sale_date": "2026-04-10", "sale_qty": 180,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "办公用品", "amount": 800.00,
                    "description": "4月办公用品采购", "expense_date": "2026-04-15",
                    "has_invoice": True},
    },
    {
        "abbr": "MAY", "purchase_date": "2026-05-05", "purchase_qty": 300,
        "sale_date": "2026-05-10", "sale_qty": 160,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "运费", "amount": 1200.00,
                    "description": "5月物流费用", "expense_date": "2026-05-15",
                    "has_invoice": True},
    },
    {
        "abbr": "JUN", "purchase_date": "2026-06-05", "purchase_qty": 450,
        "sale_date": "2026-06-10", "sale_qty": 220,
        "expense": {
"functional_category": '管理费用', "payment_method": 'company', "payment_status": 'unpaid',"category": "维修", "amount": 2000.00,
                    "description": "6月设备维修", "expense_date": "2026-06-15",
                    "has_invoice": True},
        "special_in": {"amount": "5000.00", "issue_date": "2026-06-20"},
        "special_out": {"amount": "4400.00", "issue_date": "2026-06-25"},
    },
]

# 收尾不变量的账：入库 500+300+400+350+300+450，出库 100+150+200+180+160+220
PLANNED_IN = sum(m["purchase_qty"] for m in MONTHLY_PLAN)
PLANNED_OUT = sum(m["sale_qty"] for m in MONTHLY_PLAN)


def _post_invoice(client, payload, *, label=""):
    """发一张 quick 发票，钉状态码并返回解析后的 data。"""
    resp = client.post("/api/invoices/quick", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), f"{label}失败: {resp.text}"
    return extract_data(resp.json())


def _assert_link_order(data, expected_type, label):
    """发票驱动建单：响应必须回指新生成的单据类型，不能只『接口通了』。"""
    assert data.get("related_order_type") == expected_type, (
        f"{label}应生成{expected_type}，实际 {data.get('related_order_type')}")


class TestMonthlyBusinessCycle:
    """2026 上半年跨期因果链：6 个月逐月推进，落到库存净量不变量。

    为什么合成 1 条而不是原来的 7 条（#201 Step 4）：
      - 这条链只有整条跑完才有意义。原来 7 个方法靠 pytest 的方法定义顺序
        接力，单跑任何一个都拿到空库——要么假红要么空转；合并后
        「跑这一个 node id」=「跑整条链」，也不依赖 --dist loadscope
        把整类钉在同一个 worker 上。
      - 7 个方法 × 每类 0.8~1.4s 的建库成本是这套用例的耗时大头，
        业务量不变，只把重建库次数从 7 次降到 1 次。

    断言口径：每一步都是精确增量（销售前减销售后必须恰好等于出库数），
    不再用原来「>= 500」这类松口子；收尾是半年净量的硬不变量。
    """

    def test_half_year_chain(self, client, created_data):
        """逐月：采购入库 → 销售出库 → 费用 →（季末月）一对进销项专用发票。"""
        pid = created_data["product_track_id"]

        # 链的锚点：本类建库后该商品没有任何出入库
        assert get_stock(client, pid) == 0, "跨期链要求从空库存起步"

        for month, plan in enumerate(MONTHLY_PLAN, start=1):
            abbr = plan["abbr"]

            # ── 采购入库（小规模纳税人：tax_rate=0, tax_amount=0,
            #    amount_with_tax=不含税合计，BR-27）
            lines = [{"product_id": pid, "quantity": plan["purchase_qty"],
                      "unit_price": "10.00", "tax_rate": "0"}]
            total = plan["purchase_qty"] * 10
            if plan.get("service_qty"):
                # 服务类商品 track_inventory=False：买它不进库存
                lines.append({"product_id": created_data["product_svc_id"],
                              "quantity": plan["service_qty"],
                              "unit_price": "50.00", "tax_rate": "0"})
                total += plan["service_qty"] * 50
            before = get_stock(client, pid)
            data = _post_invoice(client, {

                "certification_status": 'n_a', "is_red_invoice": False,
                "invoice_no": f"INV-IN-{abbr}-PUR-{UNIQUE}",
                "direction": "in", "invoice_type": "ordinary",
                "amount_with_tax": f"{total}.00",
                "tax_rate": "0", "tax_amount": "0.00",
                "counterparty_name": "模拟供应商", "seller_name": "模拟供应商",
                "buyer_name": "本公司", "issue_date": plan["purchase_date"],
                "business_date": plan["purchase_date"],
                "purchase_order_action": "auto_create", "items": lines,
                "payment_method": "company",
            }, label=f"{month}月采购")
            _assert_link_order(data, "purchase_order", f"{month}月采购")
            after = get_stock(client, pid)
            assert after == before + plan["purchase_qty"], (
                f"{month}月采购后库存应增 {plan['purchase_qty']}："
                f"{before} → 期望 {before + plan['purchase_qty']}，实际 {after}")

            # ── 销售出库
            before = after
            data = _post_invoice(client, {

                "certification_status": 'n_a', "is_red_invoice": False,
                "invoice_no": f"INV-OUT-{abbr}-SALE-{UNIQUE}",
                "direction": "out", "invoice_type": "ordinary",
                "amount_with_tax": f"{plan['sale_qty'] * 20}.00",
                "tax_rate": "0", "tax_amount": "0.00",
                "counterparty_name": "模拟客户", "seller_name": "本公司",
                "buyer_name": "模拟客户", "issue_date": plan["sale_date"],
                "business_date": plan["sale_date"],
                "sale_order_action": "auto_create",
                "items": [{"product_id": pid, "quantity": plan["sale_qty"],
                           "unit_price": "20.00", "tax_rate": "0"}],
            }, label=f"{month}月销售")
            _assert_link_order(data, "sale_order", f"{month}月销售")
            after = get_stock(client, pid)
            assert after == before - plan["sale_qty"], (
                f"{month}月销售后库存应减 {plan['sale_qty']}："
                f"{before} → 期望 {before - plan['sale_qty']}，实际 {after}")

            # ── 费用支出
            exp = plan["expense"]
            resp = client.post("/api/expenses", json={
                "functional_category": '管理费用', "payment_status": 'unpaid',
                "category": exp["category"], "amount": exp["amount"],
                "description": exp["description"],
                "expense_date": exp["expense_date"],
                "payment_method": "company",
                "has_invoice": exp["has_invoice"],
            }, headers=HEADERS)
            assert resp.status_code in (200, 201), (
                f"{month}月{exp['category']}费用失败: {resp.text}")

            # ── 季末月：一对专用发票，各 1 件，净库存影响 0
            if plan.get("special_in"):
                for direction, action, inv_type, key, prefix, spec in (
                    ("in", "purchase_order_action", "special", "进项", "IN", plan["special_in"]),
                    ("out", "sale_order_action", "ordinary", "销项", "OUT", plan["special_out"]),
                ):
                    counterparty = "模拟供应商" if direction == "in" else "模拟客户"
                    before = get_stock(client, pid)
                    data = _post_invoice(client, {

                        "certification_status": 'n_a', "is_red_invoice": False,
                        "invoice_no": f"{prefix}-{abbr}-{UNIQUE}",
                        "direction": direction, "invoice_type": inv_type,
                        "amount_with_tax": spec["amount"],
                        "tax_rate": "0", "tax_amount": "0.00",
                        "counterparty_name": counterparty,
                        "seller_name": counterparty if direction == "in" else "本公司",
                        "buyer_name": "本公司" if direction == "in" else counterparty,
                        "issue_date": spec["issue_date"],
                        "business_date": spec["issue_date"],
                        action: "auto_create",
                        **({"payment_method": "company"} if direction == "in" else {}),
                        "items": [{"product_id": pid, "quantity": 1,
                                   "unit_price": spec["amount"],
                                   "tax_rate": "0"}],
                    }, label=f"{month}月{key}发票")
                    expect_type = "purchase_order" if direction == "in" else "sale_order"
                    _assert_link_order(data, expect_type, f"{month}月{key}发票")
                    after = get_stock(client, pid)
                    step = 1 if direction == "in" else -1
                    assert after == before + step, (
                        f"{month}月{key}发票应{'增' if step > 0 else '减'}1件库存："
                        f"{before} → 期望 {before + step}，实际 {after}")

        # ── 收尾硬不变量：净量 = 计划入库 - 计划出库（与原 test_inventory_consistency 同账）
        assert (PLANNED_IN, PLANNED_OUT) == (2300, 1010), "计划表自身被改动过"
        qty = get_stock(client, pid)
        expected_qty = PLANNED_IN - PLANNED_OUT
        assert qty == expected_qty == 1290, (
            f"半年库存净量不一致: 预期{expected_qty}，实际{qty}")


# ═══════════════════════════════════════════════════════════════
# 3. 并发出库：真并发下的超卖保护
# ═══════════════════════════════════════════════════════════════
class TestConcurrency:
    """同一商品并发出库不得超卖（I-库存非负）。

    原来这条叫「并发」但实为 `for i in range(5)` 串行发 5 单，且只断
    `success_count > 0`——串行下必然 5 单全成，断言恒真（假绿）。
    改成 ThreadPoolExecutor 真并发后，它才第一次真正钉住库存竞争语义：
    6 件库存放 4 单各 2 件，必须至多 3 成、终库存自洽且非负。
    实测 6 轮稳定为 codes=[200,200,200,422]（失败单是「库存不足」校验拒绝），
    不是碰运气；但断言仍写成与成功单数自洽的形式，不钉死具体分布，
    以免变成靠调度时序撑场的假红。
    """

    def test_concurrent_sales_cannot_oversell(self, client, created_data):
        """6 件库存并发 4 单×2 件：至多 3 单成功，库存不得为负、不得超卖。"""
        from concurrent.futures import ThreadPoolExecutor

        pid = created_data["product_track_id"]
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-IN-CONC-{UNIQUE}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "60.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": "模拟供应商", "seller_name": "模拟供应商",
            "buyer_name": "本公司", "issue_date": "2026-06-30",
            "business_date": "2026-06-30",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": pid, "quantity": 6,
                       "unit_price": "10.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"并发测试备货失败: {resp.text}"
        assert get_stock(client, pid) == 6, "并发前置：库存应为 6 件"

        def sell(seq):
            return client.post("/api/invoices/quick", json={

                "certification_status": 'n_a',
                "is_red_invoice": False,
                "invoice_no": f"INV-OUT-CONC-{UNIQUE}-{seq}",
                "direction": "out", "invoice_type": "ordinary",
                "amount_with_tax": "40.00", "tax_rate": "0", "tax_amount": "0.00",
                "counterparty_name": "模拟客户", "seller_name": "本公司",
                "buyer_name": "模拟客户", "issue_date": "2026-06-30",
                "business_date": "2026-06-30",
                "sale_order_action": "auto_create",
                "items": [{"product_id": pid, "quantity": 2,
                           "unit_price": "20.00", "tax_rate": "0"}],
            }, headers=HEADERS)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(sell, range(4)))
        codes = sorted(r.status_code for r in results)
        ok = sum(1 for code in codes if code in (200, 201))
        final = get_stock(client, pid)

        assert ok <= 3, f"6 件库存却有 {ok} 单出库成功 → 超卖: {codes}"
        assert final == 6 - ok * 2, f"终库存与成功单数不自洽: {final} vs {6 - ok * 2}"
        assert final >= 0, f"库存被扣成负数: {final}"
        for r in results:
            if r.status_code not in (200, 201):
                assert r.status_code == 422, (
                    f"失败单应是校验拒绝而不是 5xx: {r.status_code} {r.text}")

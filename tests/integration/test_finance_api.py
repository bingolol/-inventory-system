"""财务查询 API 集成测试"""
import time
import pytest
from decimal import Decimal

from factories import ensure_test_product
from helpers import get_entity_id, make_headers
from factories import api_create_customer, api_create_supplier

HEADERS = make_headers()


def _get_cid(client, tag):
    return api_create_customer(client, HEADERS)[0]


def _get_sid(client, tag):
    return api_create_supplier(client, HEADERS)[0]


def _create_sale(client, pid: int, cid: int) -> dict:
    """发票驱动创建销售单（小规模纳税人：tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）

    通过 /api/invoices/quick 创建销项发票，自动生成销售单。
    counterparty_name 必须与 cid 对应的客户名一致，确保销售单关联到正确客户。
    """
    # 查询客户名（发票驱动需要 counterparty_name 匹配客户）
    cust_resp = client.get(f"/api/customers/{cid}", headers=HEADERS)
    cust_name = cust_resp.json().get("name", f"客户{cid}")

    # 不含税合计 = 2 * 100 = 200
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-OUT-FIN-{cid}-{pid}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "200.00", "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": cust_name,
        "seller_name": "本公司", "buyer_name": cust_name,
        "issue_date": "2026-06-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": pid, "quantity": 2, "unit_price": "100.00", "tax_rate": "0"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"创建销售失败: {resp.text}"
    return resp.json()


class TestAccountChart:
    """科目表 API"""

    def test_returns_all_phase1_accounts(self, client):
        resp = client.get("/api/finance/accounts/chart", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()["items"]
        codes = {it["code"] for it in items}

        for code in ("1001", "1002", "1122", "1405", "2202",
                     "222101", "222102", "6001", "6401",
                     "6601", "6602", "6603"):
            assert code in codes, f"缺少科目 {code}"

    def test_leaf_account_has_balance_zero(self, client):
        resp = client.get("/api/finance/accounts/chart", headers=HEADERS)
        items = resp.json()["items"]
        cash = next(it for it in items if it["code"] == "1001")
        assert cash["is_leaf"] is True
        assert float(cash["balance"]) == 0

    def test_non_leaf_not_returned(self, client):
        resp = client.get("/api/finance/accounts/chart", headers=HEADERS)
        items = resp.json()["items"]
        assert all(it["is_leaf"] for it in items)


class TestJournalMoves:
    """凭证查询 API"""

    def test_moves_list_after_sale(self, client):
        pid = ensure_test_product(1)
        cid = _get_cid(client, "JM1")
        _create_sale(client, pid, cid)

        # 用 move_type 过滤直接查销售凭证，避免被堆积的 opening_balance 凭证挤出分页
        resp = client.get("/api/finance/journal/moves",
                          params={"move_type": "sale_order"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 1
        sale_moves = data["items"]
        assert len(sale_moves) >= 1
        assert all(m["move_type"] == "sale_order" for m in sale_moves)

    def test_filter_by_move_type(self, client):
        resp = client.get("/api/finance/journal/moves",
                          params={"move_type": "sale_order"},
                          headers=HEADERS)
        assert resp.status_code == 200
        for m in resp.json()["items"]:
            assert m["move_type"] == "sale_order"

    def test_filter_by_date(self, client):
        resp = client.get("/api/finance/journal/moves",
                          params={"date_from": "2026-01-01", "date_to": "2026-12-31"},
                          headers=HEADERS)
        assert resp.status_code == 200
        # 过滤效果断言（#122）：同文件 test_filter_by_move_type 的既有标准
        for m in resp.json()["items"]:
            assert "2026-01-01" <= m["date"][:10] <= "2026-12-31"

    def test_pagination(self, client):
        resp = client.get("/api/finance/journal/moves",
                          params={"page": 1, "page_size": 5},
                          headers=HEADERS)
        assert resp.status_code == 200
        assert len(resp.json()["items"]) <= 5

    def test_move_detail_has_lines_with_account_codes(self, client):
        # 前置数据由本用例自造，不再依赖其他用例留下的 sale_order 凭证（G-28：不做运行期跳过）
        pid = ensure_test_product(1)
        cid = _get_cid(client, "JMDetail")
        _create_sale(client, pid, cid)

        resp = client.get("/api/finance/journal/moves",
                          params={"move_type": "sale_order", "page_size": 1},
                          headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["total"] >= 1, "创建销售后应有 sale_order 凭证"
        move_id = resp.json()["items"][0]["id"]

        resp = client.get(f"/api/finance/journal/moves/{move_id}", headers=HEADERS)
        assert resp.status_code == 200
        detail = resp.json()
        assert detail["id"] == move_id
        # 行数门槛：应收/收入/小规模销项三条必有（成本两行随商品成本出现，不作门槛）
        assert len(detail["lines"]) >= 3, f"分录行数不足: {len(detail['lines'])}"

        codes = {ln["account_code"] for ln in detail["lines"]}
        assert "1122" in codes, "缺少应收账款科目"
        # 宽容断言钉值（#126 补充）：场景是普票 + tax_rate=0 + tax_amount=0 的小规模销售，
        # 收入科目与小规模销项科目都是必有项，不接受"二选一"（旧的 `6001 or 222101`
        # 在引擎错挂一般纳税人销项科目 222101 时仍会放行）。
        assert "6001" in codes, "缺少主营业务收入科目"
        assert "222103" in codes, "缺少应交增值税-小规模科目"
        # 金额同样钉死：借 1122 = 贷 6001 = 200.00，小规模销项按税额 0 入账
        amounts = {ln["account_code"]: (Decimal(str(ln["debit"])), Decimal(str(ln["credit"])))
                   for ln in detail["lines"]}
        assert amounts["1122"] == (Decimal("200.00"), Decimal("0")), amounts["1122"]
        assert amounts["6001"] == (Decimal("0"), Decimal("200.00")), amounts["6001"]
        assert amounts["222103"] == (Decimal("0"), Decimal("0.00")), amounts["222103"]


class TestTrialBalance:
    """试算平衡表 API"""

    def test_balanced_after_sale(self, client):
        pid = ensure_test_product(1)
        cid = _get_cid(client, "TB1")
        _create_sale(client, pid, cid)

        resp = client.get("/api/finance/reports/trial-balance",
                          params={"date": "2026-12-31"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "rows" in data
        assert "total_debit" in data
        assert "total_credit" in data
        assert data["balanced"] is True, \
            f"试算不平衡: 借={data['total_debit']}, 贷={data['total_credit']}"

    def test_total_debit_equals_total_credit(self, client):
        """借=贷且金额非零：空库时 balanced 与借贷相等都退化成 0 == 0，必须先造一笔销售。"""
        pid = ensure_test_product(1)
        cid = _get_cid(client, "TB2")
        _create_sale(client, pid, cid)

        resp = client.get("/api/finance/reports/trial-balance",
                          params={"date": "2026-12-31"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["rows"], data
        assert Decimal(str(data["total_debit"])) > 0, data
        assert Decimal(str(data["total_debit"])) == Decimal(str(data["total_credit"])), data
        # balanced 是接口自己算的结论，不是借贷两数的同义反复——它必须跟着一致
        assert data["balanced"] is True, data

    def test_balance_sheet_reflects_posted_sale(self, client):
        """有业务时资产负债表三项金额非零且仍平衡。

        会计预检查接口在空账本上返回 0 == 0 + 0 的「平衡」，
        单靠恒等式无法区分「平衡」与「没出数」；这里先造一笔销售再验。
        """
        pid = ensure_test_product(1)
        cid = _get_cid(client, "BSC1")
        _create_sale(client, pid, cid)

        resp = client.get("/api/accounting/balance-sheet?date=2026-12-31", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True, data
        result = data["result"]
        assets = Decimal(str(result["total_assets"]))
        liabilities = Decimal(str(result["total_liabilities"]))
        equity = Decimal(str(result["total_equity"]))
        assert assets != 0, f"有销售后资产不应为 0：{data}"
        assert assets == liabilities + equity, data


class TestPartnerReceivable:
    """往来余额 + 账龄 API"""

    def test_customer_balance_and_aging(self, client):
        pid = ensure_test_product(1)
        cid = _get_cid(client, "PR1")
        _create_sale(client, pid, cid)

        resp = client.get(f"/api/finance/receivable/partner/{cid}",
                          params={"partner_type": "customer"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["partner_id"] == cid
        assert data["partner_type"] == "customer"
        assert float(data["balance"]) != 0
        for bucket in ("0-30", "31-60", "61-90", "90+"):
            assert bucket in data["aging"]

    def test_explicit_as_of_date(self, client):
        """显式传 as_of_date 仍可用（前端 AgingReport 总是传）"""
        pid = ensure_test_product(1)
        cid = _get_cid(client, "PR3")
        _create_sale(client, pid, cid)

        resp = client.get(f"/api/finance/receivable/partner/{cid}",
                          params={"partner_type": "customer", "as_of_date": "2026-06-30"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert float(data["balance"]) != 0
        for bucket in ("0-30", "31-60", "61-90", "90+"):
            assert bucket in data["aging"]

    def test_bad_as_of_date_rejected(self, client):
        """非法日期格式返回 422 而非 500"""
        cid = _get_cid(client, "PR4")
        resp = client.get(f"/api/finance/receivable/partner/{cid}",
                          params={"partner_type": "customer", "as_of_date": "2026-6-30"},
                          headers=HEADERS)
        assert resp.status_code == 422

    def test_supplier_balance_and_aging(self, client):
        pid = ensure_test_product(1)
        sid = _get_sid(client, "SP1")

        # 查询供应商名（发票驱动需要 counterparty_name 匹配供应商）
        sup_resp = client.get(f"/api/suppliers/{sid}", headers=HEADERS)
        sup_name = sup_resp.json().get("name", f"供应商{sid}")

        # 发票驱动创建采购单（小规模纳税人：tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 5 * 50 = 250
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-IN-FIN-{sid}-{pid}",
            "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "250.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": sup_name,
            "seller_name": sup_name, "buyer_name": "本公司",
            "issue_date": "2026-06-10",
            "purchase_order_action": "auto_create",
            "items": [{"product_id": pid, "quantity": 5, "unit_price": "50.00", "tax_rate": "0"}],
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"创建采购失败: {resp.text}"

        resp = client.get(f"/api/finance/receivable/partner/{sid}",
                          params={"partner_type": "supplier"},
                          headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["partner_type"] == "supplier"
        for bucket in ("0-30", "31-60", "61-90", "90+"):
            assert bucket in data["aging"]


class TestReadOnlyWithoutLedger:
    """未初始化账簿（只有 Account、没有 Ledger）时，GET 不得懒建账被写入守卫拦成 403。"""

    def test_get_endpoints_return_empty_instead_of_writing(self, client):
        created = client.post("/api/accounts", json={
            "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            "name": "虚构未初始化账簿", "code": "FIN-GET-NO-LEDGER", "type": "company",
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        headers = make_headers(operator="user", account_id=created.json()["id"])

        chart = client.get("/api/finance/accounts/chart", headers=headers)
        assert chart.status_code == 200, chart.text
        assert chart.json()["items"] == []

        moves = client.get("/api/finance/journal/moves", headers=headers)
        assert moves.status_code == 200, moves.text
        assert moves.json()["items"] == []

        trial = client.get("/api/finance/reports/trial-balance",
                           params={"date": "2026-10-28"}, headers=headers)
        assert trial.status_code == 200, trial.text
        assert trial.json()["rows"] == []

        partner = client.get("/api/finance/receivable/partner/1",
                             params={"partner_type": "customer"}, headers=headers)
        assert partner.status_code == 200, partner.text
        assert float(partner.json()["balance"]) == 0

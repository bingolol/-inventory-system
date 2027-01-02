"""#475 跨单据独立核对（只读）。

覆盖四类对象的独立依据核对：
- 销售、采购、退货：从原单明细与有效退货记录推应有净量/金额，比出入库流水与按来源生效的分录；
- 库存成本：从期初、有效入库金额、成本调整和已结转成本重算剩余价值，比库存明细与总账；
- 资金与往来：逐笔核对收付、冲销、资金流水与凭证，再按往来对象比总账；
- 期初与报表：核对期初生效凭证、库存与资金，报表解释只计一次，亏损方向正确，历史只读。

验收场景：
1. 库存与总账同时重复（采购 2 件变 4 件）仍能从采购原单查出；
2. 两笔反向差异合计为零仍逐笔报警；
3. 正常分批退货、预收、跨月未结清、仅有金额的期初（待核）有对照，不误拦；
4. 核对只读，不改业务数据与报表原值。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from account_codes import BANK_DEPOSITS, PAID_IN_CAPITAL, PROFIT_DISTRIBUTION
from test_support.journal_bypass import seed_unposted_cash_reversal
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from finance_integration import post_journal
from helpers import field, get_account_id, make_headers
from enums import PaymentStatus
from models import (
    BankAccount,
    Inventory,
    OpeningBalance,
    PurchaseOrder,
    Receipt,
    ReturnAllocation,
    SaleOrder,
    StockMove,
)
from models_finance import AccountMove, AccountMoveLine, Ledger
from operation_result import EntityType

pytestmark = pytest.mark.integration

from test_support.reconciliation_fixtures import dup_move as _dup_move


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _key(prefix="recon"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _opening(client, *, date_str="2026-01-01", bank="0", inventory="0",
             capital="0", retained="0", cash="0", ar="0", ap="0", items=None,
             bank_items=None):
    payload = {
        "date": date_str,
        "cash_balance": cash, "bank_balance": bank, "accounts_receivable": ar,
        "inventory_value": inventory,
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": ap, "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": capital, "retained_earnings": retained,
        "force": False,
    }
    if items is not None:
        payload["items"] = [
            {"product_id": pid, "quantity": qty, "unit_cost": str(cost)}
            for pid, qty, cost in items
        ]
    if bank_items is not None:
        payload["bank_items"] = [{"bank_account_id": bank_id, "amount": str(amount)}
                                 for bank_id, amount in bank_items]
    resp = client.post("/api/opening-balances", json=payload, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _no_invoice_purchase(client, supplier_id, product_id, qty, unit_price,
                         date_str="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": date_str,
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price)}],
        "idempotency_key": _key("buy"),
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _no_invoice_sale(client, product_id, qty, gross_unit_price,
                     date_str="2026-06-10", customer_id=None):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id,
        "business_date": date_str,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": qty,
                   "gross_unit_price": str(gross_unit_price)}],
        "idempotency_key": _key("sell"),
        "evidence": "手写收据",
    }, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _sale_return(client, sale_id, product_id, qty, date_str="2026-06-20"):
    # This fixture is called only for a newly intended return, not a retry.
    resp = client.post(f"/api/sales/{sale_id}/return", headers=_h(), json={
        "return_date": date_str,
        "reason": "测试退货",
        "idempotency_key": _key("return"),
        "items": [{"product_id": product_id, "quantity": qty}],
    })
    assert resp.status_code == 200, resp.text
    return field(resp.json(), "entity_id") or resp.json()


def _receipt(client, sale_id, bank_id, amount, date_str="2026-06-20"):
    resp = client.post("/api/receipts", json={
        "receipt_type": "sale",
        "related_entity_type": "sale_order",
        "related_entity_id": sale_id,
        "amount": str(amount),
        "receipt_method": "company",
        "receipt_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
        "idempotency_key": _key("receipt"),
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _payment(client, purchase_id, bank_id, amount, date_str="2026-06-25"):
    resp = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{date_str}T00:00:00",
        "bank_account_id": bank_id,
        "idempotency_key": _key("payment"),
    }, headers=_h())
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _recon(client, as_of=None):
    params = {"as_of": as_of} if as_of else None
    resp = client.get("/api/accounting/independent-reconciliation",
                      params=params, headers=_h())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["check"] == "independent_reconciliation"
    assert data["read_only"] is True
    return data


def _items_by_category(section):
    return {item["category"]: item for item in section["items"]}


def _fingerprint(db):
    db.expire_all()
    return {
        "stock_moves": db.query(StockMove).count(),
        "moves": db.query(AccountMove).count(),
        "lines": db.query(AccountMoveLine).count(),
        "inventory": [
            (row.product_id, str(row.quantity_l4), str(row.total_value_l4))
            for row in db.query(Inventory).order_by(Inventory.id).all()
        ],
        "banks": [
            (row.id, str(row.balance_l4))
            for row in db.query(BankAccount).order_by(BankAccount.id).all()
        ],
        "openings": db.query(OpeningBalance).count(),
        "receipts": db.query(Receipt).count(),
    }


def _ledger_id(db):
    ledger = db.query(Ledger).order_by(Ledger.id).first()
    assert ledger is not None
    return ledger.id
class TestNormalChainAndReadOnly:
    def test_全链路正常通过且核对只读(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)

        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")], bank_items=[(bank_id, "1000")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(client, pid, 1, "113.00", customer_id=customer_id)
        _sale_return(client, sale_id, pid, 1)
        _receipt(client, sale_id, bank_id, "113.00")
        _payment(client, purchase_id, bank_id, "100.00")

        before = _fingerprint(db)
        bs_before = client.get("/api/financial-reports/balance-sheet",
                               params={"date": "2026-06-30"}, headers=h)
        assert bs_before.status_code == 200, bs_before.text

        data = _recon(client)
        assert data["status"] == "passed", data["items"]
        assert data["summary"]["differences"] == 0
        assert data["summary"]["pending"] == 0
        for key in ("orders", "inventory_cost", "funds_counterparties", "opening_report"):
            assert data["sections"][key]["status"] == "passed", data["sections"][key]
        assert data["items"] == []

        bs_after = client.get("/api/financial-reports/balance-sheet",
                              params={"date": "2026-06-30"}, headers=h)
        assert bs_after.status_code == 200
        assert bs_after.json() == bs_before.json()
        assert _fingerprint(db) == before


    def test_actual_cache_comparison_never_replaces_independent_facts_or_cutoff(self, client, db):
        """Only actual L4 observations change; original facts and GL stay true."""
        from tests.integration.test_purchase_invoice_linked_advance_result import _physical

        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")], bank_items=[(bank_id, "1000")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        _payment(client, purchase_id, bank_id, "100")
        db.expire_all()
        inv = db.query(Inventory).filter_by(account_id=get_account_id(), product_id=pid).one()
        bank = db.get(BankAccount, bank_id)
        assert (inv.quantity_l4, inv.total_value_l4, bank.balance_l4) == (
            12, Decimal("600"), Decimal("900"),
        )

        categories = {"inventory_cache_value", "bank_account_balance"}

        def cache_items(result):
            return {row["category"]: row for row in result["items"]
                    if row["category"] in categories}

        def summary_business(day):
            response = client.get("/api/accounting/reconciliation-summary", params={"date": day}, headers=h)
            assert response.status_code == 200, response.text
            row, = [item for item in response.json()["checks"] if item["key"] == "business_reconciliation"]
            assert row["run"] is True, row
            return row

        def assert_independent_totals(result, stock, funds):
            inventory, = [row for row in result["object_results"] if row["category"] == "inventory_gl_value"]
            assert (inventory["expected"], inventory["actual"]) == (stock, stock)
            total = result["sections"]["funds_counterparties"]["bank_book_evidence"]["total"]
            assert (total["expected"], total["actual"]) == (funds, funds)

        def assert_cache_not_observed(result):
            assert cache_items(result) == {}
            skipped = {category for row in result["coverage"]["skipped"] for category in row.get("categories", [])}
            assert categories <= skipped

        today = date.today().isoformat()
        # Positive control through both actual user-facing read paths.
        baseline = _recon(client)
        assert cache_items(baseline) == {}
        assert_independent_totals(baseline, "600.00", "900.00")
        assert cache_items(summary_business(today)) == {}

        # Import a separate, synthetic historical copy with only L4 corruption.
        # No production mutation or normal write bypass; original rows stay intact.
        original_engine = db.get_bind()
        original_rows = _physical(original_engine)
        db.load_history(
            (inv, {"quantity_l4": 14, "average_cost_l4": Decimal("60"),
                   "total_value_l4": Decimal("840")}),
            (bank, {"balance_l4": Decimal("1080")}),
        )
        db.expire_all()
        copied_engine = db.get_bind()
        assert copied_engine is not original_engine
        assert _physical(original_engine) == original_rows
        # The isolated HTTP fixture keys its real login token by engine.
        # Seed that test identity on the copied database before measuring
        # read-only effects; no application endpoint has run on it yet.
        assert client._provider_headers(h).get("Authorization")
        corrupted_rows = _physical(copied_engine)

        current = _recon(client)
        assert_independent_totals(current, "600.00", "900.00")
        # The dated summary still includes current observations on today's date.
        for business in (current, summary_business(today)):
            observed = cache_items(business)
            assert set(observed) == categories, observed
            inventory = observed["inventory_cache_value"]
            assert inventory["source_document"]["id"] == pid
            assert (inventory["expected_value"], inventory["actual_value"],
                    inventory["difference_amount"]) == ("600.00", "840.00", "240.00")
            balance = observed["bank_account_balance"]
            assert balance["source_document"]["id"] == bank_id
            assert (balance["expected_value"], balance["actual_value"],
                    balance["difference_amount"]) == ("900.00", "1080.00", "180.00")
            assert balance["evidence_identity"] == "cache_consistency"

        # Explicit cutoff on the raw independent endpoint has always omitted
        # current caches, including today; the summary only omits truly past ones.
        assert_cache_not_observed(_recon(client, as_of=today))
        historic = _recon(client, as_of="2026-05-31")
        assert_independent_totals(historic, "500.00", "1000.00")
        assert_cache_not_observed(historic)
        assert_cache_not_observed(summary_business("2026-05-31"))
        # Neither endpoint writes a fix or changes original source evidence.
        assert _physical(copied_engine) == corrupted_rows
        assert _physical(original_engine) == original_rows


class TestDuplicateStockAndLedgerFoundFromSource:
    def test_库存与总账同时重复仍能从采购原单查出(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")

        db.expire_all()
        move = db.query(StockMove).filter(
            StockMove.source_type == EntityType.PURCHASE_ORDER.value,
            StockMove.source_id == purchase_id,
        ).one()
        # 同时重复库存流水与库存缓存（2 件变 4 件）
        db.add(StockMove(
            account_id=move.account_id, product_id=pid,
            quantity_l1=move.quantity_l1, unit_cost_l2=move.unit_cost_l2,
            total_cost_l2=move.total_cost_l2,
            source_type=EntityType.PURCHASE_ORDER.value,
            source_id=purchase_id, move_date_l1=move.move_date_l1,
        ))
        inv = db.query(Inventory).filter_by(account_id=get_account_id(), product_id=pid).one()
        inv.quantity_l4 = 4
        inv.total_value_l4 = 200.0
        inv.average_cost_l4 = 50.0

        # 同时重复采购凭证（存货与应付同时翻倍）
        orig_move = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PURCHASE_ORDER.value,
            AccountMove.source_id == purchase_id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        _dup_move(db, orig_move)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        orders = data["sections"]["orders"]
        assert orders["status"] == "differences_found"
        qty_item = _items_by_category(orders)["purchase_quantity"]
        assert qty_item["source_document"]["kind"] == EntityType.PURCHASE_ORDER.value
        assert qty_item["source_document"]["id"] == purchase_id
        assert qty_item["expected_value"] == "2"
        assert qty_item["actual_value"] == "4"
        assert qty_item["difference_amount"] == "2"
        assert qty_item["difference_direction"] == "overstated"
        assert qty_item["evidence_identity"] == "independent"

        amt_item = _items_by_category(orders)["order_voucher_amount"]
        assert amt_item["source_document"]["id"] == purchase_id
        assert amt_item["expected_value"] == "100.00"
        assert amt_item["actual_value"] == "200.00"
        assert amt_item["difference_direction"] == "overstated"

        inventory = data["sections"]["inventory_cost"]
        assert inventory["status"] == "differences_found"
        cats = _items_by_category(inventory)
        assert cats["inventory_cache_value"]["expected_value"] == "100.00"
        assert cats["inventory_cache_value"]["actual_value"] == "200.00"
        assert cats["inventory_gl_value"]["expected_value"] == "100.00"
        assert cats["inventory_gl_value"]["actual_value"] == "200.00"


class TestOppositeDifferencesNetZeroStillReported:
    def test_两笔反向差异合计为零仍逐笔报警(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        order_a = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        order_b = _no_invoice_purchase(client, supplier_id, pid, 2, "50")

        db.expire_all()
        moves = {
            m.source_id: m for m in db.query(StockMove).filter(
                StockMove.product_id == pid,
                StockMove.source_type == EntityType.PURCHASE_ORDER.value,
            ).all()
        }
        reverse_type = f"{EntityType.PURCHASE_ORDER.value}_reversal"
        # A 单多记 2 件（插入 +2），B 单少记 2 件（插入 -2）：库存合计仍 4 件、总价值仍 200
        db.add(StockMove(
            account_id=get_account_id(), product_id=pid,
            quantity_l1=2, unit_cost_l2=50.0, total_cost_l2=100.0,
            source_type=reverse_type, source_id=order_a,
            move_date_l1=moves[order_a].move_date_l1,
        ))
        db.add(StockMove(
            account_id=get_account_id(), product_id=pid,
            quantity_l1=-2, unit_cost_l2=50.0, total_cost_l2=100.0,
            source_type=reverse_type, source_id=order_b,
            move_date_l1=moves[order_b].move_date_l1,
        ))

        # 凭证金额同步做成反向差额：A 单重复一张（100→200），B 单原凭证被反向（100→0），合计仍 200
        orig_a = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PURCHASE_ORDER.value,
            AccountMove.source_id == order_a,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        _dup_move(db, orig_a)
        orig_b = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PURCHASE_ORDER.value,
            AccountMove.source_id == order_b,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        lines_b = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == orig_b.id).all()
        reversal_b = AccountMove(
            ledger_id=orig_b.ledger_id,
            journal_id=orig_b.journal_id,
            name=f"{orig_b.name}-REV-{uuid.uuid4().hex[:4]}",
            move_type="reverse_entry",
            date_l1=orig_b.date_l1,
            state="draft",
            ref=orig_b.ref,
            source_type=EntityType.REVERSE_ENTRY.value,
            source_id=orig_b.source_id,
            is_reversal=True,
            reversed_entry_id=orig_b.id,
            amount_total_l2=float(orig_b.amount_total_l2),
            amount_untaxed_l2=float(orig_b.amount_untaxed_l2),
            amount_tax_l2=float(orig_b.amount_tax_l2),
        )
        db.add(reversal_b)
        db.flush()
        for line in lines_b:
            db.add(AccountMoveLine(
                move_id=reversal_b.id,
                ledger_account_id=line.ledger_account_id,
                debit_l2=float(line.credit_l2),
                credit_l2=float(line.debit_l2),
                name=line.name,
                partner_id=line.partner_id,
                partner_type=line.partner_type,
            ))
        db.flush()
        reversal_b.state = "posted"
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        orders = data["sections"]["orders"]
        qty_items = [i for i in orders["items"] if i["category"] == "purchase_quantity"]
        amt_items = [i for i in orders["items"] if i["category"] == "order_voucher_amount"]
        assert len(qty_items) == 2, qty_items
        assert len(amt_items) == 2, amt_items

        qty_by_order = {i["source_document"]["id"]: i for i in qty_items}
        assert qty_by_order[order_a]["expected_value"] == "2"
        assert qty_by_order[order_a]["actual_value"] == "4"
        assert qty_by_order[order_a]["difference_direction"] == "overstated"
        assert qty_by_order[order_b]["expected_value"] == "2"
        assert qty_by_order[order_b]["actual_value"] == "0"
        assert qty_by_order[order_b]["difference_direction"] == "understated"

        amt_by_order = {i["source_document"]["id"]: i for i in amt_items}
        assert amt_by_order[order_a]["expected_value"] == "100.00"
        assert amt_by_order[order_a]["actual_value"] == "200.00"
        assert amt_by_order[order_b]["expected_value"] == "100.00"
        assert amt_by_order[order_b]["actual_value"] == "0.00"
        assert amt_by_order[order_a]["difference_direction"] == "overstated"
        assert amt_by_order[order_b]["difference_direction"] == "understated"

        # 合计差额为零：多计与少计分开计数，不相互抵消
        assert data["summary"]["by_direction"]["overstated"] >= 2
        assert data["summary"]["by_direction"]["understated"] >= 2

        # 库存明细与总账合计未被破坏，说明报警来自逐单独立依据而非汇总数
        inventory = data["sections"]["inventory_cost"]
        inv_cats = {i["category"] for i in inventory["items"]}
        assert "inventory_cache_value" not in inv_cats, inventory["items"]
        assert "inventory_gl_value" not in inv_cats, inventory["items"]
        inbound_items = [i for i in inventory["items"] if i["category"] == "inbound_cost"]
        assert len(inbound_items) == 2, inventory["items"]
        assert {i["difference_direction"] for i in inbound_items} == {"overstated", "understated"}


class TestNormalBusinessNotFlagged:
    def test_分批退货_预收_跨月未结清均不误拦(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)

        _opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        # 跨月未结清：6 月采购，未付款
        _no_invoice_purchase(client, supplier_id, pid, 2, "50", date_str="2026-06-20")
        # 6 月销售，7 月才收款，且超收（预收挂账）
        sale_id = _no_invoice_sale(client, pid, 10, "22.60",
                                   date_str="2026-06-15", customer_id=customer_id)
        _receipt(client, sale_id, bank_id, "250.00", date_str="2026-07-05")
        # 分两批退货：1 件 + 2 件，累计 3 件不超过原单 10 件
        _sale_return(client, sale_id, pid, 1, date_str="2026-07-10")
        _sale_return(client, sale_id, pid, 2, date_str="2026-07-12")

        data = _recon(client)
        assert data["status"] == "passed", data["summary"]
        assert data["summary"]["differences"] == 0
        for key in ("orders", "inventory_cost", "funds_counterparties", "opening_report"):
            assert data["sections"][key]["status"] == "passed", data["sections"][key]


class TestAmountOnlyOpeningListedSeparately:
    def test_仅有金额的期初单列待核不假定数量为零(self, client, db):
        h = _h()
        _opening(client, inventory="300", capital="300", items=None)

        data = _recon(client)
        assert data["summary"]["differences"] == 0
        assert data["summary"]["pending"] == 1
        assert data["status"] == "needs_review"
        opening = data["sections"]["opening_report"]
        assert opening["status"] == "needs_review"
        item = _items_by_category(opening)["opening_amount_only"]
        assert item["status"] == "pending_review"
        assert item["is_difference"] is False
        assert item["expected_value"] == "300.00"
        assert item["actual_display"] == "未找到"
        assert item["source_document"]["kind"] == EntityType.OPENING_BALANCE.value
        assert any("不假定数量为零" in note for note in item["notes"])

        # 未分摊到商品的期初金额计入总账核对口径，不产生库存总账差异
        inventory = data["sections"]["inventory_cost"]
        assert inventory["status"] == "passed", inventory


class TestOpeningReportExplanation:
    def test_报表解释只计一次_重复期初凭证被查出(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])

        clean = _recon(client)
        assert clean["status"] == "passed", clean["summary"]
        opening = clean["sections"]["opening_report"]
        explanation = opening["report_explanation"]
        assert explanation["checked"] is True
        assert explanation["total_assets"] == "1500.00"
        assert explanation["total_equity"] == "1500.00"

        db.expire_all()
        ob = db.query(OpeningBalance).filter(OpeningBalance.is_reversed == False).one()  # noqa: E712
        orig = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.OPENING_BALANCE.value,
            AccountMove.source_id == ob.id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).one()
        _dup_move(db, orig)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        opening = data["sections"]["opening_report"]
        cats = _items_by_category(opening)
        assert "opening_voucher_line" in cats
        assert "opening_report_explanation" in cats
        report_item = cats["opening_report_explanation"]
        assert report_item["expected_value"] != report_item["actual_value"]
        assert report_item["difference_direction"] == "overstated"

    def test_亏损方向正确且期初只计一次(self, client, db):
        _ledger_id(db)
        bank_id, _ = api_create_bank_account(client, _h())
        bank = db.query(BankAccount).filter(BankAccount.id == bank_id).one()
        bank.balance_l4 = 90.0
        ob = OpeningBalance(
            account_id=get_account_id(),
            date_l1=date(2026, 1, 1),
            cash_balance_l1=0.0,
            bank_balance_l1=90.0,
            accounts_receivable_l1=0.0,
            inventory_value_l1=0.0,
            fixed_assets_original_l1=0.0,
            accumulated_depreciation_l1=0.0,
            intangible_assets_original_l1=0.0,
            accumulated_amortization_l1=0.0,
            accounts_payable_l1=0.0,
            tax_payable_l1=0.0,
            long_term_borrowings_l1=0.0,
            paid_in_capital_l1=100.0,
            retained_earnings_l1=-10.0,
            is_reversed=False,
        )
        db.add(ob)
        db.flush()
        # 亏损方向：未分配利润为负，等价于在利润分配科目记借方 10
        post_journal(db, get_account_id(), EntityType.OPENING_BALANCE.value, {
            "date": "2026-01-01",
            "source_model": EntityType.OPENING_BALANCE.value,
            "source_id": ob.id,
            "lines": [
                {"account_code": BANK_DEPOSITS, "debit": Decimal("90.00"),
                 "credit": Decimal("0.00")},
                {"account_code": PROFIT_DISTRIBUTION, "debit": Decimal("10.00"),
                 "credit": Decimal("0.00")},
                {"account_code": PAID_IN_CAPITAL, "debit": Decimal("0.00"),
                 "credit": Decimal("100.00")},
            ],
        })
        db.commit()

        before = _fingerprint(db)
        data = _recon(client)
        assert data["status"] == "passed", data["summary"]
        opening = data["sections"]["opening_report"]
        explanation = opening["report_explanation"]
        assert explanation["total_assets"] == "90.00"
        assert explanation["total_equity"] == "90.00"
        assert explanation["retained_earnings"] == "-10.00"
        assert _fingerprint(db) == before


class TestReversedReceiptVoucherStillActive:
    def test_收款冲销后原凭证仍生效被逐笔查出(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="0", inventory="100", capital="100",
                 items=[(pid, 20, "5")])
        sale_id = _no_invoice_sale(client, pid, 1, "113.00")
        receipt_id = _receipt(client, sale_id, bank_id, "113.00")

        # 模拟只冲银行流水、不反向原收款凭证（测试旁路，不改生产签名）
        seed_unposted_cash_reversal(db, get_account_id(), receipt_id)
        db.commit()

        data = _recon(client)
        assert data["status"] == "differences_found"
        funds = data["sections"]["funds_counterparties"]
        assert funds["status"] == "differences_found"
        voucher_items = [i for i in funds["items"] if i["category"] == "receipt_voucher"]
        assert voucher_items, funds["items"]
        item = voucher_items[0]
        assert item["source_document"]["id"] == receipt_id
        assert item["expected_value"] == "0.00"
        assert item["actual_value"] == "113.00"
        assert item["difference_direction"] == "overstated"


def _needs_review_allocation(*, order_type: str, order_id: int, product_id: int,
                             return_type: str):
    return ReturnAllocation(
        account_id=get_account_id(), order_type=order_type, order_id=order_id,
        product_id=product_id, return_type=return_type, return_id=999999,
        return_date=date(2026, 6, 25),
        quantity=Decimal("1"), original_quantity=Decimal("2"),
        cumulative_quantity=Decimal("1"), original_cost=Decimal("50"),
        prior_cost=Decimal("0"), current_cost=Decimal("50"),
        original_tax=Decimal("0"), prior_tax=Decimal("0"), current_tax=Decimal("0"),
        basis_json={"source": "legacy_unknown"},
    )


class TestPaymentStatusNeedsReviewAndReturnNetting:
    """#486 审查 P1：待核状态落待核事项不报已证实差异；结算状态按有效退货净额推导。"""

    def test_待核销售单列待核事项_不报已证实差异且不露英文枚举值(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(client, pid, 2, "101.00", customer_id=customer_id)
        db.add(_needs_review_allocation(
            order_type="sale_order", order_id=sale_id, product_id=pid,
            return_type="sale_return"))
        db.commit()
        _receipt(client, sale_id, bank_id, "50.00", date_str="2026-06-26")
        db.expire_all()
        assert db.get(SaleOrder, sale_id).payment_status == PaymentStatus.NEEDS_REVIEW

        data = _recon(client)
        funds = data["sections"]["funds_counterparties"]
        rows = [item for item in funds["items"]
                if item["category"] == "sale_order_payment_status"]
        assert len(rows) == 1, funds["items"]
        item = rows[0]
        assert item["status"] == "pending_review"
        assert item["is_difference"] is False
        assert item["actual_value"] == "待核"
        assert item["expected_value"] is None
        assert item["difference_direction"] is None
        assert item["difference_amount"] is None
        visible = " ".join(str(item[key]) for key in (
            "category_label", "root_cause_label", "expected_value", "actual_value",
            "actual_display", "basis", "notes"))
        assert "needs_review" not in visible
        assert data["summary"]["differences"] == 0

    def test_待核采购单列待核事项_不按原单总额判状态一致(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        db.add(_needs_review_allocation(
            order_type="purchase_order", order_id=purchase_id, product_id=pid,
            return_type="purchase_return"))
        db.commit()

        data = _recon(client)
        funds = data["sections"]["funds_counterparties"]
        rows = [item for item in funds["items"]
                if item["category"] == "purchase_order_payment_status"]
        assert len(rows) == 1, funds["items"]
        item = rows[0]
        assert item["status"] == "pending_review"
        assert item["is_difference"] is False
        assert item["actual_value"] == "未支付"
        assert item["expected_value"] is None
        visible = " ".join(str(item[key]) for key in (
            "category_label", "root_cause_label", "expected_value", "actual_value",
            "actual_display", "basis", "notes"))
        assert "needs_review" not in visible
        assert data["summary"]["differences"] == 0

    def test_销售退货后按净额结清不报付款状态差异(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        sale_id = _no_invoice_sale(client, pid, 2, "101.00", customer_id=customer_id)
        _sale_return(client, sale_id, pid, 1, date_str="2026-06-15")
        _receipt(client, sale_id, bank_id, "101.00", date_str="2026-06-20")
        db.expire_all()
        assert db.get(SaleOrder, sale_id).payment_status == PaymentStatus.PAID

        data = _recon(client)
        funds = data["sections"]["funds_counterparties"]
        assert [item for item in funds["items"]
                if item["category"] == "sale_order_payment_status"] == []
        assert data["status"] == "passed", data["summary"]

    def test_采购退货后按净额结清不报付款状态差异(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        supplier_id, _ = api_create_supplier(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        _opening(client, bank="1000", inventory="500", capital="1500",
                 items=[(pid, 10, "50")])
        purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
        resp = client.post(f"/api/purchases/{purchase_id}/return", headers=h, json={
            "return_date": "2026-06-15", "reason": "测试退货",
            "items": [{"product_id": pid, "quantity": 1}],
            "idempotency_key": _key("purchase-return"),
        })
        assert resp.status_code == 200, resp.text
        _payment(client, purchase_id, bank_id, "50.00", date_str="2026-06-20")
        db.expire_all()
        assert db.get(PurchaseOrder, purchase_id).payment_status == PaymentStatus.PAID

        data = _recon(client)
        funds = data["sections"]["funds_counterparties"]
        assert [item for item in funds["items"]
                if item["category"] == "purchase_order_payment_status"] == []
        assert data["status"] == "passed", data["summary"]

"""应收应付核销与账龄回归（业务接口层）

背景：服务销售不含税 100 + 税 1 = 价税 101，全额收款 101 后，
应收余额为 0 但客户账龄 0-30 天曾虚高为 202。

覆盖边界：全额、部分、多笔（关联单优先 / 未关联按业务日期）、超额收款
保留未分摊、跨单不占用已关联收付款、红冲退款、销售退货，以及应付账款同类场景。
"""
import json
import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func

from helpers import make_headers, PAID_IN_FULL_HINT, field, get_account_id
from factories import api_create_customer, api_create_product, api_create_supplier
from test_support.journal_bypass import seed_unposted_cash_reversal
from enums import OrderStatus
from engine_finance import FinanceEngine
from engine_journal import JournalEngine
from engine_receivable import ReceivableEngine
from models import (
    BankTransaction, OperationLog, Payment, PurchaseOrder, Receipt, SaleOrder,
)
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, LedgerAccountBalance, SaleReturn, SaleReturnItem,
)

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")
AS_OF = "2026-06-30"
ZERO = Decimal("0")


def _tag():
    return uuid.uuid4().hex[:8]


def _customer(client, label):
    cid, _ = api_create_customer(client, HEADERS, name=f"虚构核销客户-{label}-{_tag()}")
    name = client.get(f"/api/customers/{cid}", headers=HEADERS).json()["name"]
    return cid, name


def _supplier(client, label):
    sid, _ = api_create_supplier(client, HEADERS, name=f"虚构核销供应商-{label}-{_tag()}")
    name = client.get(f"/api/suppliers/{sid}", headers=HEADERS).json()["name"]
    return sid, name


def _service(client, label):
    pid, _ = api_create_product(client, HEADERS, name=f"虚构服务-{label}-{_tag()}",
                                track_inventory=False)
    return pid


def _sale(client, customer_name, product_id, *, gross="101.00", tax="1.00",
          issue_date="2026-06-15", quantity=1, unit_price="100.00"):
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-AR-{_tag()}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": gross, "tax_rate": "0.01", "tax_amount": tax,
        "counterparty_name": customer_name,
        "seller_name": "本公司", "buyer_name": customer_name,
        "issue_date": issue_date,
        "business_date": issue_date,
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "sale_order_id")


def _purchase(client, supplier_name, product_id, *, gross="101.00", tax="1.00",
              issue_date="2026-06-15", quantity=1, unit_price="100.00"):
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-AP-{_tag()}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": gross, "tax_rate": "0.01", "tax_amount": tax,
        "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "本公司",
        "issue_date": issue_date,
        "business_date": issue_date,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price, "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "data", "related_order_id")


def _receipt(client, sale_id, amount, receipt_date="2026-06-15", bank_account_id=None):
    # 公司到账必须落到本账本已核实的银行账户，不按首户或同额推断；用例没指定就现建一个。
    if bank_account_id is None:
        bank_account_id = _bank_account(client)
    payload = {
        "sale_order_id": sale_id,
        "amount": str(amount),
        "receipt_date": f"{receipt_date}T00:00:00",
        "receipt_method": "company",
        "bank_account_id": bank_account_id,
        "description": "虚构收款",
    }
    resp = client.post("/api/receipts", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _payment(client, purchase_id, amount, payment_date="2026-06-15", bank_account_id=None):
    payload = {
        "payment_method": 'company', "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": str(amount),
        "payment_date": f"{payment_date}T00:00:00",
        "description": "虚构付款",
    }
    if bank_account_id is not None:
        payload["bank_account_id"] = bank_account_id
    resp = client.post("/api/payments", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "entity_id")


def _bank_account(client, opening="5000.00"):
    """虚构银行账户并注入测试资金（只影响测试账本）"""
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "虚构银行", "account_number": f"TEST{_tag()}", "balance": 0,
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    bank_id = resp.json()["id"]

    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": opening,
        "transaction_date": "2026-01-01T00:00:00",
        "description": "虚构测试资金",
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return bank_id


def _legacy_cancel_sale(db, sale_id, receipt_id):
    """构造历史遗留形态（新规则已禁止带有效收款取消）：收款记录与销售单已冲回，收款凭证未冲红。"""
    account_id = get_account_id()
    seed_unposted_cash_reversal(db, account_id, receipt_id)
    FinanceEngine(db, account_id).reverse_sale(sale_id, force=True)
    db.get(SaleOrder, sale_id).status = OrderStatus.CANCELLED
    db.commit()


def _legacy_cancel_purchase(db, purchase_id, payment_id):
    """构造历史遗留形态（新规则已禁止带有效付款取消）：付款记录与采购单已冲回，付款凭证未冲红。"""
    account_id = get_account_id()
    seed_unposted_cash_reversal(db, account_id, payment_id, payment=True)
    FinanceEngine(db, account_id).reverse_purchase(purchase_id, force=True)
    db.get(PurchaseOrder, purchase_id).status = OrderStatus.CANCELLED
    db.commit()


def _receivable_line(db, source_type, source_id):
    return db.query(AccountMoveLine).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,
        LedgerAccount.code.in_(("1122", "2202")),
    ).order_by(AccountMoveLine.id.desc()).first()


def _aging(client, partner_id, partner_type="customer", as_of=AS_OF):
    resp = client.get(f"/api/finance/receivable/partner/{partner_id}", params={
        "partner_type": partner_type, "as_of_date": as_of,
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bucket(data, bucket):
    return Decimal(str(data["aging"][bucket]))


def _sum_aging(data):
    return sum(Decimal(str(v)) for v in data["aging"].values())


class TestCustomerAging:
    """客户应收：收款核销后账龄与余额一致"""

    def test_full_receipt_clears_aging(self, client):
        """不含税 100 + 税 1 = 101，全额收款 101 后账龄必须为 0（原缺陷为 202）"""
        cid, name = _customer(client, "全额")
        pid = _service(client, "全额")
        sale_id = _sale(client, name, pid)
        _receipt(client, sale_id, "101.00")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert all(_bucket(data, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        # 凭证详情可看到 1122 已核销、剩余额为 0（防止 residual 展示回退）
        moves = client.get("/api/finance/journal/moves", params={
            "move_type": "receipt", "page_size": 50,
        }, headers=HEADERS).json()["items"]
        receipt_move = moves[0]
        detail = client.get(f"/api/finance/journal/moves/{receipt_move['id']}",
                            headers=HEADERS).json()
        ar_line = next(ln for ln in detail["lines"] if ln["account_code"] == "1122")
        assert Decimal(str(ar_line["amount_residual"])) == ZERO
        assert ar_line["reconciled"] is True

    def test_partial_receipt_then_final(self, client):
        """部分收款只冲减对应金额，第二次收款后清零"""
        cid, name = _customer(client, "部分")
        pid = _service(client, "部分")
        sale_id = _sale(client, name, pid, issue_date="2026-06-01")
        _receipt(client, sale_id, "40.00", "2026-06-05")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("61.00")
        assert _bucket(data, "0-30") == Decimal("61.00")

        _receipt(client, sale_id, "61.00", "2026-06-06")
        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_receipt_settles_linked_invoice_first(self, client):
        """指定销售单的收款优先核销该单，不按先发生先核销抢老单"""
        cid, name = _customer(client, "指定优先")
        pid = _service(client, "指定优先")
        _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, issue_date="2026-06-20")
        _receipt(client, newer, "101.00", "2026-06-25")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == ZERO

    def test_linked_receipt_leftover_stays_unapplied(self, client, db):
        """关联老单的收款先冲本单，超额 49 不再 FIFO 冲其他销售单"""
        cid, name = _customer(client, "多笔")
        pid = _service(client, "多笔")
        older = _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, gross="202.00", tax="2.00",
                      issue_date="2026-06-20", quantity=2, unit_price="100.00")

        receipt = _receipt(client, older, "150.00", "2026-06-25")

        db.expire_all()
        older_line = _receivable_line(db, "sale_order", older)
        newer_line = _receivable_line(db, "sale_order", newer)
        receipt_line = _receivable_line(db, "receipt", receipt)
        assert Decimal(str(older_line.amount_residual_l2)) == ZERO
        assert Decimal(str(newer_line.amount_residual_l2)) == Decimal("202.00")
        assert Decimal(str(receipt_line.amount_residual_l2)) == Decimal("49.00")
        assert db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.debit_move_id == newer_line.id,
            AccountPartialReconcile.credit_move_id == receipt_line.id,
        ).count() == 0

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("153.00")
        assert _bucket(data, "0-30") == Decimal("153.00")
        assert _bucket(data, "31-60") == ZERO

        second = _receipt(client, older, "153.00", "2026-06-26")
        db.expire_all()
        second_line = _receivable_line(db, "receipt", second)
        assert Decimal(str(second_line.amount_residual_l2)) == Decimal("153.00")
        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_linked_newer_invoice_settled_before_older_with_leftover(self, client, db):
        """关联新单先核销，超额 48 保留待核，不改冲旧单"""
        cid, name = _customer(client, "先新后旧")
        pid = _service(client, "先新后旧")
        older = _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, gross="202.00", tax="2.00",
                      issue_date="2026-06-20", quantity=2, unit_price="100.00")
        receipt = _receipt(client, newer, "250.00", "2026-06-25")

        db.expire_all()
        older_line = _receivable_line(db, "sale_order", older)
        newer_line = _receivable_line(db, "sale_order", newer)
        receipt_line = _receivable_line(db, "receipt", receipt)
        assert Decimal(str(older_line.amount_residual_l2)) == Decimal("101.00")
        assert Decimal(str(newer_line.amount_residual_l2)) == ZERO
        assert Decimal(str(receipt_line.amount_residual_l2)) == Decimal("48.00")
        assert db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.debit_move_id == older_line.id,
            AccountPartialReconcile.credit_move_id == receipt_line.id,
        ).count() == 0

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("53.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("-48.00")
        assert _sum_aging(data) == Decimal("53.00")

    def test_receipt_for_cancelled_sale_is_rejected(self, client):
        """已取消销售单不能收款，更不能静默冲抵其他未结发票"""
        cid, name = _customer(client, "取消单收款")
        pid = _service(client, "取消单收款")
        _sale(client, name, pid, issue_date="2026-05-01")
        cancelled = _sale(client, name, pid, issue_date="2026-06-15")
        resp = client.post(f"/api/sales/{cancelled}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        resp = client.post("/api/receipts", json={
            "sale_order_id": cancelled,
            "amount": "101.00",
            "receipt_date": "2026-06-20T00:00:00",
            "receipt_method": "company",
            "description": "虚构：给已取消销售单收款",
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert field(resp.json(), "error", "code") == "ORDER_INVALID_STATE"

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")

    def test_second_receipt_on_settled_linked_invoice_stays_unapplied(self, client):
        """关联单已结清时，新收款保留为未分摊预收，不改冲其他发票"""
        cid, name = _customer(client, "重复关联收款")
        pid = _service(client, "重复关联收款")
        _sale(client, name, pid, issue_date="2026-05-01")
        newer = _sale(client, name, pid, gross="202.00", tax="2.00",
                      issue_date="2026-06-20", quantity=2, unit_price="100.00")
        _receipt(client, newer, "202.00", "2026-06-21")
        second_receipt = _receipt(client, newer, "101.00", "2026-06-22")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("-101.00")
        assert _sum_aging(data) == ZERO

        todos = client.get("/api/business-todos", params={
            "as_of": AS_OF,
        }, headers=HEADERS).json()["items"]
        assert any(
            task["kind"] == "unreconciled"
            and task["source"]["entity_type"] == "receipt"
            and task["source"]["entity_id"] == second_receipt
            for task in todos
        )

    def test_overpayment_keeps_aging_equal_balance(self, client):
        """超额收款形成预收：账龄合计必须等于余额（允许负数区间）"""
        cid, name = _customer(client, "超额")
        pid = _service(client, "超额")
        sale_id = _sale(client, name, pid)
        _receipt(client, sale_id, "150.00")

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("-49.00")
        assert _sum_aging(data) == Decimal("-49.00")

    @pytest.mark.parametrize("receipt_amount", [
        pytest.param("101.00", id="全额收款-101"),
        pytest.param("40.00", id="部分收款-40"),
    ])
    def test_refund_reopens_invoice(self, client, receipt_amount):
        """红冲收款（退款）后应收全额回到未收状态。

        红冲的是「整笔收款记录」而不是「部分金额」：反向收款金额 = 原收款金额，
        所以无论原来收了多少，红冲后应收都回到发票全额 101。
        「只恢复已冲部分」的说法不成立——这条用例钉的正是整笔回滚语义。
        """
        cid, name = _customer(client, "退款")
        pid = _service(client, "退款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        receipt_id = _receipt(client, sale_id, receipt_amount, "2026-06-15")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")

    def test_sale_return_offsets_invoice(self, client, db):
        """销售退货按退货金额冲减应收；原次稳定键重放不新增退货/凭证/核销。"""
        from errors import ErrorCode
        from services.accounting_periods import get_ledger

        cid, name = _customer(client, "退货")
        pid = _service(client, "退货")
        sale_id = _sale(client, name, pid, gross="202.00", tax="2.00",
                        quantity=2, unit_price="100.00")
        account_id = get_account_id()
        ledger_id = get_ledger(db, account_id).id
        sale = db.query(SaleOrder).filter_by(account_id=account_id, id=sale_id).one()
        original = (sale.id, sale.sale_date_l1, sale.total_price_l1, sale.customer_id)
        original_ar = _receivable_line(db, "sale_order", sale_id)
        assert original[2] == Decimal("202.00")
        assert original_ar is not None and original_ar.debit_l2 == Decimal("202.00")
        original_move_id = original_ar.move_id
        assert db.get(AccountMove, original_move_id).ledger_id == ledger_id
        before = _aging(client, cid)
        assert Decimal(str(before["balance"])) == _sum_aging(before) == Decimal("202.00")

        def snapshot():
            db.expire_all()
            return tuple(tuple(db.execute(model.__table__.select().order_by(*model.__table__.primary_key.columns)).all())
                         for model in (SaleOrder, SaleReturn, SaleReturnItem, Receipt, BankTransaction,
                                       AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance))

        payload = {"return_date": "2026-06-20", "reason": "虚构部分退货",
                   "items": [{"product_id": pid, "quantity": 1}]}
        url = f"/api/sales/{sale_id}/return"
        initial = snapshot()
        # 旧客户端无稳定键必须零写，不能为通过测试而放开请求校验。
        missing = client.post(url, json=payload, headers=HEADERS)
        assert missing.status_code == 422, missing.text
        assert missing.json()["error"]["data"]["field"] == "idempotency_key"
        assert snapshot() == initial
        payload["idempotency_key"] = "settlement-return-" + _tag()
        resp = client.post(url, json=payload, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        first = resp.json()["data"]
        receipt = first["return_receipt"]
        db.expire_all()
        ret = db.query(SaleReturn).filter_by(ledger_id=ledger_id, original_order_id=sale_id).one()
        assert ret.id == receipt["return_id"] and ret.move_id == receipt["move_id"]
        assert ret.customer_id == cid and ret.status == "posted"
        assert ret.total_with_tax_l1 == Decimal("101.00")
        assert ret.return_date_l1.date().isoformat() == "2026-06-20"
        move = db.get(AccountMove, ret.move_id)
        assert move.ledger_id == ledger_id and move.source_type == "sale_return" and move.source_id == ret.id
        ar = _receivable_line(db, "sale_return", ret.id)
        assert ar is not None and ar.move_id == move.id and ar.credit_l2 == Decimal("101.00")
        sale = db.get(SaleOrder, sale_id)
        assert (sale.id, sale.sale_date_l1, sale.total_price_l1, sale.customer_id) == original
        assert db.get(AccountMove, original_move_id).state == "posted"
        assert _receivable_line(db, "sale_order", sale_id).debit_l2 == Decimal("202.00")
        assert not first["idempotent_replay"]
        after_first = snapshot()
        assert len(after_first[3]) == len(initial[3]) and len(after_first[4]) == len(initial[4])
        second = client.post(url, json=payload, headers=HEADERS)
        assert second.status_code in (200, 201), second.text
        assert second.json()["data"]["idempotent_replay"] is True
        assert second.json()["data"]["return_receipt"] == receipt
        assert snapshot() == after_first
        conflict = client.post(url, json={**payload, "reason": "不允许同一稳定键改变事实"}, headers=HEADERS)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == ErrorCode.DUPLICATE_ENTRY.value
        assert snapshot() == after_first

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")

    def test_historical_as_of_keeps_pre_payment_aging(self, client):
        """3/14 应收 101、5/20 全额收款：3/31 的余额和账龄都必须是 101"""
        cid, name = _customer(client, "跨期")
        pid = _service(client, "跨期")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        _receipt(client, sale_id, "101.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-03-31")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        middle = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(middle["balance"])) == Decimal("101.00")
        assert _bucket(middle, "31-60") == Decimal("101.00")
        assert _sum_aging(middle) == Decimal("101.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_backdated_receipt_settles_later_invoice(self, client):
        """6/15 销售、收款业务日期 4/1（历史补录）：6/30 账龄不能一正一负挂着"""
        cid, name = _customer(client, "倒挂收款")
        pid = _service(client, "倒挂收款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, sale_id, "101.00", "2026-04-01")

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO
        assert all(_bucket(current, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == Decimal("-101.00")
        assert _bucket(before_invoice, "0-30") == Decimal("-101.00")
        assert _sum_aging(before_invoice) == Decimal("-101.00")

    def test_receipt_first_then_backfilled_invoice(self, client, db):
        """先录 5/20 收款（关联已取消的临时单），再补录 3/14 销售。

        新口径：收款已关联其他销售单（即使已取消）时不得自动改冲新单，
        只能保留为未分摊预收，等待人工确认归属。
        新规则禁止带有效收款取消，这里直接构造历史遗留状态验证账龄。
        """
        cid, name = _customer(client, "先收后卖")
        pid = _service(client, "先收后卖")

        # 业务接口要求收款必须关联销售单：先建 6/15 销售并撤销，留下 5/20 预收
        temporary = _sale(client, name, pid, issue_date="2026-06-15")
        receipt_id = _receipt(client, temporary, "101.00", "2026-05-20")
        _legacy_cancel_sale(db, temporary, receipt_id)

        _sale(client, name, pid, issue_date="2026-03-14")

        current = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(current["balance"])) == ZERO
        assert _bucket(current, "61-90") == Decimal("101.00")
        assert _bucket(current, "0-30") == Decimal("-101.00")
        assert _sum_aging(current) == ZERO

        before_receipt = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_receipt["balance"])) == Decimal("101.00")
        assert _bucket(before_receipt, "31-60") == Decimal("101.00")
        assert _sum_aging(before_receipt) == Decimal("101.00")

    def test_backdated_receipt_respects_linked_invoice(self, client):
        """倒挂收款必须优先冲关联单，不能按日期先抢老发票"""
        cid, name = _customer(client, "倒挂指定")
        pid = _service(client, "倒挂指定")
        _sale(client, name, pid, issue_date="2026-03-01")
        newer = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, newer, "101.00", "2026-04-01")

        data = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(data["balance"])) == Decimal("101.00")
        assert _bucket(data, "90+") == Decimal("101.00")
        assert _bucket(data, "0-30") == ZERO
        assert _sum_aging(data) == Decimal("101.00")

    def test_backdated_partial_receipt(self, client):
        cid, name = _customer(client, "倒挂部分")
        pid = _service(client, "倒挂部分")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        _receipt(client, sale_id, "40.00", "2026-04-01")

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == Decimal("61.00")
        assert _bucket(current, "0-30") == Decimal("61.00")
        assert _sum_aging(current) == Decimal("61.00")

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == Decimal("-40.00")
        assert _bucket(before_invoice, "0-30") == Decimal("-40.00")
        assert _sum_aging(before_invoice) == Decimal("-40.00")

    def test_backdated_receipt_refund_reopens_later_invoice(self, client):
        cid, name = _customer(client, "倒挂退款")
        pid = _service(client, "倒挂退款")
        sale_id = _sale(client, name, pid, issue_date="2026-06-15")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-04-01")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        before_invoice = _aging(client, cid, as_of="2026-05-01")
        assert Decimal(str(before_invoice["balance"])) == ZERO
        assert _sum_aging(before_invoice) == ZERO

        current = _aging(client, cid, as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == Decimal("101.00")
        assert _bucket(current, "0-30") == Decimal("101.00")
        assert _sum_aging(current) == Decimal("101.00")

    def test_historical_as_of_with_partial_payments(self, client):
        cid, name = _customer(client, "跨期部分")
        pid = _service(client, "跨期部分")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        _receipt(client, sale_id, "40.00", "2026-04-10")
        _receipt(client, sale_id, "61.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-04-05")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")

        middle = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(middle["balance"])) == Decimal("61.00")
        assert _bucket(middle, "31-60") == Decimal("61.00")
        assert _sum_aging(middle) == Decimal("61.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_historical_as_of_with_refund(self, client):
        """红冲收款按原收款日期回溯，历史截止日前后都要与余额一致"""
        cid, name = _customer(client, "跨期退款")
        pid = _service(client, "跨期退款")
        sale_id = _sale(client, name, pid, issue_date="2026-03-14")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-05-20")

        resp = client.post(f"/api/receipts/{receipt_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        before = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(before["balance"])) == Decimal("101.00")
        assert _bucket(before, "31-60") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("101.00")
        assert _bucket(after, "61-90") == Decimal("101.00")
        assert _sum_aging(after) == Decimal("101.00")

    def test_historical_as_of_with_multiple_invoices(self, client):
        cid, name = _customer(client, "跨期多笔")
        pid = _service(client, "跨期多笔")
        older = _sale(client, name, pid, issue_date="2026-03-01")
        _sale(client, name, pid, gross="202.00", tax="2.00", issue_date="2026-04-15",
              quantity=2, unit_price="100.00")
        _receipt(client, older, "150.00", "2026-05-20")

        before = _aging(client, cid, as_of="2026-04-30")
        assert Decimal(str(before["balance"])) == Decimal("303.00")
        assert _bucket(before, "31-60") == Decimal("101.00")
        assert _bucket(before, "0-30") == Decimal("202.00")
        assert _sum_aging(before) == Decimal("303.00")

        after = _aging(client, cid, as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("153.00")
        assert _bucket(after, "31-60") == Decimal("202.00")
        assert _bucket(after, "0-30") == Decimal("-49.00")
        assert _sum_aging(after) == Decimal("153.00")

    def test_payment_does_not_cross_customers(self, client):
        """只核销同一往来对象的未结行，不影响其他客户"""
        cid_a, name_a = _customer(client, "隔离A")
        cid_b, name_b = _customer(client, "隔离B")
        pid = _service(client, "隔离")
        sale_a = _sale(client, name_a, pid)
        _sale(client, name_b, pid, gross="202.00", tax="2.00",
              quantity=2, unit_price="100.00")
        _receipt(client, sale_a, "101.00")

        data_a = _aging(client, cid_a)
        data_b = _aging(client, cid_b)
        assert Decimal(str(data_a["balance"])) == ZERO
        assert Decimal(str(data_b["balance"])) == Decimal("202.00")
        assert _bucket(data_b, "0-30") == Decimal("202.00")


class TestSupplierAging:
    """供应商应付：付款核销后账龄与余额一致（balance 为借-贷，到期为正数）"""

    def test_full_payment_clears_aging(self, client):
        sid, name = _supplier(client, "全额")
        pid = _service(client, "采购全额")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        _payment(client, purchase_id, "101.00", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == ZERO
        assert all(_bucket(data, b) == ZERO for b in ("0-30", "31-60", "61-90", "90+"))

    def test_partial_payment(self, client):
        sid, name = _supplier(client, "部分")
        pid = _service(client, "采购部分")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        _payment(client, purchase_id, "40.00", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-61.00")
        assert _bucket(data, "0-30") == Decimal("61.00")
        assert _sum_aging(data) == Decimal("61.00")

    def test_historical_as_of_keeps_pre_payment_payable(self, client):
        sid, name = _supplier(client, "跨期")
        pid = _service(client, "采购跨期")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-03-14")
        _payment(client, purchase_id, "101.00", "2026-05-20", bank_account_id=bank)

        before = _aging(client, sid, "supplier", as_of="2026-03-31")
        assert Decimal(str(before["balance"])) == Decimal("-101.00")
        assert _bucket(before, "0-30") == Decimal("101.00")
        assert _sum_aging(before) == Decimal("101.00")

        middle = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(middle["balance"])) == Decimal("-101.00")
        assert _bucket(middle, "31-60") == Decimal("101.00")

        after = _aging(client, sid, "supplier", as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == ZERO
        assert _sum_aging(after) == ZERO

    def test_payment_first_then_backfilled_purchase(self, client, db):
        """先录 5/20 付款（关联已取消的临时单），再补录 3/14 采购。

        新口径：付款已关联其他采购单（即使已取消）时不得自动改冲新单，
        只能保留为未分摊预付，等待人工确认归属。
        新规则禁止带有效付款取消，这里直接构造历史遗留状态验证账龄。
        """
        sid, name = _supplier(client, "先付后买")
        pid = _service(client, "采购先付后买")
        bank = _bank_account(client)

        temporary = _purchase(client, name, pid, issue_date="2026-06-15")
        payment_id = _payment(client, temporary, "101.00", "2026-05-20", bank_account_id=bank)
        _legacy_cancel_purchase(db, temporary, payment_id)

        _purchase(client, name, pid, issue_date="2026-03-14")

        current = _aging(client, sid, "supplier", as_of="2026-05-31")
        assert Decimal(str(current["balance"])) == ZERO
        assert _bucket(current, "61-90") == Decimal("101.00")
        assert _bucket(current, "0-30") == Decimal("-101.00")
        assert _sum_aging(current) == ZERO

        before_payment = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(before_payment["balance"])) == Decimal("-101.00")
        assert _bucket(before_payment, "31-60") == Decimal("101.00")
        assert _sum_aging(before_payment) == Decimal("101.00")

    def test_backdated_payment_settles_later_purchase(self, client):
        sid, name = _supplier(client, "倒挂付款")
        pid = _service(client, "采购倒挂付款")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-06-15")
        _payment(client, purchase_id, "101.00", "2026-04-01", bank_account_id=bank)

        current = _aging(client, sid, "supplier", as_of="2026-06-30")
        assert Decimal(str(current["balance"])) == ZERO
        assert _sum_aging(current) == ZERO

        before_purchase = _aging(client, sid, "supplier", as_of="2026-05-01")
        assert Decimal(str(before_purchase["balance"])) == Decimal("101.00")
        assert _bucket(before_purchase, "0-30") == Decimal("-101.00")
        assert _sum_aging(before_purchase) == Decimal("-101.00")

    def test_historical_as_of_with_partial_payable_payment(self, client):
        sid, name = _supplier(client, "跨期部分")
        pid = _service(client, "采购跨期部分")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid, issue_date="2026-03-14")
        _payment(client, purchase_id, "40.00", "2026-04-10", bank_account_id=bank)

        middle = _aging(client, sid, "supplier", as_of="2026-04-30")
        assert Decimal(str(middle["balance"])) == Decimal("-61.00")
        assert _bucket(middle, "31-60") == Decimal("61.00")
        assert _sum_aging(middle) == Decimal("61.00")

        after = _aging(client, sid, "supplier", as_of="2026-05-31")
        assert Decimal(str(after["balance"])) == Decimal("-61.00")
        assert _sum_aging(after) == Decimal("61.00")

    def test_multiple_purchases_fifo_and_priority(self, client):
        sid, name = _supplier(client, "多笔")
        pid = _service(client, "采购多笔")
        bank = _bank_account(client)
        older = _purchase(client, name, pid, issue_date="2026-05-01")
        newer = _purchase(client, name, pid, gross="202.00", tax="2.00",
                          issue_date="2026-06-20", quantity=2)

        # 超额部分属于另一张采购单，必须分别登记，不能挂到已付清单据
        _payment(client, older, "101.00", "2026-06-25", bank_account_id=bank)
        _payment(client, newer, "49.00", "2026-06-25", bank_account_id=bank)

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-153.00")
        assert _bucket(data, "0-30") == Decimal("153.00")
        assert _bucket(data, "31-60") == ZERO

        _payment(client, newer, "153.00", "2026-06-26", bank_account_id=bank)
        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == ZERO
        assert _sum_aging(data) == ZERO

    def test_payment_refund_reopens_payable(self, client):
        sid, name = _supplier(client, "退款")
        pid = _service(client, "采购退款")
        bank = _bank_account(client)
        purchase_id = _purchase(client, name, pid)
        payment_id = _payment(client, purchase_id, "101.00", bank_account_id=bank)

        resp = client.post(f"/api/payments/{payment_id}/reverse", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-101.00")
        assert _bucket(data, "0-30") == Decimal("101.00")

    def test_payment_does_not_cross_suppliers(self, client):
        sid_a, name_a = _supplier(client, "隔离A")
        sid_b, name_b = _supplier(client, "隔离B")
        pid = _service(client, "采购隔离")
        bank = _bank_account(client)
        purchase_a = _purchase(client, name_a, pid)
        _purchase(client, name_b, pid, gross="202.00", tax="2.00",
                  issue_date="2026-06-20", quantity=2)
        _payment(client, purchase_a, "101.00", bank_account_id=bank)

        data_a = _aging(client, sid_a, "supplier")
        data_b = _aging(client, sid_b, "supplier")
        assert Decimal(str(data_a["balance"])) == ZERO
        assert Decimal(str(data_b["balance"])) == Decimal("-202.00")
        assert _bucket(data_b, "0-30") == Decimal("202.00")

    def test_second_payment_on_settled_linked_purchase_is_blocked(self, client):
        """关联采购单已结清时，再付款被累计应付阻断，不产生未分摊预付"""
        sid, name = _supplier(client, "重复关联付款")
        pid = _service(client, "采购重复关联付款")
        bank = _bank_account(client)
        _purchase(client, name, pid, issue_date="2026-05-01")
        newer = _purchase(client, name, pid, issue_date="2026-06-20")
        _payment(client, newer, "101.00", "2026-06-21", bank_account_id=bank)

        second = client.post("/api/payments", json={
            "payment_method": 'company', "withholding_tax_amount": 0,
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": newer,
            "amount": "50.00",
            "payment_date": "2026-06-22T00:00:00",
            "bank_account_id": bank,
            "description": "虚构：已结清后重复付款",
        }, headers=HEADERS)
        assert second.status_code == 422, second.text
        assert PAID_IN_FULL_HINT in second.text, second.text

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _bucket(data, "0-30") == ZERO
        assert _sum_aging(data) == Decimal("101.00")

    def test_payment_for_cancelled_purchase_is_rejected(self, client):
        """已取消采购单不能付款，也不能静默冲抵其他未结应付"""
        sid, name = _supplier(client, "取消单付款")
        pid = _service(client, "采购取消单付款")
        bank = _bank_account(client)
        _purchase(client, name, pid, issue_date="2026-05-01")
        cancelled = _purchase(client, name, pid, issue_date="2026-06-15")
        resp = client.post(f"/api/purchases/{cancelled}/cancel", headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

        resp = client.post("/api/payments", json={
            "payment_method": 'company', "withholding_tax_amount": 0,
            "payment_type": "purchase",
            "related_entity_type": "purchase_order",
            "related_entity_id": cancelled,
            "amount": "101.00",
            "payment_date": "2026-06-20T00:00:00",
            "bank_account_id": bank,
            "description": "虚构：给已取消采购单付款",
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert field(resp.json(), "error", "code") == "ORDER_INVALID_STATE"

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == Decimal("-101.00")
        assert _bucket(data, "31-60") == Decimal("101.00")
        assert _sum_aging(data) == Decimal("101.00")


class TestLinkedDocumentIsolation:
    """新单据不得按 FIFO 抢占其他单据已关联的收付款（2026-10-21 事件回归）"""

    def test_new_sale_does_not_take_receipt_linked_to_older_sale(self, client, db):
        cid, name = _customer(client, "新单不抢旧收款")
        pid = _service(client, "新单不抢旧收款")
        older = _sale(client, name, pid, issue_date="2026-05-01")
        _receipt(client, older, "101.00", "2026-05-02")
        leftover = _receipt(client, older, "101.00", "2026-05-20")
        newer = _sale(client, name, pid, issue_date="2026-06-10")

        db.expire_all()
        leftover_line = _receivable_line(db, "receipt", leftover)
        newer_line = _receivable_line(db, "sale_order", newer)
        assert Decimal(str(leftover_line.amount_residual_l2)) == Decimal("101.00")
        assert Decimal(str(newer_line.amount_residual_l2)) == Decimal("101.00")
        assert db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.debit_move_id == newer_line.id,
            AccountPartialReconcile.credit_move_id == leftover_line.id,
        ).count() == 0

        data = _aging(client, cid)
        assert Decimal(str(data["balance"])) == ZERO
        assert _bucket(data, "0-30") == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("-101.00")
        assert _sum_aging(data) == ZERO

    def test_new_purchase_does_not_take_payment_linked_to_older_purchase(self, client, db):
        sid, name = _supplier(client, "新单不抢旧付款")
        pid = _service(client, "新单不抢旧付款")
        bank = _bank_account(client)
        older = _purchase(client, name, pid, issue_date="2026-05-01")
        settled_payment = _payment(client, older, "101.00", "2026-05-02",
                                   bank_account_id=bank)

        ledger_id = db.query(AccountMove.ledger_id).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == settled_payment,
            AccountMove.is_reversal == False,
        ).scalar()
        historical = Payment(
            account_id=1, payment_type="purchase",
            settled_entity_type="purchase_order", settled_entity_id=older,
            amount_l1=Decimal("101.00"), payment_method="company",
            payment_date_l1=datetime(2026, 5, 20),
            description="虚构历史未结付款",
        withholding_tax_amount_l1=0,
        )
        db.add(historical)
        db.flush()
        JournalEngine(db).post(ledger_id, "payment", {
            "amount": Decimal("101.00"), "date": "2026-05-20",
            "debit_account_code": "2202", "partner_id": sid,
            # 公司付款落到上面建好的出款账户；付款方式与会改账的科目一样是真相源，
            # 缺值不再猜「公司付款」（§2.9）
            "partner_type": "supplier", "bank_account_id": bank,
            "payment_method": "company",
            "source_model": "payment", "source_id": historical.id,
        })
        db.commit()

        newer = _purchase(client, name, pid, issue_date="2026-06-10")

        db.expire_all()
        payment_line = _receivable_line(db, "payment", historical.id)
        newer_line = _receivable_line(db, "purchase_order", newer)
        assert Decimal(str(payment_line.amount_residual_l2)) == Decimal("101.00")
        assert Decimal(str(newer_line.amount_residual_l2)) == Decimal("101.00")
        assert db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.debit_move_id == payment_line.id,
            AccountPartialReconcile.credit_move_id == newer_line.id,
        ).count() == 0

        data = _aging(client, sid, "supplier")
        assert Decimal(str(data["balance"])) == ZERO
        assert _bucket(data, "0-30") == Decimal("101.00")
        assert _bucket(data, "31-60") == Decimal("-101.00")
        assert _sum_aging(data) == ZERO


def _plan_payload(client):
    resp = client.get("/api/finance/receivable-reconciliation/plan", params={
        "as_of": AS_OF,
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _response_entity(resp):
    body = resp.json()
    entity = body.get("entity", body)
    idempotent = body.get("_idempotent", body.get("idempotent"))
    return entity, idempotent


def _confirmation(row, **overrides):
    allocation = row["allocations"][0]
    data = {
        "receipt_id": row["receipt_id"],
        "sale_order_id": allocation["sale_order_id"],
        "amount": allocation["amount"],
        "action": "confirm",
        "confirmed_by": "bigboss",
        "confirmed_at": "2026-10-31T00:00:00Z",
        "evidence": "虚构回归：银行回单与发票金额一致",
    }
    data.update(overrides)
    return data


def _book_snapshot(db):
    return (
        db.query(AccountMove).count(),
        db.query(AccountMoveLine).count(),
        db.query(func.coalesce(func.sum(AccountMoveLine.debit_l2), 0)).scalar(),
        db.query(func.coalesce(func.sum(AccountMoveLine.credit_l2), 0)).scalar(),
        db.query(Receipt).count(),
        db.query(BankTransaction).count(),
    )


def _make_historic_unreconciled(db, receipt_id):
    """新收款会被引擎立即自动核销；测试先撤销核销，构造草稿历史收款状态。"""
    move = db.query(AccountMove).filter_by(
        source_type="receipt", source_id=receipt_id, is_reversal=False,
    ).one()
    ReceivableEngine(db).unreconcile_move(move.ledger_id, move.id)
    db.commit()


class TestReconciliationApplyApi:
    def test_apply_replay_revert_keeps_books_unchanged(self, client, db):
        cid, name = _customer(client, "核销执行")
        pid = _service(client, "核销执行")
        bank = _bank_account(client)
        sale_id = _sale(client, name, pid, issue_date="2026-05-01")
        receipt_id = _receipt(client, sale_id, "101.00", "2026-06-20",
                              bank_account_id=bank)
        _make_historic_unreconciled(db, receipt_id)

        plan = _plan_payload(client)
        row = next(item for item in plan["receipts"]
                   if item["receipt_id"] == receipt_id)
        assert row["allocations"]
        payload = {
            "as_of": AS_OF,
            "plan_hash": plan["plan_hash"],
            "confirmations": [_confirmation(row)],
        }
        before_books = _book_snapshot(db)
        before_records = db.query(AccountPartialReconcile).count()
        before_logs = db.query(OperationLog).count()

        applied = client.post("/api/finance/receivable-reconciliation/apply",
                              json=payload, headers=HEADERS)
        assert applied.status_code in (200, 201), applied.text
        entity, idempotent = _response_entity(applied)
        assert idempotent is False
        data = entity["data"]
        assert data["created_count"] == 1
        record_id = data["created_record_ids"][0]
        assert db.query(AccountPartialReconcile).filter_by(id=record_id).count() == 1
        assert db.query(AccountPartialReconcile).count() == before_records + 1
        assert _book_snapshot(db) == before_books

        log = db.query(OperationLog).filter_by(
            operation="reconcile", entity_type="receipt", entity_id=receipt_id,
        ).order_by(OperationLog.id.desc()).first()
        detail = json.loads(log.detail)
        assert detail["plan_hash"] == plan["plan_hash"]
        assert detail["receipt_line_id"] == row["allocations"][0]["receipt_line_id"]
        assert detail["candidate_line_id"] == row["allocations"][0]["candidate_line_id"]
        assert detail["confirmation"]["confirmed_by"] == "bigboss"
        assert detail["reconcile_record_id"] == record_id

        aging = _aging(client, cid)
        assert Decimal(str(aging["balance"])) == ZERO
        assert _sum_aging(aging) == ZERO

        replay = client.post("/api/finance/receivable-reconciliation/apply",
                             json=payload, headers=HEADERS)
        assert replay.status_code in (200, 201), replay.text
        replay_entity, replay_idempotent = _response_entity(replay)
        assert replay_idempotent is True
        assert replay_entity["data"]["created_count"] == 0
        assert db.query(AccountPartialReconcile).count() == before_records + 1
        assert db.query(OperationLog).count() == before_logs + 1
        assert _book_snapshot(db) == before_books

        forbidden_hash = ("a" if plan["plan_hash"][0] != "a" else "b") + plan["plan_hash"][1:]
        wrong_original = client.post("/api/finance/receivable-reconciliation/revert", json={
            "record_ids": [record_id], "reason": "合成：原次指纹不匹配", "plan_hash": forbidden_hash,
        }, headers=HEADERS)
        assert 400 <= wrong_original.status_code < 500, wrong_original.text
        missing_original = client.post("/api/finance/receivable-reconciliation/revert", json={
            "record_ids": [record_id], "reason": "合成：只给内部编号",
        }, headers=HEADERS)
        assert missing_original.status_code == 422, missing_original.text
        assert db.query(AccountPartialReconcile).filter_by(id=record_id).count() == 1
        assert _book_snapshot(db) == before_books

        reverted = client.post("/api/finance/receivable-reconciliation/revert", json={
            "record_ids": [record_id],
            "reason": "虚构回归：回退核销",
            "plan_hash": plan["plan_hash"],
        }, headers=HEADERS)
        assert reverted.status_code in (200, 201), reverted.text
        revert_entity, _ = _response_entity(reverted)
        assert revert_entity["data"]["reverted_count"] == 1
        assert db.query(AccountPartialReconcile).filter_by(id=record_id).count() == 0
        assert _book_snapshot(db) == before_books
        assert db.query(OperationLog).filter_by(
            operation="unreconcile", entity_type="receipt", entity_id=receipt_id,
        ).count() == 1

        replayed_revert = client.post(
            "/api/finance/receivable-reconciliation/revert", json={
                "record_ids": [record_id],
                "reason": "虚构回归：重复回退",
                "plan_hash": plan["plan_hash"],
            }, headers=HEADERS)
        assert replayed_revert.status_code in (200, 201), replayed_revert.text
        replay_revert_entity, replay_revert_idempotent = _response_entity(replayed_revert)
        assert replay_revert_idempotent is True
        assert replay_revert_entity["data"]["reverted_count"] == 0

        old_plan_replay = client.post("/api/finance/receivable-reconciliation/apply", json=payload, headers=HEADERS)
        assert 400 <= old_plan_replay.status_code < 500, old_plan_replay.text
        assert db.query(AccountPartialReconcile).filter_by(id=record_id).count() == 0
        assert _book_snapshot(db) == before_books


        sale_line = db.query(AccountMoveLine).join(AccountMove).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == sale_id,
            LedgerAccount.code == "1122",
        ).one()
        receipt_line = db.query(AccountMoveLine).join(AccountMove).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(
            AccountMove.source_type == "receipt",
            AccountMove.source_id == receipt_id,
            LedgerAccount.code == "1122",
        ).one()
        assert sale_line.amount_residual_l2 == Decimal("101.00")
        assert receipt_line.amount_residual_l2 == Decimal("101.00")

        restored = _aging(client, cid)
        assert Decimal(str(restored["balance"])) == ZERO
        assert _bucket(restored, "31-60") == Decimal("101.00")
        assert _bucket(restored, "0-30") == Decimal("-101.00")
        assert _sum_aging(restored) == ZERO


class TestReconciliationApplyValidation:
    def test_wrong_hash_and_partial_confirmation_are_rejected(self, client, db):
        cid, name = _customer(client, "核销拒绝")
        pid = _service(client, "核销拒绝")
        bank = _bank_account(client)
        sale_a = _sale(client, name, pid, issue_date="2026-06-01")
        receipt_a = _receipt(client, sale_a, "101.00", "2026-06-05",
                             bank_account_id=bank)
        sale_b = _sale(client, name, pid, issue_date="2026-06-10")
        receipt_b = _receipt(client, sale_b, "101.00", "2026-06-12",
                             bank_account_id=bank)
        _make_historic_unreconciled(db, receipt_a)
        _make_historic_unreconciled(db, receipt_b)

        plan = _plan_payload(client)
        row_a = next(item for item in plan["receipts"]
                     if item["receipt_id"] == receipt_a)
        row_b = next(item for item in plan["receipts"]
                     if item["receipt_id"] == receipt_b)
        confirmations = [_confirmation(row_a), _confirmation(row_b)]

        wrong_hash = client.post("/api/finance/receivable-reconciliation/apply", json={
            "as_of": AS_OF,
            "plan_hash": "0" * 64,
            "confirmations": confirmations,
        }, headers=HEADERS)
        assert wrong_hash.status_code in (409, 422), wrong_hash.text
        assert db.query(AccountPartialReconcile).count() == 0

        partial = client.post("/api/finance/receivable-reconciliation/apply", json={
            "as_of": AS_OF,
            "plan_hash": plan["plan_hash"],
            "confirmations": [_confirmation(row_a)],
        }, headers=HEADERS)
        assert partial.status_code == 422, partial.text
        assert db.query(AccountPartialReconcile).count() == 0


def test_reconciliation_requires_explicit_confirmation_action(client, db):
    cid, name = _customer(client, "逐笔明确确认")
    product = _service(client, "逐笔明确确认")
    bank = _bank_account(client)
    sale = _sale(client, name, product, issue_date="2026-05-01")
    receipt = _receipt(client, sale, "101.00", "2026-06-20", bank_account_id=bank)
    _make_historic_unreconciled(db, receipt)
    plan = _plan_payload(client)
    row = next(item for item in plan["receipts"] if item["receipt_id"] == receipt)
    confirmation = _confirmation(row)
    payload = {"as_of": AS_OF, "plan_hash": plan["plan_hash"]}
    before = (db.query(AccountPartialReconcile).count(), db.query(OperationLog).count(),
              _book_snapshot(db))

    missing = {key: value for key, value in confirmation.items() if key != "action"}
    for invalid in (missing, {**confirmation, "action": None},
                    {**confirmation, "action": ""}, {**confirmation, "action": "typo"}):
        response = client.post("/api/finance/receivable-reconciliation/apply",
                               json={**payload, "confirmations": [invalid]}, headers=HEADERS)
        assert response.status_code == 422, response.text
        db.expire_all()
        assert (db.query(AccountPartialReconcile).count(), db.query(OperationLog).count(),
                _book_snapshot(db)) == before

    valid = client.post("/api/finance/receivable-reconciliation/apply",
                        json={**payload, "confirmations": [confirmation]}, headers=HEADERS)
    assert valid.status_code == 200, valid.text
    entity, replay = _response_entity(valid)
    assert replay is False and entity["data"]["created_count"] == 1
    assert db.query(AccountPartialReconcile).count() == before[0] + 1
    assert _book_snapshot(db) == before[2]

    changed_date = client.post("/api/finance/receivable-reconciliation/apply",
                               json={**payload, "as_of": "2026-07-01",
                                     "confirmations": [confirmation]}, headers=HEADERS)
    assert changed_date.status_code == 422, changed_date.text
    db.expire_all()
    assert db.query(AccountPartialReconcile).count() == before[0] + 1
    assert db.query(OperationLog).count() == before[1] + 1
    assert _book_snapshot(db) == before[2]

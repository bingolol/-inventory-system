"""收付款重复提交幂等回归：同一业务键只落一条记录，不重复生成凭证/流水。"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from helpers import make_headers, field
from factories import api_create_customer, api_create_product, api_create_supplier
from models import BankTransaction, Payment, PersonalAdvance, Receipt
from models_finance import AccountMove
from services.accounting_periods import is_period_closed

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")


def _tag():
    return uuid.uuid4().hex[:8]


def _supplier(client):
    sid, _ = api_create_supplier(client, HEADERS, name=f"幂等供应商-{_tag()}")
    name = client.get(f"/api/suppliers/{sid}", headers=HEADERS).json()["name"]
    return sid, name


def _customer(client):
    cid, _ = api_create_customer(client, HEADERS, name=f"幂等客户-{_tag()}")
    name = client.get(f"/api/customers/{cid}", headers=HEADERS).json()["name"]
    return cid, name


def _service(client, label="幂等服务"):
    pid, _ = api_create_product(client, HEADERS, name=f"{label}-{_tag()}",
                                track_inventory=False)
    return pid


def _purchase(client, supplier_name, product_id, *, gross="101.00", tax="1.00"):
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-IDEM-IN-{_tag()}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": gross, "tax_rate": "0.01", "tax_amount": tax,
        "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "data", "related_order_id")


def _sale(client, customer_name, product_id):
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-IDEM-OUT-{_tag()}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "101.00", "tax_rate": "0.01", "tax_amount": "1.00",
        "counterparty_name": customer_name,
        "seller_name": "本公司", "buyer_name": customer_name,
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return field(resp.json(), "sale_order_id")


def _bank_account(client):
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "幂等银行", "account_number": f"IDEM{_tag()}", "balance": 0,
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    bank_id = resp.json()["id"]
    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": "5000.00",
        "transaction_date": "2026-01-01T00:00:00",
        "description": "幂等测试资金",
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return bank_id


def _payment_payload(purchase_id, amount, bank_id, *, key=None):
    payload = {

        "payment_method": 'company', "withholding_tax_amount": 0,
        "payment_type": "purchase",
        "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id,
        "amount": amount,
        "payment_date": "2026-06-15T00:00:00",
        "bank_account_id": bank_id,
        "description": "虚构幂等付款",
    }
    if key is not None:
        payload["idempotency_key"] = key
    return payload


class TestPaymentIdempotency:
    @pytest.mark.parametrize("key", [
        pytest.param(None, id="自动派生键"),
        pytest.param("PAY-IDEM-SAME", id="显式键"),
    ])
    def test_same_payload_returns_original_without_new_side_effects(self, client, db, key):
        """同载荷重复付款：幂等返回原单，且不新增流水/凭证（两条键派生分支都跑）。"""
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        payload = _payment_payload(purchase_id, "40.00", bank, key=key)

        first = client.post("/api/payments", json=payload, headers=HEADERS)
        second = client.post("/api/payments", json=payload, headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        first_id = field(first.json(), "entity_id")
        second_id = field(second.json(), "entity_id")
        assert first_id == second_id
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记

        payments = db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
            Payment.settled_entity_type == "purchase_order",
        ).all()
        assert len(payments) == 1
        assert db.query(BankTransaction).filter(
            BankTransaction.source_type == "payment",
            BankTransaction.source_id == first_id,
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == first_id,
        ).count() == 1

    def test_explicit_key_with_different_amount_is_rejected(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        first_payload = _payment_payload(purchase_id, "40.00", bank, key="PAY-IDEM-CONFLICT")
        second_payload = _payment_payload(purchase_id, "41.00", bank, key="PAY-IDEM-CONFLICT")

        first = client.post("/api/payments", json=first_payload, headers=HEADERS)
        second = client.post("/api/payments", json=second_payload, headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code == 409, second.text
        assert db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
        ).count() == 1

    def test_different_explicit_keys_allow_two_identical_payments(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)

        first = client.post("/api/payments", json=_payment_payload(
            purchase_id, "40.00", bank, key="PAY-IDEM-A"), headers=HEADERS)
        second = client.post("/api/payments", json=_payment_payload(
            purchase_id, "40.00", bank, key="PAY-IDEM-B"), headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        assert field(first.json(), "entity_id") != field(second.json(), "entity_id")
        assert db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
        ).count() == 2


class TestPaymentReversalIdempotency:
    def test_same_payload_after_reversal_creates_new_active_payment(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        payload = _payment_payload(purchase_id, "40.00", bank)

        first = client.post("/api/payments", json=payload, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        first_id = field(first.json(), "entity_id")
        reversed_resp = client.post(f"/api/payments/{first_id}/reverse", headers=HEADERS)
        assert reversed_resp.status_code in (200, 202), reversed_resp.text

        again = client.post("/api/payments", json=payload, headers=HEADERS)
        assert again.status_code in (200, 201), again.text
        again_id = field(again.json(), "entity_id")
        assert again_id != first_id
        assert db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
            Payment.amount_l1 > 0,
        ).count() == 2


class TestReceiptIdempotency:
    def test_same_receipt_payload_does_not_duplicate_cash_or_voucher(self, client, db):
        cid, customer_name = _customer(client)
        pid = _service(client, "幂等收款服务")
        bank = _bank_account(client)
        sale_id = _sale(client, customer_name, pid)
        payload = {
            "sale_order_id": sale_id,
            "amount": "101.00",
            "receipt_date": "2026-06-20T00:00:00",
            "receipt_method": "company",
            "bank_account_id": bank,
            "description": "虚构幂等收款",
        }

        first = client.post("/api/receipts", json=payload, headers=HEADERS)
        second = client.post("/api/receipts", json=payload, headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        first_id = field(first.json(), "entity_id")
        assert field(second.json(), "entity_id") == first_id
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记

        receipts = db.query(Receipt).filter(
            Receipt.settled_entity_id == sale_id,
            Receipt.settled_entity_type == "sale_order",
        ).all()
        assert len(receipts) == 1
        assert db.query(BankTransaction).filter(
            BankTransaction.source_type == "receipt",
            BankTransaction.source_id == first_id,
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "receipt",
            AccountMove.source_id == first_id,
        ).count() == 1

        aging = client.get(f"/api/finance/receivable/partner/{cid}", params={
            "partner_type": "customer", "as_of_date": "2026-06-30",
        }, headers=HEADERS).json()
        assert Decimal(str(aging["balance"])) == Decimal("0.00")

class TestIdempotencyUnification:
    def test_client_request_id_l1_alias_maps_to_idempotency_key(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        payload = _payment_payload(purchase_id, "40.00", bank)
        payload["client_request_id_l1"] = "legacy-alias-001"

        first = client.post("/api/payments", json=payload, headers=HEADERS)
        second = client.post("/api/payments", json=payload, headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        assert field(second.json(), "entity_id") == field(first.json(), "entity_id")
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记

        row = db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
            Payment.settled_entity_type == "purchase_order",
        ).one()
        assert row.idempotency_key == "client:legacy-alias-001"
        # 别名原值随创建落库进血缘列
        assert row.client_request_id_l1 == "legacy-alias-001"

        # 同键重发只落一笔：付款引发的银行流水与凭证都不出现第二条
        assert db.query(BankTransaction).filter(
            BankTransaction.source_type == "payment",
            BankTransaction.source_id == row.id,
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == row.id,
        ).count() == 1

    def test_client_request_id_l1_unique_index_blocks_duplicate_row(self, db):
        """唯一索引随列改名重建：同账本同 client_request_id_l1 的第二行落库被索引拦下。"""
        base = dict(
            account_id=1,
            payment_type="expense",
            source_type="expense",
            source_id=990001,
            amount_l1=Decimal("10.00"),
            payment_method="company",
            withholding_tax_amount_l1=Decimal("0"),
            payment_date_l1=datetime(2026, 6, 15),
        )
        db.add(Payment(client_request_id_l1="idx-check-001", **base))
        db.add(Payment(client_request_id_l1="idx-check-001", **base))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    def test_conflicting_idempotency_alias_is_rejected(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        payload = _payment_payload(purchase_id, "40.00", bank, key="PAY-ALIAS-A")
        payload["client_request_id_l1"] = "PAY-ALIAS-B"

        response = client.post("/api/payments", json=payload, headers=HEADERS)

        assert response.status_code == 422, response.text
        assert db.query(Payment).filter(
            Payment.settled_entity_id == purchase_id,
        ).count() == 0

    def test_private_advance_replay_does_not_duplicate_linked_advance(self, client, db):
        expense_response = client.post("/api/expenses", json={
            "payment_status": 'unpaid',
            "category": "办公用品", "functional_category": "管理费用",
            "amount": "100.00", "expense_date": "2026-06-15",
            "payment_method": "company", "description": "虚构垫付幂等费用",
        }, headers=HEADERS)
        assert expense_response.status_code in (200, 201), expense_response.text
        payload = {
            "withholding_tax_amount": 0,
            "payment_type": "expense",
            "related_entity_type": "expense",
            "related_entity_id": field(expense_response.json(), "entity_id"),
            "amount": "40.00",
            "payment_method": "private_advance",
            "advancer_name": "虚构垫付人甲",
            "payment_date": "2026-06-15T00:00:00",
            "description": "虚构垫付付款",
            "idempotency_key": "PAY-ADVANCE-IDEM-001",
        }

        first = client.post("/api/payments", json=payload, headers=HEADERS)
        second = client.post("/api/payments", json=payload, headers=HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        first_id = field(first.json(), "entity_id")
        assert field(second.json(), "entity_id") == first_id
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记
        assert field(second.json(), "data", "advancer_name") == "虚构垫付人甲"
        assert (field(second.json(), "data", "personal_advance_id")
                == field(first.json(), "data", "personal_advance_id"))
        advances = db.query(PersonalAdvance).filter(
            PersonalAdvance.settled_entity_type == "payment",
            PersonalAdvance.settled_entity_id == first_id,
        ).all()
        assert len(advances) == 1
        assert advances[0].advancer_name == "虚构垫付人甲"


class TestIdempotentReplayBeatsClosedPeriodGate:
    """已月结期间的同键重试：重放早于闸门，返回首次结果而不是 PERIOD_CLOSED（#344）。

    付款/收款的幂等判定已从 handler 收进重放钩子；在钩子之前，这两族在
    已月结期间的重试会被月结闸门抢答成 PERIOD_CLOSED。
    """

    @pytest.fixture(autouse=True)
    def _reopen_test_periods(self, db):
        from models_finance import AccountPeriod
        yield
        periods = db.query(AccountPeriod).filter(AccountPeriod.name.in_(("2026-06", "2026-07"))).all()
        for period in periods:
            period.state = "open"
        db.commit()

    @staticmethod
    def _close_period(db, month="2026-06"):
        from models_finance import AccountPeriod, Ledger

        ledger = db.query(Ledger).filter(Ledger.code == "test").one()
        if db.query(AccountPeriod).filter(
                AccountPeriod.ledger_id == ledger.id,
                AccountPeriod.name == month).first():
            return
        year, mon = (int(part) for part in month.split("-"))
        end = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
        db.add(AccountPeriod(ledger_id=ledger.id, name=month,
                             date_start=date(year, mon, 1), date_end=end,
                             state="closed"))
        db.commit()

    def test_payment_retry_after_close_replays_first_result(self, client, db):
        sid, supplier_name = _supplier(client)
        pid = _service(client)
        bank = _bank_account(client)
        purchase_id = _purchase(client, supplier_name, pid)
        payload = _payment_payload(purchase_id, "40.00", bank, key="PAY-AFTER-CLOSE")

        first = client.post("/api/payments", json=payload, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        self._close_period(db)
        assert is_period_closed(db, 1, date(2026, 6, 15)) is True

        second = client.post("/api/payments", json=payload, headers=HEADERS)

        assert second.status_code in (200, 201), second.text
        assert field(second.json(), "entity_id") == field(first.json(), "entity_id")
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记
        assert db.query(Payment).filter(
            Payment.idempotency_key == "key:PAY-AFTER-CLOSE").count() == 1,             "重试不得新增付款行（显式键落库带 key: 前缀）"

    def test_receipt_retry_after_close_replays_first_result(self, client, db):
        cid, customer_name = _customer(client)
        pid = _service(client, "幂等收款服务")
        bank = _bank_account(client)
        sale_id = _sale(client, customer_name, pid)
        payload = {
            "sale_order_id": sale_id,
            "amount": "101.00",
            "receipt_date": "2026-07-20T00:00:00",
            "receipt_method": "company",
            "bank_account_id": bank,
            "description": "虚构幂等收款",
        }

        first = client.post("/api/receipts", json=payload, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        self._close_period(db, month="2026-07")
        assert is_period_closed(db, 1, date(2026, 7, 20)) is True

        second = client.post("/api/receipts", json=payload, headers=HEADERS)

        assert second.status_code in (200, 201), second.text
        assert field(second.json(), "entity_id") == field(first.json(), "entity_id")
        # 幂等重放的判据是「同一条记录 + 不新增第二行」，不依赖旧 AI 外壳的 idempotent 标记
        assert db.query(Receipt).filter(
            Receipt.settled_entity_id == sale_id,
            Receipt.settled_entity_type == "sale_order",
        ).count() == 1, "重试不得新增收款行"

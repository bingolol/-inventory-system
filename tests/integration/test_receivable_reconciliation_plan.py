"""收款补核销只读预演：逐笔建议、确认标记与可回退验证。

覆盖：关联单全额/部分/超额、关联单已结清不改冲其他单据、无关联多候选待核、
跨客户隔离、已核销跳过、确认清单、定向撤销核销记录。
"""
import uuid
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from engine_receivable import ReceivableEngine
from models import Account, Customer, Invoice, Receipt, SaleOrder
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, Ledger, LedgerAccount,
)
from services.receivable_reconciliation_plan import (
    ALLOCATION_CONFIRMED,
    ALLOCATION_PROPOSED,
    PLAN_ALREADY_SETTLED,
    PLAN_CONFIRMED,
    PLAN_PENDING_AMBIGUOUS,
    PLAN_PENDING_LINKED_TARGET_NOT_OPEN,
    PLAN_PROPOSED,
    build_audit_entries,
    build_receipt_reconciliation_plan,
)
from services.receivable_status import recalculate_sale_order_status


def _dt(day: date):
    return datetime.combine(day, time.min)


@pytest.fixture
def plan_env(db):
    account = Account(name="预演测试账本", code=f"plan_{uuid.uuid4().hex[:12]}",
                      type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
    db.add(account)
    db.flush()
    ledger = Ledger(name=account.name, type="company", code=account.code,
                    account_uid=account.ledger_uid)
    db.add(ledger)
    db.flush()
    accounts = {}
    for code, name, account_type in (
        ("1122", "应收账款", "asset_receivable"),
        ("2202", "应付账款", "liability_payable"),
        ("6001", "主营业务收入", "income"),
        ("222101", "应交增值税-销项税额", "liability"),
        ("1002", "银行存款", "asset"),
    ):
        row = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                            account_type=account_type, is_leaf=True)
        db.add(row)
        db.flush()
        accounts[code] = row
    db.add_all(Customer(account_id=account.id, name=f"客户{i}") for i in (1, 2))
    db.flush()
    return ledger, accounts, account


def _add_sale(db, env, *, key, day, amount, customer_id=1,
              status="completed", payment_status="unpaid"):
    ledger, accounts, account = env
    customer_name = f"客户{customer_id}"
    customer_id = db.query(Customer.id).filter_by(account_id=account.id, name=customer_name).one()[0]
    sale_order = SaleOrder(
        account_id=account.id, order_no=f"XS-PLAN-{key}",
        customer_id=customer_id, order_type="sale",
        total_price_l1=Decimal(str(amount)), tax_amount_l1=Decimal("1.00"),
        has_invoice_l1=True, payment_status=payment_status, status=status,
        sale_date_l1=_dt(day),
    )
    db.add(sale_order)
    db.flush()
    invoice = Invoice(
        account_id=account.id, invoice_no=f"INV-PLAN-{key}", direction="out",
        invoice_type="ordinary", tax_rate_l1=Decimal("0.01"),
        amount_without_tax_l1=Decimal(str(amount)) - Decimal("1.00"),
        tax_amount_l1=Decimal("1.00"), amount_with_tax_l1=Decimal(str(amount)),
        counterparty_name=f"客户{customer_id}", seller_name="本公司",
        buyer_name=f"客户{customer_id}", issue_date_l1=_dt(day),
        certification_status_l3="n_a", related_order_id=sale_order.id,
        related_order_type="sale_order", is_red_invoice=False,
    change_type_l1='normal',
    review_status_l1='not_required',
    )
    db.add(invoice)
    db.flush()
    move = AccountMove(
        ledger_id=ledger.id, move_type="sale_order", name=f"SALE-{key}",
        date_l1=day, state="draft", source_type="sale_order",
        source_id=sale_order.id, amount_total_l2=Decimal(str(amount)),
    )
    db.add(move)
    db.flush()
    line = AccountMoveLine(
        move_id=move.id, ledger_account_id=accounts["1122"].id,
        debit_l2=Decimal(str(amount)), credit_l2=Decimal("0"),
        partner_id=customer_id, partner_type="customer",
        amount_residual_l2=Decimal(str(amount)),
    )
    db.add(line)
    db.flush()
    move.state = "posted"
    db.flush()
    return sale_order, invoice, move, line


def _add_receipt(db, env, *, key, day, amount, sale_order_id=0,
                 customer_id=1, related_type="sale_order", doc_amount=None,
                 is_reversal=False):
    ledger, accounts, account = env
    customer_id = db.query(Customer.id).filter_by(account_id=account.id, name=f"客户{customer_id}").one()[0]
    receipt = Receipt(
        account_id=account.id, receipt_type="sale",
        settled_entity_type=related_type, settled_entity_id=sale_order_id,
        amount_l1=Decimal(str(doc_amount if doc_amount is not None else amount)),
        receipt_method="company", receipt_date_l1=_dt(day),
    )
    db.add(receipt)
    db.flush()
    move = AccountMove(
        ledger_id=ledger.id, move_type="receipt", name=f"BNK-{key}",
        date_l1=day, state="draft", source_type="receipt",
        source_id=receipt.id, amount_total_l2=Decimal(str(amount)),
        is_reversal=is_reversal,
    )
    db.add(move)
    db.flush()
    line = AccountMoveLine(
        move_id=move.id, ledger_account_id=accounts["1122"].id,
        # 凭证分录行借贷金额恒为非负：红冲凭证用借贷互换表达方向（与
        # reverse_journal 的生产形态一致），负数只出现在单据行金额上
        debit_l2=Decimal("0"), credit_l2=abs(Decimal(str(amount))),
        partner_id=customer_id, partner_type="customer",
        amount_residual_l2=abs(Decimal(str(amount))),
    )
    db.add(line)
    db.flush()
    move.state = "posted"
    db.flush()
    return receipt, move, line


def _plan(db, env, as_of=date(2026, 6, 30), confirmations=None):
    ledger, _accounts, _account = env
    return build_receipt_reconciliation_plan(
        db, ledger.id, as_of=as_of, confirmations=confirmations,
    )


def _one(plan, receipt_id):
    return next(item for item in plan.receipts if item.receipt_id == receipt_id)


class TestReconciliationPlan:
    def test_linked_full_match_proposes_exact_pair(self, db, plan_env):
        _sale, invoice, _move, _line = _add_sale(
            db, plan_env, key="full", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="full", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == PLAN_PROPOSED
        assert item.flags == []
        assert len(item.allocations) == 1
        allocation = item.allocations[0]
        assert allocation.status == ALLOCATION_PROPOSED
        assert allocation.basis == "linked_sale_order"
        assert allocation.confidence == "high"
        assert allocation.amount == Decimal("101.00")
        assert allocation.sale_order_id == _sale.id
        assert allocation.invoice_no == invoice.invoice_no
        assert item.unapplied_amount == Decimal("0.00")
        assert plan.summary[PLAN_PROPOSED] == 1
        assert plan.total_proposed == Decimal("101.00")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_confirmation_manifest_marks_confirmed(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="confirm", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="confirm", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )

        plan = _plan(db, plan_env, confirmations=[{
            "receipt_id": receipt.id, "sale_order_id": _sale.id,
            "amount": "101.00", "action": "confirm",
            "confirmed_by": "bigboss", "confirmed_at": "2026-10-31T00:00:00Z",
            "evidence": "银行回单同客户同金额",
        }])
        item = _one(plan, receipt.id)

        assert item.status == PLAN_CONFIRMED
        assert item.allocations[0].status == ALLOCATION_CONFIRMED
        assert item.allocations[0].confirmation["confirmed_by"] == "bigboss"

    def test_confirmation_without_evidence_is_not_applied(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="no-evidence", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="no-evidence", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )
        plan = _plan(db, plan_env, confirmations=[{
            "receipt_id": receipt.id, "sale_order_id": _sale.id,
            "amount": "101.00", "action": "confirm",
            "confirmed_by": "bigboss", "confirmed_at": "2026-10-31T00:00:00Z",
        }])
        item = _one(plan, receipt.id)
        assert item.status == PLAN_PROPOSED
        assert item.allocations[0].status == ALLOCATION_PROPOSED
        assert "确认缺少依据" in " ".join(item.notes)

    def test_confirmed_plan_builds_audit_entries(self, db, plan_env):
        _sale, _invoice, _move, sale_line = _add_sale(
            db, plan_env, key="audit", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, receipt_line = _add_receipt(
            db, plan_env, key="audit", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )
        plan = _plan(db, plan_env, confirmations=[{
            "receipt_id": receipt.id, "sale_order_id": _sale.id,
            "amount": "101.00", "action": "confirm",
            "confirmed_by": "bigboss", "confirmed_at": "2026-10-31T00:00:00Z",
            "evidence": "银行回单",
        }])

        entries = build_audit_entries(plan)

        assert len(entries) == 1
        entry = entries[0]
        assert entry["operation"] == "reconcile"
        assert entry["entity_type"] == "receipt"
        assert entry["entity_id"] == receipt.id
        assert entry["detail"]["plan_hash"] == plan.plan_hash
        assert entry["detail"]["receipt_line_id"] == receipt_line.id
        assert entry["detail"]["candidate_line_id"] == sale_line.id
        assert entry["detail"]["amount"] == "101.00"
        assert entry["detail"]["confirmation"]["evidence"] == "银行回单"

    def test_confirmation_amount_mismatch_is_not_applied(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="mismatch", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="mismatch", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )

        plan = _plan(db, plan_env, confirmations=[{
            "receipt_id": receipt.id, "sale_order_id": _sale.id,
            "amount": "100.00", "action": "confirm",
            "confirmed_by": "bigboss", "confirmed_at": "2026-10-31T00:00:00Z",
        }])
        item = _one(plan, receipt.id)

        assert item.status == PLAN_PROPOSED
        assert item.allocations[0].status == ALLOCATION_PROPOSED
        assert "确认金额与建议金额不一致" in " ".join(item.notes)

    def test_partial_receipt_marks_invoice_open(self, db, plan_env):
        _sale, _invoice, _move, invoice_line = _add_sale(
            db, plan_env, key="partial", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="partial", day=date(2026, 6, 20), amount="40.00",
            sale_order_id=_sale.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.allocations[0].amount == Decimal("40.00")
        assert "部分核销" in item.allocations[0].flags
        assert invoice_line.amount_residual_l2 == Decimal("101.00")
        assert item.unapplied_amount == Decimal("0.00")

    def test_partial_receipt_linked_order_is_not_flagged_as_settled(self, db, plan_env):
        """#179：部分收款的销售单状态派生为 partial，核销计划不再把它当「已收但应收未结」。

        旧写法收款即写 paid，这里会命中 "销售单标记已收但应收未结" 标记并跳过这张单，
        剩余欠款再也补不回来。
        """
        sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="state179", day=date(2026, 6, 15), amount="2345.67",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="state179", day=date(2026, 6, 20), amount="1000.00",
            sale_order_id=sale.id,
        )
        snap = recalculate_sale_order_status(db, plan_env[2].id, sale.id)
        assert snap["status"] == "partial"
        assert snap["remaining"] == Decimal("1345.67")

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)
        assert item.linked_sale_order_id == sale.id
        assert "销售单标记已收但应收未结" not in item.flags

    def test_overpayment_keeps_unapplied_credit(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="over", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="over", day=date(2026, 6, 20), amount="150.00",
            sale_order_id=_sale.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.allocations[0].amount == Decimal("101.00")
        assert "超额收款" in item.flags
        assert item.unapplied_amount == Decimal("49.00")

    def test_linked_newer_then_leftover_by_business_date(self, db, plan_env):
        older, _invoice, _move, _line = _add_sale(
            db, plan_env, key="fifo-old", day=date(2026, 5, 1), amount="101.00",
        )
        newer, _invoice2, _move2, _line2 = _add_sale(
            db, plan_env, key="fifo-new", day=date(2026, 6, 20), amount="202.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="fifo", day=date(2026, 6, 25), amount="250.00",
            sale_order_id=newer.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert [a.sale_order_id for a in item.allocations] == [newer.id, older.id]
        assert [a.amount for a in item.allocations] == [Decimal("202.00"), Decimal("48.00")]
        assert item.allocations[0].basis == "linked_sale_order"
        assert item.allocations[1].basis == "business_date_fifo"
        assert item.allocations[1].confidence == "low"
        assert item.unapplied_amount == Decimal("0.00")

    def test_unlinked_multiple_candidates_stays_pending(self, db, plan_env):
        _add_sale(db, plan_env, key="amb-a", day=date(2026, 5, 1), amount="101.00")
        _add_sale(db, plan_env, key="amb-b", day=date(2026, 6, 1), amount="101.00")
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="amb", day=date(2026, 6, 20), amount="50.00",
            related_type="other", sale_order_id=0,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == PLAN_PENDING_AMBIGUOUS
        assert item.allocations == []
        assert len(item.candidates) == 2
        assert item.unapplied_amount == Decimal("50.00")

    def test_unlinked_unique_same_amount_matches(self, db, plan_env):
        _add_sale(db, plan_env, key="same-a", day=date(2026, 5, 1), amount="101.00")
        _add_sale(db, plan_env, key="same-b", day=date(2026, 6, 1), amount="202.00")
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="same", day=date(2026, 6, 20), amount="101.00",
            related_type="other", sale_order_id=0,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == PLAN_PROPOSED
        assert len(item.allocations) == 1
        assert item.allocations[0].basis == "same_customer_same_amount"
        assert item.allocations[0].confidence == "medium"
        assert item.allocations[0].amount == Decimal("101.00")

    def test_receipt_before_invoice_is_flagged(self, db, plan_env):
        sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="early", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="early", day=date(2026, 6, 1), amount="101.00",
            sale_order_id=sale.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.allocations[0].date_gap_days == -14
        assert "收款早于发票" in item.allocations[0].flags

    def test_linked_target_not_open_does_not_touch_other_invoice(self, db, plan_env):
        _open, _invoice, _move, open_line = _add_sale(
            db, plan_env, key="open", day=date(2026, 5, 1), amount="101.00",
        )
        settled, _invoice2, _settled_move, settled_line = _add_sale(
            db, plan_env, key="settled", day=date(2026, 6, 1), amount="202.00",
        )
        settled_line.amount_residual_l2 = Decimal("0")
        settled_line.reconciled = True
        db.flush()
        receipt, _rmove, receipt_line = _add_receipt(
            db, plan_env, key="not-open", day=date(2026, 6, 20), amount="50.00",
            sale_order_id=settled.id,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == PLAN_PENDING_LINKED_TARGET_NOT_OPEN
        assert item.allocations == []
        assert item.linked_sale_order_id == settled.id
        assert open_line.amount_residual_l2 == Decimal("101.00")
        assert receipt_line.amount_residual_l2 == Decimal("50.00")

    def test_receipt_does_not_cross_customers(self, db, plan_env):
        _add_sale(db, plan_env, key="other-cust", day=date(2026, 6, 1),
                  amount="101.00", customer_id=2)
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="cust", day=date(2026, 6, 20), amount="101.00",
            customer_id=1, related_type="other", sale_order_id=0,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == "pending_no_candidate"
        assert item.allocations == []
        assert item.candidates == []

    def test_already_reconciled_receipt_is_skipped(self, db, plan_env):
        _sale, _invoice, sale_move, sale_line = _add_sale(
            db, plan_env, key="done", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _receipt_move, receipt_line = _add_receipt(
            db, plan_env, key="done", day=date(2026, 6, 20), amount="101.00",
            sale_order_id=_sale.id,
        )
        ReceivableEngine(db).reconcile(
            sale_move.ledger_id, sale_line.id, receipt_line.id, Decimal("101.00"),
        )
        db.flush()

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == PLAN_ALREADY_SETTLED
        assert item.allocations == []
        assert item.receipt_residual == Decimal("0")

    def test_reversed_receipt_document_is_skipped(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="rev", day=date(2026, 6, 15), amount="101.00",
        )
        receipt, _rmove, _rline = _add_receipt(
            db, plan_env, key="rev", day=date(2026, 6, 20), amount="-101.00",
            sale_order_id=_sale.id, doc_amount="-101.00", is_reversal=True,
        )

        plan = _plan(db, plan_env)
        item = _one(plan, receipt.id)

        assert item.status == "skipped_reversal_document"
        assert item.allocations == []


class TestReconciliationRollback:
    def test_targeted_rollback_restores_only_given_record(self, db, plan_env):
        sale_a, _invoice, _move_a, line_a = _add_sale(
            db, plan_env, key="rb-a", day=date(2026, 6, 1), amount="101.00",
        )
        sale_b, _invoice2, _move_b, line_b = _add_sale(
            db, plan_env, key="rb-b", day=date(2026, 6, 2), amount="202.00",
        )
        receipt_a, _rmove_a, credit_a = _add_receipt(
            db, plan_env, key="rb-a", day=date(2026, 6, 10), amount="101.00",
            sale_order_id=sale_a.id,
        )
        receipt_b, _rmove_b, credit_b = _add_receipt(
            db, plan_env, key="rb-b", day=date(2026, 6, 11), amount="202.00",
            sale_order_id=sale_b.id,
        )
        engine = ReceivableEngine(db)
        engine.reconcile(plan_env[0].id, line_a.id, credit_a.id, Decimal("101.00"))
        engine.reconcile(plan_env[0].id, line_b.id, credit_b.id, Decimal("202.00"))
        db.flush()
        records = db.query(AccountPartialReconcile).order_by(AccountPartialReconcile.id).all()
        assert len(records) == 2

        removed = engine.unreconcile_records(plan_env[0].id, [records[0].id])
        db.flush()

        assert removed == 1
        assert line_a.amount_residual_l2 == Decimal("101.00")
        assert credit_a.amount_residual_l2 == Decimal("101.00")
        assert line_a.reconciled is False
        assert line_b.amount_residual_l2 == Decimal("0")
        assert credit_b.amount_residual_l2 == Decimal("0")
        assert db.query(AccountPartialReconcile).count() == 1

        plan = _plan(db, plan_env)
        assert _one(plan, receipt_a.id).status == PLAN_PROPOSED
        assert _one(plan, receipt_b.id).status == PLAN_ALREADY_SETTLED

    def test_plan_hash_is_stable_and_sensitive_to_amount(self, db, plan_env):
        _sale, _invoice, _move, _line = _add_sale(
            db, plan_env, key="hash", day=date(2026, 6, 15), amount="101.00",
        )
        _add_receipt(db, plan_env, key="hash", day=date(2026, 6, 20),
                     amount="101.00", sale_order_id=_sale.id)

        first = _plan(db, plan_env)
        second = _plan(db, plan_env)

        # 稳定性：同一账态连算两次，hash 必须一致
        assert first.plan_hash == second.plan_hash
        assert first.to_dict()["plan_hash"] == first.plan_hash
        assert first.to_dict()["total_proposed"] == "101.00"

        # 敏感性：金额变了 hash 必须跟着变（函数名里的 sensitive_to_amount）
        _add_receipt(db, plan_env, key="hash2", day=date(2026, 6, 21),
                     amount="50.00", sale_order_id=_sale.id)
        changed = _plan(db, plan_env)
        assert changed.plan_hash != first.plan_hash, (
            "金额变化后 plan_hash 未变，计划对金额不敏感")
        assert changed.to_dict()["total_proposed"] != first.to_dict()["total_proposed"]


def test_missing_action_cannot_confirm_a_proposed_allocation(db, plan_env):
    sale, _invoice, _move, _line = _add_sale(
        db, plan_env, key="missing-action", day=date(2026, 6, 15), amount="101.00")
    receipt, _move, _line = _add_receipt(
        db, plan_env, key="missing-action", day=date(2026, 6, 20),
        amount="101.00", sale_order_id=sale.id)
    plan = _plan(db, plan_env, confirmations=[{
        "receipt_id": receipt.id, "sale_order_id": sale.id, "amount": "101.00",
        "confirmed_by": "bigboss", "confirmed_at": "2026-06-30T00:00:00",
        "evidence": "合成银行回单",
    }])
    item = _one(plan, receipt.id)
    assert item.status == PLAN_PROPOSED
    assert item.allocations[0].status == ALLOCATION_PROPOSED
    assert db.query(AccountPartialReconcile).count() == 0

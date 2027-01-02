"""ReceivableEngine 集成测试"""
import pytest
from datetime import date as date_obj, datetime
from decimal import Decimal
from models import Account, Payment, Receipt
from models_finance import (
    Ledger, LedgerAccount, AccountMove, AccountMoveLine,
    AccountPartialReconcile,
)
from accounting_engine import AccountingError
from engine_journal import JournalEngine
from engine_receivable import ReceivableEngine
from services.receivable_aging import ReceivableAgingReads


import uuid

@pytest.fixture
def engine():
    from sqlalchemy import create_engine
    return create_engine("sqlite:///:memory:")

@pytest.fixture
def db(engine):
    from sqlalchemy.orm import sessionmaker
    from database import Base
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()

@pytest.fixture
def ledger(db):
    suffix = uuid.uuid4().hex[:8]
    l = Ledger(name="测试账本", type="company", code=f"rec_{suffix}")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accounts(db, ledger):
    seed = [
        ("1122", "应收账款", "asset_receivable"),
        ("2202", "应付账款", "liability_payable"),
    ]
    result = {}
    for code, name, acct_type in seed:
        a = LedgerAccount(
            ledger_id=ledger.id, code=code, name=name,
            account_type=acct_type, is_leaf=True,
        )
        db.add(a)
        db.flush()
        result[code] = a
    db.commit()
    return result


def make_move(db, ledger, day):
    """创建指定日期的凭证（仅日期不同）"""
    m = AccountMove(
        ledger_id=ledger.id,
        move_type="test",
        date_l1=date_obj(2026, 6, day),
        state="posted",
    )
    db.add(m)
    db.flush()
    return m


def make_line(db, move, account_id, debit=Decimal("0"), credit=Decimal("0"),
              partner_id=None, partner_type=None):
    """创建分录行（自动设置 amount_residual）"""
    residual = debit or credit
    line = AccountMoveLine(
        move_id=move.id,
        ledger_account_id=account_id,
        debit_l2=debit,
        credit_l2=credit,
        partner_id=partner_id,
        partner_type=partner_type,
        amount_residual_l2=residual,
    )
    db.add(line)
    db.flush()
    return line


class TestReconcile:
    """核销"""

    def test_residual_decreases(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        move = make_move(db, ledger, 15)
        line_a = make_line(db, move, accounts["1122"].id, debit=Decimal("500"),
                          partner_id=1, partner_type="customer")
        line_b = make_line(db, move, accounts["1122"].id, credit=Decimal("300"),
                          partner_id=1, partner_type="customer")

        engine.reconcile(ledger.id, line_a.id, line_b.id, Decimal("300"))
        db.commit()

        db.refresh(line_a)
        db.refresh(line_b)
        assert line_a.amount_residual_l2 == Decimal("200")
        assert line_b.amount_residual_l2 == Decimal("0")

    def test_reconciled_flag(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        move = make_move(db, ledger, 15)
        line_a = make_line(db, move, accounts["1122"].id, debit=Decimal("500"),
                          partner_id=1, partner_type="customer")
        line_b = make_line(db, move, accounts["1122"].id, credit=Decimal("500"),
                          partner_id=1, partner_type="customer")

        engine.reconcile(ledger.id, line_a.id, line_b.id, Decimal("500"))
        db.commit()

        db.refresh(line_a)
        db.refresh(line_b)
        assert line_a.reconciled is True
        assert line_b.reconciled is True

    def test_partial_reconcile_created(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        move = make_move(db, ledger, 15)
        line_a = make_line(db, move, accounts["1122"].id, debit=Decimal("500"),
                          partner_id=1, partner_type="customer")
        line_b = make_line(db, move, accounts["1122"].id, credit=Decimal("300"),
                          partner_id=1, partner_type="customer")

        engine.reconcile(ledger.id, line_a.id, line_b.id, Decimal("300"))

        rec = db.query(AccountPartialReconcile).first()
        assert rec is not None
        assert rec.debit_move_id == line_a.id
        assert rec.credit_move_id == line_b.id
        assert rec.amount_l2 == Decimal("300")
        assert rec.ledger_id == ledger.id

    def test_cross_ledger_blocked(self, db, ledger, accounts):
        """跨账本核销应报错：行真实存在但属于另一个账本。

        原写法把 credit_line_id 传成 99999（不存在的行），
        实际触发的是「行不存在」分支，跨账本分支根本没走到——
        `reconcile` 里两条判断合并成同一条查询，所以断言照样绿。
        这里给对方账本造一条**真实存在**的行，才真的测到租户隔离。
        """
        other = Ledger(name="其他账本", type="company", code="other_rec")
        db.add(other)
        db.commit()

        engine = ReceivableEngine(db)
        move = make_move(db, ledger, 15)
        # line_a 属于 ledger
        line_a = make_line(db, move, accounts["1122"].id, debit=Decimal("100"),
                          partner_id=1, partner_type="customer")

        # 对方账本里真实存在的一行：用它当 credit_line 才是跨账本场景
        other_move = make_move(db, other, 16)
        other_line = make_line(db, other_move, accounts["1122"].id,
                               credit=Decimal("50"),
                               partner_id=1, partner_type="customer")
        db.flush()
        assert other_line.id != 99999

        with pytest.raises(AccountingError) as exc:
            engine.reconcile(other.id, line_a.id, other_line.id, Decimal("50"))
        assert exc.value.code == "LINE_NOT_FOUND"


class TestGetPartnerBalance:
    """客户/供应商余额实时聚合"""

    def test_customer_balance(self, db, ledger, accounts):
        reader = ReceivableAgingReads(db)
        move = make_move(db, ledger, 15)

        make_line(db, move, accounts["1122"].id, debit=Decimal("500"),
                 partner_id=1, partner_type="customer")
        make_line(db, move, accounts["1122"].id, credit=Decimal("200"),
                 partner_id=1, partner_type="customer")

        bal = reader.get_partner_balance(1, "customer", ledger_id=ledger.id)
        assert bal == Decimal("300")

    def test_supplier_balance(self, db, ledger, accounts):
        reader = ReceivableAgingReads(db)
        move = make_move(db, ledger, 15)

        make_line(db, move, accounts["2202"].id, debit=Decimal("100"),
                 partner_id=2, partner_type="supplier")
        make_line(db, move, accounts["2202"].id, credit=Decimal("500"),
                 partner_id=2, partner_type="supplier")

        bal = reader.get_partner_balance(2, "supplier", ledger_id=ledger.id)
        assert bal == Decimal("-400")

    def test_filter_by_account_type(self, db, ledger, accounts):
        reader = ReceivableAgingReads(db)
        move = make_move(db, ledger, 15)

        make_line(db, move, accounts["1122"].id, debit=Decimal("500"),
                 partner_id=1, partner_type="customer")
        make_line(db, move, accounts["2202"].id, debit=Decimal("300"),
                 partner_id=1, partner_type="customer")

        bal = reader.get_partner_balance(1, "customer", account_type="asset_receivable", ledger_id=ledger.id)
        assert bal == Decimal("500")

    def test_as_of_filter(self, db, ledger, accounts):
        reader = ReceivableAgingReads(db)
        move_early = make_move(db, ledger, 1)
        move_late = make_move(db, ledger, 20)

        make_line(db, move_early, accounts["1122"].id, debit=Decimal("500"),
                 partner_id=1, partner_type="customer")
        make_line(db, move_late, accounts["1122"].id, debit=Decimal("300"),
                 partner_id=1, partner_type="customer")

        bal = reader.get_partner_balance(1, "customer", as_of="2026-06-15", ledger_id=ledger.id)
        assert bal == Decimal("500")


class TestAgingReport:
    """账龄分析"""

    def test_basic_buckets(self, db, ledger, accounts):
        """as_of=2026-06-23, thresholds: d30=May24 d60=Apr24 d90=Mar25
        - Jun15 >= May24 → 0-30
        - May15: <May24, >=Apr24 → 31-60
        - Apr1:  <Apr24, >=Mar25 → 61-90
        - Mar1:  <Mar25          → 90+
        """
        reader = ReceivableAgingReads(db)

        dates_amounts = [
            (date_obj(2026, 6, 15), 500),
            (date_obj(2026, 6, 15), 200),   # 合计 700 → 0-30
            (date_obj(2026, 5, 15), 300),    # → 31-60
            (date_obj(2026, 4, 1),  400),    # → 61-90
            (date_obj(2026, 3, 1),  100),    # → 90+
        ]

        for d, amt in dates_amounts:
            m = AccountMove(
                ledger_id=ledger.id, move_type="test",
                date_l1=d, state="posted",
            )
            db.add(m)
            db.flush()
            make_line(db, m, accounts["1122"].id, debit=Decimal(str(amt)),
                     partner_id=1, partner_type="customer")

        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert aging["0-30"] == Decimal("700")
        assert aging["31-60"] == Decimal("300")
        assert aging["61-90"] == Decimal("400")
        assert aging["90+"] == Decimal("100")

    def test_reconciled_lines_excluded(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)

        m1 = AccountMove(
            ledger_id=ledger.id, move_type="test",
            date_l1=date_obj(2026, 6, 15), state="posted",
        )
        db.add(m1)
        db.flush()

        line_200 = make_line(db, m1, accounts["1122"].id, debit=Decimal("200"),
                            partner_id=1, partner_type="customer")
        make_line(db, m1, accounts["1122"].id, debit=Decimal("300"),
                 partner_id=1, partner_type="customer")

        # 核销 200 那条
        m2 = AccountMove(
            ledger_id=ledger.id, move_type="test",
            date_l1=date_obj(2026, 6, 20), state="posted",
        )
        db.add(m2)
        db.flush()
        credit_line = make_line(db, m2, accounts["1122"].id, credit=Decimal("200"),
                               partner_id=1, partner_type="customer")
        engine.reconcile(ledger.id, line_200.id, credit_line.id, Decimal("200"))

        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        # 200 那条已核销,不应计入; 300 未核销应计入
        assert aging["0-30"] == Decimal("300")
        assert aging["31-60"] == Decimal("0")

    def test_all_buckets_present(self, db, ledger, accounts):
        """即使无数据,4个bucket都应返回0"""
        reader = ReceivableAgingReads(db)
        aging = reader.get_aging_report(999, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert aging == {"0-30": Decimal("0"), "31-60": Decimal("0"),
                         "61-90": Decimal("0"), "90+": Decimal("0")}

    def test_unreconciled_credit_offsets_bucket(self, db, ledger, accounts):
        """未核销收款行按负额冲减所在区间，而不是与发票同向相加"""
        reader = ReceivableAgingReads(db)
        m1 = make_move(db, ledger, 10)
        make_line(db, m1, accounts["1122"].id, debit=Decimal("101"),
                 partner_id=1, partner_type="customer")
        m2 = make_move(db, ledger, 12)
        make_line(db, m2, accounts["1122"].id, credit=Decimal("101"),
                 partner_id=1, partner_type="customer")

        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert aging["0-30"] == Decimal("0")
        assert sum(aging.values()) == Decimal("0")
        assert reader.get_partner_balance(1, "customer", ledger_id=ledger.id) == Decimal("0")

    def test_payable_unreconciled_debit_offsets_bucket(self, db, ledger, accounts):
        """应付方向的付款借方行按负额冲减区间"""
        reader = ReceivableAgingReads(db)
        m1 = make_move(db, ledger, 10)
        make_line(db, m1, accounts["2202"].id, credit=Decimal("101"),
                 partner_id=2, partner_type="supplier")
        m2 = make_move(db, ledger, 12)
        make_line(db, m2, accounts["2202"].id, debit=Decimal("40"),
                 partner_id=2, partner_type="supplier")

        aging = reader.get_aging_report(2, "supplier", as_of_date="2026-06-23",
                                        account_type="liability_payable", ledger_id=ledger.id)
        assert aging["0-30"] == Decimal("61")
        assert sum(aging.values()) == Decimal("61")
        assert reader.get_partner_balance(
            2, "supplier", account_type="liability_payable", ledger_id=ledger.id) == Decimal("-61")


class TestAutoReconcile:
    """凭证过账后的应收应付自动核销"""

    def _invoice(self, db, ledger, accounts, day, amount, partner=1):
        move = make_move(db, ledger, day)
        line = make_line(db, move, accounts["1122"].id, debit=Decimal(str(amount)),
                        partner_id=partner, partner_type="customer")
        return move, line

    def _receipt(self, db, ledger, accounts, day, amount, partner=1):
        move = make_move(db, ledger, day)
        line = make_line(db, move, accounts["1122"].id, credit=Decimal(str(amount)),
                        partner_id=partner, partner_type="customer")
        return move, line

    def test_full_receipt_closes_invoice(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        _, invoice_line = self._invoice(db, ledger, accounts, 10, 101)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 12, 101)

        assert engine.auto_reconcile(receipt_move) == 1
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")
        assert invoice_line.reconciled is True
        assert receipt_line.reconciled is True
        rec = db.query(AccountPartialReconcile).one()
        assert rec.debit_move_id == invoice_line.id
        assert rec.credit_move_id == receipt_line.id
        assert rec.amount_l2 == Decimal("101")

    def test_partial_receipt_leaves_residual(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        _, invoice_line = self._invoice(db, ledger, accounts, 10, 101)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 12, 40)

        engine.auto_reconcile(receipt_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("61")
        assert receipt_line.amount_residual_l2 == Decimal("0")
        assert invoice_line.reconciled is False
        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert aging["0-30"] == Decimal("61")

    def test_priority_move_settled_first(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        _, older = self._invoice(db, ledger, accounts, 10, 101)
        newer_move, newer = self._invoice(db, ledger, accounts, 12, 101)
        receipt_move, _ = self._receipt(db, ledger, accounts, 15, 101)

        engine.auto_reconcile(receipt_move, priority_move_ids={newer_move.id})
        db.flush()

        assert newer.amount_residual_l2 == Decimal("0")
        assert older.amount_residual_l2 == Decimal("101")

    def test_does_not_cross_partners(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        _, invoice_line = self._invoice(db, ledger, accounts, 10, 101, partner=1)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 12, 101, partner=2)

        engine.auto_reconcile(receipt_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("101")
        assert receipt_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_unlinked_receipt_matches_future_invoice(self, db, ledger, accounts):
        """无关联时收款侧也按业务日期匹配，不要求发票先入账"""
        engine = ReceivableEngine(db)
        _, invoice_line = self._invoice(db, ledger, accounts, 20, 101)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 10, 101)

        engine.auto_reconcile(receipt_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

    def test_invoice_matches_existing_prepayment(self, db, ledger, accounts):
        """先有收款贷方行时，后过账的发票也能自动核销"""
        engine = ReceivableEngine(db)
        _, receipt_line = self._receipt(db, ledger, accounts, 10, 101)
        invoice_move, invoice_line = self._invoice(db, ledger, accounts, 12, 101)

        engine.auto_reconcile(invoice_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

    def test_overpayment_aging_equals_balance(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        _, invoice_line = self._invoice(db, ledger, accounts, 10, 101)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 12, 150)

        engine.auto_reconcile(receipt_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("49")
        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert sum(aging.values()) == Decimal("-49")
        assert reader.get_partner_balance(1, "customer", ledger_id=ledger.id) == Decimal("-49")

    def test_priority_settles_later_invoice(self, db, ledger, accounts):
        """倒挂收款（收款日早于发票日）可按关联单据优先核销"""
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 10, 101)
        invoice_move, invoice_line = self._invoice(db, ledger, accounts, 20, 101)

        assert engine.auto_reconcile(receipt_move, priority_move_ids={invoice_move.id}) == 1
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

        # 发票日期之前：预收仍以负账龄体现，与余额一致
        before = reader.get_aging_report(1, "customer", as_of_date="2026-06-15", ledger_id=ledger.id)
        assert sum(before.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-06-15", ledger_id=ledger.id) == Decimal("-101")

        after = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")

    def test_unlinked_fifo_uses_business_dates(self, db, ledger, accounts):
        """无关联时按业务日期 FIFO，不按录入顺序；先冲最早欠款再冲下一笔"""
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        _, older = self._invoice(db, ledger, accounts, 10, 101)
        _, future = self._invoice(db, ledger, accounts, 20, 202)
        receipt_move, receipt_line = self._receipt(db, ledger, accounts, 12, 150)

        engine.auto_reconcile(receipt_move)
        db.flush()

        assert older.amount_residual_l2 == Decimal("0")
        assert future.amount_residual_l2 == Decimal("153")
        assert receipt_line.amount_residual_l2 == Decimal("0")
        aging = reader.get_aging_report(1, "customer", as_of_date="2026-06-23", ledger_id=ledger.id)
        assert sum(aging.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-06-23", ledger_id=ledger.id) == Decimal("153")

    def test_receipt_first_then_backfilled_invoice(self, db, ledger, accounts):
        """5/20 先有收款、3/14 后补录销售：无论录入顺序都按业务日期核销"""
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        rcpt_move = make_move_on(db, ledger, date_obj(2026, 5, 20))
        receipt_line = make_line(db, rcpt_move, accounts["1122"].id, credit=Decimal("101"),
                                 partner_id=1, partner_type="customer")
        inv_move = make_move_on(db, ledger, date_obj(2026, 3, 14))
        invoice_line = make_line(db, inv_move, accounts["1122"].id, debit=Decimal("101"),
                                 partner_id=1, partner_type="customer")

        assert engine.auto_reconcile(inv_move) == 1
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

        # 收款尚未发生时的历史账龄仍是销售欠款
        before = reader.get_aging_report(1, "customer", as_of_date="2026-05-01", ledger_id=ledger.id)
        assert before["31-60"] == Decimal("101")
        assert sum(before.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-05-01", ledger_id=ledger.id) == Decimal("101")

        after = reader.get_aging_report(1, "customer", as_of_date="2026-05-31", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")

    def test_does_not_cross_ledgers(self, db, ledger, accounts):
        """同一往来对象 ID 在不同账本之间也不得核销"""
        engine = ReceivableEngine(db)
        other = Ledger(name="其他账本", type="company", code="other_aging_ledger")
        db.add(other)
        db.flush()
        other_ar = LedgerAccount(
            ledger_id=other.id, code="1122", name="应收账款",
            account_type="asset_receivable", is_leaf=True,
        )
        db.add(other_ar)
        db.flush()

        inv_move = make_move(db, ledger, 10)
        invoice_line = make_line(db, inv_move, accounts["1122"].id, debit=Decimal("101"),
                                 partner_id=1, partner_type="customer")
        rcpt_move = make_move(db, other, 12)
        receipt_line = make_line(db, rcpt_move, other_ar.id, credit=Decimal("101"),
                                 partner_id=1, partner_type="customer")

        engine.auto_reconcile(rcpt_move)
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("101")
        assert receipt_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_priority_then_fifo_leftover(self, db, ledger, accounts):
        """关联单优先核销后，剩余款再按业务日期冲抵较早欠款"""
        engine = ReceivableEngine(db)
        _, older = self._invoice(db, ledger, accounts, 10, 101)
        future_move, future = self._invoice(db, ledger, accounts, 20, 101)
        receipt_move, _ = self._receipt(db, ledger, accounts, 12, 150)

        engine.auto_reconcile(receipt_move, priority_move_ids={future_move.id})
        db.flush()

        assert future.amount_residual_l2 == Decimal("0")
        assert older.amount_residual_l2 == Decimal("52")

    def test_supplier_payment_closes_payable(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        m1 = make_move(db, ledger, 10)
        invoice_line = make_line(db, m1, accounts["2202"].id, credit=Decimal("101"),
                                 partner_id=2, partner_type="supplier")
        m2 = make_move(db, ledger, 12)
        payment_line = make_line(db, m2, accounts["2202"].id, debit=Decimal("101"),
                                 partner_id=2, partner_type="supplier")

        assert engine.auto_reconcile(m2) == 1
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("0")
        assert payment_line.amount_residual_l2 == Decimal("0")
        aging = reader.get_aging_report(2, "supplier", as_of_date="2026-06-23",
                                        account_type="liability_payable", ledger_id=ledger.id)
        assert sum(aging.values()) == Decimal("0")

    def test_linked_receipt_without_open_target_does_not_settle_other_invoice(
            self, db, ledger, accounts):
        """关联销售单已结清时，收款不得改冲另一张未结发票"""
        engine = ReceivableEngine(db)
        linked_sale = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-LINKED",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="sale_order", source_id=777,
        )
        db.add(linked_sale)
        db.flush()
        linked_line = make_line(db, linked_sale, accounts["1122"].id,
                                debit=Decimal("202"), partner_id=1,
                                partner_type="customer")
        linked_line.amount_residual_l2 = Decimal("0")
        linked_line.reconciled = True
        other_move = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-OTHER",
            date_l1=date_obj(2026, 6, 2), state="posted",
            source_type="sale_order", source_id=888,
        )
        db.add(other_move)
        db.flush()
        other_line = make_line(db, other_move, accounts["1122"].id,
                               debit=Decimal("101"), partner_id=1,
                               partner_type="customer")
        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=777, amount_l1=Decimal("50"),
            receipt_method="company", receipt_date_l1=datetime(2026, 6, 10),
        )
        db.add(receipt)
        db.flush()
        receipt_move = AccountMove(
            ledger_id=ledger.id, move_type="receipt", name="BNK-LINKED",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="receipt", source_id=receipt.id,
        )
        db.add(receipt_move)
        db.flush()
        receipt_line = make_line(db, receipt_move, accounts["1122"].id,
                                 credit=Decimal("50"), partner_id=1,
                                 partner_type="customer")

        assert engine.auto_reconcile(receipt_move) == 0
        db.flush()

        assert other_line.amount_residual_l2 == Decimal("101")
        assert receipt_line.amount_residual_l2 == Decimal("50")
        assert db.query(AccountPartialReconcile).count() == 0


def make_move_on(db, ledger, move_date):
    """创建指定业务日期的凭证（跨期账龄场景使用）"""
    m = AccountMove(
        ledger_id=ledger.id,
        move_type="test",
        date_l1=move_date,
        state="posted",
    )
    db.add(m)
    db.flush()
    return m


class TestHistoricalAging:
    """截止日账龄必须按当日状态重建，不受之后核销影响"""

    def test_payment_after_as_of_not_applied(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        inv_move = make_move_on(db, ledger, date_obj(2026, 3, 14))
        invoice = make_line(db, inv_move, accounts["1122"].id, debit=Decimal("101"),
                            partner_id=1, partner_type="customer")
        rcpt_move = make_move_on(db, ledger, date_obj(2026, 5, 20))
        receipt = make_line(db, rcpt_move, accounts["1122"].id, credit=Decimal("101"),
                            partner_id=1, partner_type="customer")
        engine.auto_reconcile(rcpt_move)
        db.flush()

        # 截止日早于收款：发票尚未核销
        aging = reader.get_aging_report(1, "customer", as_of_date="2026-03-31", ledger_id=ledger.id)
        assert aging["0-30"] == Decimal("101")
        assert sum(aging.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-03-31", ledger_id=ledger.id) == Decimal("101")

        # 截止日晚于收款：两边核销后为 0
        aging = reader.get_aging_report(1, "customer", as_of_date="2026-05-31", ledger_id=ledger.id)
        assert sum(aging.values()) == Decimal("0")
        assert invoice.amount_residual_l2 == Decimal("0")
        assert receipt.amount_residual_l2 == Decimal("0")

    def test_partial_payments_before_and_after_as_of(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        inv_move = make_move_on(db, ledger, date_obj(2026, 3, 14))
        make_line(db, inv_move, accounts["1122"].id, debit=Decimal("101"),
                  partner_id=1, partner_type="customer")
        pay1 = make_move_on(db, ledger, date_obj(2026, 4, 10))
        make_line(db, pay1, accounts["1122"].id, credit=Decimal("40"),
                  partner_id=1, partner_type="customer")
        engine.auto_reconcile(pay1)
        pay2 = make_move_on(db, ledger, date_obj(2026, 5, 20))
        make_line(db, pay2, accounts["1122"].id, credit=Decimal("61"),
                  partner_id=1, partner_type="customer")
        engine.auto_reconcile(pay2)
        db.flush()

        before = reader.get_aging_report(1, "customer", as_of_date="2026-04-05", ledger_id=ledger.id)
        assert before["0-30"] == Decimal("101")

        middle = reader.get_aging_report(1, "customer", as_of_date="2026-04-30", ledger_id=ledger.id)
        assert middle["31-60"] == Decimal("61")
        assert sum(middle.values()) == Decimal("61")

        after = reader.get_aging_report(1, "customer", as_of_date="2026-05-31", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")

    def test_prepayment_effective_at_invoice_date(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        rcpt_move = make_move_on(db, ledger, date_obj(2026, 3, 1))
        make_line(db, rcpt_move, accounts["1122"].id, credit=Decimal("101"),
                  partner_id=1, partner_type="customer")
        inv_move = make_move_on(db, ledger, date_obj(2026, 4, 1))
        make_line(db, inv_move, accounts["1122"].id, debit=Decimal("101"),
                  partner_id=1, partner_type="customer")
        engine.auto_reconcile(inv_move)
        db.flush()

        # 发票尚未出现时，预收作为负账龄，与当日余额一致
        before = reader.get_aging_report(1, "customer", as_of_date="2026-03-15", ledger_id=ledger.id)
        assert sum(before.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-03-15", ledger_id=ledger.id) == Decimal("-101")

        after = reader.get_aging_report(1, "customer", as_of_date="2026-04-15", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")

    def test_payable_historical_aging(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        reader = ReceivableAgingReads(db)
        inv_move = make_move_on(db, ledger, date_obj(2026, 3, 14))
        make_line(db, inv_move, accounts["2202"].id, credit=Decimal("101"),
                  partner_id=2, partner_type="supplier")
        pay_move = make_move_on(db, ledger, date_obj(2026, 5, 20))
        make_line(db, pay_move, accounts["2202"].id, debit=Decimal("101"),
                  partner_id=2, partner_type="supplier")
        engine.auto_reconcile(pay_move)
        db.flush()

        before = reader.get_aging_report(2, "supplier", as_of_date="2026-03-31",
                                         account_type="liability_payable", ledger_id=ledger.id)
        assert before["0-30"] == Decimal("101")
        assert sum(before.values()) == -reader.get_partner_balance(
            2, "supplier", account_type="liability_payable", as_of="2026-03-31", ledger_id=ledger.id)

        after = reader.get_aging_report(2, "supplier", as_of_date="2026-05-31",
                                        account_type="liability_payable", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")


class TestUnreconcileMove:
    """红冲前撤销核销"""

    def test_restores_residuals_and_removes_records(self, db, ledger, accounts):
        engine = ReceivableEngine(db)
        m1 = make_move(db, ledger, 10)
        invoice_line = make_line(db, m1, accounts["1122"].id, debit=Decimal("101"),
                                 partner_id=1, partner_type="customer")
        m2 = make_move(db, ledger, 12)
        receipt_line = make_line(db, m2, accounts["1122"].id, credit=Decimal("101"),
                                 partner_id=1, partner_type="customer")
        engine.auto_reconcile(m2)
        db.flush()

        assert engine.unreconcile_move(ledger.id, m2.id) == 1
        db.flush()

        assert invoice_line.amount_residual_l2 == Decimal("101")
        assert receipt_line.amount_residual_l2 == Decimal("101")
        assert invoice_line.reconciled is False
        assert receipt_line.reconciled is False
        assert db.query(AccountPartialReconcile).count() == 0


class TestLinkedInvoicePriority:
    """先录收款、后过账同一销售单发票：按关联键优先核销"""

    def test_receipt_then_linked_invoice(self, db, ledger, accounts):
        db.add(Account(id=1, name="测试账本", type="company", code="link_test_account", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city'))
        for code, name, account_type in (
            ("1002", "银行存款", "asset"),
            ("6001", "主营业务收入", "income"),
            ("222101", "应交增值税-销项税额", "liability"),
        ):
            db.add(LedgerAccount(
                ledger_id=ledger.id, code=code, name=name,
                account_type=account_type, is_leaf=True,
            ))
        db.flush()
        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=777, amount_l1=Decimal("101"),
            receipt_method="company", receipt_date_l1=datetime(2026, 5, 20),
        )
        db.add(receipt)
        db.flush()

        journal = JournalEngine(db)
        rcpt_move = journal.post(ledger.id, "receipt", {
            "amount": Decimal("101"),
            "date": date_obj(2026, 5, 20),
            "partner_id": 1,
            "bank_account_id": 10,
            "source_model": "receipt",
            "source_id": receipt.id,
        })
        sale_move = journal.post(ledger.id, "sale_order", {
            "partner_id": 1,
            "total_with_tax": Decimal("101"),
            "total_without_tax": Decimal("100"),
            "tax_amount": Decimal("1"),
            "date": date_obj(2026, 3, 14),
            "items": [],
            "source_model": "sale_order",
            "source_id": 777,
            "account_config": {"taxpayer_type": "general"},
        })
        db.flush()

        receipt_ar = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == rcpt_move.id,
            AccountMoveLine.ledger_account_id == accounts["1122"].id,
        ).one()
        sale_ar = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == sale_move.id,
            AccountMoveLine.ledger_account_id == accounts["1122"].id,
        ).one()
        assert sale_ar.amount_residual_l2 == Decimal("0")
        assert receipt_ar.amount_residual_l2 == Decimal("0")

        reader = ReceivableAgingReads(db)
        before = reader.get_aging_report(1, "customer", as_of_date="2026-05-01", ledger_id=ledger.id)
        assert before["31-60"] == Decimal("101")
        assert sum(before.values()) == reader.get_partner_balance(
            1, "customer", as_of="2026-05-01", ledger_id=ledger.id) == Decimal("101")

        after = reader.get_aging_report(1, "customer", as_of_date="2026-05-31", ledger_id=ledger.id)
        assert sum(after.values()) == Decimal("0")


class TestLinkedDocumentIsolation:
    """新单据只能消费同单关联或未关联的收付款"""

    def _ensure_account(self, db):
        if db.get(Account, 1) is None:
            db.add(Account(id=1, name="测试账本", type="company", code="iso_account", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city'))
            db.flush()

    def _receipt_move(self, db, ledger, accounts, receipt, day, amount, partner=1):
        move = AccountMove(
            ledger_id=ledger.id, move_type="receipt", name=f"BNK-ISO-{receipt.id}",
            date_l1=day, state="posted",
            source_type="receipt", source_id=receipt.id,
        )
        db.add(move)
        db.flush()
        line = make_line(db, move, accounts["1122"].id,
                         credit=Decimal(str(amount)), partner_id=partner,
                         partner_type="customer")
        return move, line

    def _payment_move(self, db, ledger, accounts, payment, day, amount, partner=2):
        move = AccountMove(
            ledger_id=ledger.id, move_type="payment", name=f"BNK-ISO-P-{payment.id}",
            date_l1=day, state="posted",
            source_type="payment", source_id=payment.id,
        )
        db.add(move)
        db.flush()
        line = make_line(db, move, accounts["2202"].id,
                         debit=Decimal(str(amount)), partner_id=partner,
                         partner_type="supplier")
        return move, line

    def test_new_invoice_skips_receipt_linked_to_other_sale(self, db, ledger, accounts):
        """旧销售单已结清后遗留的关联收款，不得被新销售单按 FIFO 占用"""
        self._ensure_account(db)
        settled = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-OLD",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="sale_order", source_id=601,
        )
        db.add(settled)
        db.flush()
        settled_line = make_line(db, settled, accounts["1122"].id,
                                 debit=Decimal("101"), partner_id=1,
                                 partner_type="customer")
        settled_line.amount_residual_l2 = Decimal("0")
        settled_line.reconciled = True

        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=601, amount_l1=Decimal("50"),
            receipt_method="company", receipt_date_l1=datetime(2026, 6, 5),
        )
        db.add(receipt)
        db.flush()
        _receipt_move_obj, receipt_line = self._receipt_move(
            db, ledger, accounts, receipt, date_obj(2026, 6, 5), 50)

        new_move = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-NEW",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="sale_order", source_id=602,
        )
        db.add(new_move)
        db.flush()
        new_line = make_line(db, new_move, accounts["1122"].id,
                             debit=Decimal("101"), partner_id=1,
                             partner_type="customer")

        assert ReceivableEngine(db).auto_reconcile(new_move) == 0
        db.flush()

        assert receipt_line.amount_residual_l2 == Decimal("50")
        assert new_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_new_purchase_skips_payment_linked_to_other_purchase(self, db, ledger, accounts):
        """旧采购单遗留的关联付款，不得被新采购单按 FIFO 占用"""
        self._ensure_account(db)
        settled = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-OLD",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="purchase_order", source_id=701,
        )
        db.add(settled)
        db.flush()
        settled_line = make_line(db, settled, accounts["2202"].id,
                                 credit=Decimal("101"), partner_id=2,
                                 partner_type="supplier")
        settled_line.amount_residual_l2 = Decimal("0")
        settled_line.reconciled = True

        payment = Payment(
            account_id=1, payment_type="purchase",
            settled_entity_type="purchase_order", settled_entity_id=701,
            amount_l1=Decimal("50"), payment_method="company",
            payment_date_l1=datetime(2026, 6, 5),
        withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()
        _payment_move_obj, payment_line = self._payment_move(
            db, ledger, accounts, payment, date_obj(2026, 6, 5), 50)

        new_move = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-NEW",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="purchase_order", source_id=702,
        )
        db.add(new_move)
        db.flush()
        new_line = make_line(db, new_move, accounts["2202"].id,
                             credit=Decimal("101"), partner_id=2,
                             partner_type="supplier")

        assert ReceivableEngine(db).auto_reconcile(new_move) == 0
        db.flush()

        assert payment_line.amount_residual_l2 == Decimal("50")
        assert new_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_same_document_receipt_still_settles(self, db, ledger, accounts):
        """收付款与单据是同一业务单据时仍按显式关联优先核销"""
        self._ensure_account(db)
        sale = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-SAME",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="sale_order", source_id=801,
        )
        db.add(sale)
        db.flush()
        sale_line = make_line(db, sale, accounts["1122"].id,
                              debit=Decimal("101"), partner_id=1,
                              partner_type="customer")

        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=801, amount_l1=Decimal("101"),
            receipt_method="company", receipt_date_l1=datetime(2026, 6, 5),
        )
        db.add(receipt)
        db.flush()
        receipt_move, receipt_line = self._receipt_move(
            db, ledger, accounts, receipt, date_obj(2026, 6, 5), 101)

        assert ReceivableEngine(db).auto_reconcile(receipt_move) == 1
        db.flush()

        assert sale_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

    def test_unlinked_prepayment_still_settles_new_invoice(self, db, ledger, accounts):
        """无其他单据关联的预收仍可被新销售单自动核销"""
        engine = ReceivableEngine(db)
        receipt_move = make_move_on(db, ledger, date_obj(2026, 6, 1))
        receipt_line = make_line(db, receipt_move, accounts["1122"].id,
                                 credit=Decimal("100"), partner_id=1,
                                 partner_type="customer")

        sale = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-PREPAID",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="sale_order", source_id=802,
        )
        db.add(sale)
        db.flush()
        sale_line = make_line(db, sale, accounts["1122"].id,
                              debit=Decimal("100"), partner_id=1,
                              partner_type="customer")

        assert engine.auto_reconcile(sale) == 1
        db.flush()

        assert sale_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("0")

    def test_source_less_move_cannot_take_linked_receipt(self, db, ledger, accounts):
        """无来源余额不得擅自分配已关联单据的收款"""
        self._ensure_account(db)
        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=901, amount_l1=Decimal("50"),
            receipt_method="company", receipt_date_l1=datetime(2026, 6, 1),
        )
        db.add(receipt)
        db.flush()
        _receipt_move_obj, receipt_line = self._receipt_move(
            db, ledger, accounts, receipt, date_obj(2026, 6, 1), 50)

        manual = make_move_on(db, ledger, date_obj(2026, 6, 10))
        manual_line = make_line(db, manual, accounts["1122"].id,
                                debit=Decimal("50"), partner_id=1,
                                partner_type="customer")

        assert ReceivableEngine(db).auto_reconcile(manual) == 0
        db.flush()

        assert receipt_line.amount_residual_l2 == Decimal("50")
        assert manual_line.amount_residual_l2 == Decimal("50")
        assert db.query(AccountPartialReconcile).count() == 0

    def _linked_receipt(self, db, ledger, accounts, sale_order_id, day, amount):
        receipt = Receipt(
            account_id=1, receipt_type="sale", settled_entity_type="sale_order",
            settled_entity_id=sale_order_id, amount_l1=Decimal(str(amount)),
            receipt_method="company", receipt_date_l1=datetime.combine(
                day, datetime.min.time()),
        )
        db.add(receipt)
        db.flush()
        return self._receipt_move(db, ledger, accounts, receipt, day, amount)

    def _linked_payment(self, db, ledger, accounts, related_type, related_id,
                        day, amount):
        payment = Payment(
            account_id=1, payment_type="purchase",
            settled_entity_type=related_type, settled_entity_id=related_id,
            amount_l1=Decimal(str(amount)), payment_method="company",
            payment_date_l1=datetime.combine(day, datetime.min.time()),
        withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()
        return self._payment_move(db, ledger, accounts, payment, day, amount)

    def test_linked_receipt_overpayment_stays_unapplied(self, db, ledger, accounts):
        """关联收款先冲本单，超额部分不再 FIFO 冲其他销售单"""
        self._ensure_account(db)
        first = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-OVER-A",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="sale_order", source_id=611,
        )
        second = AccountMove(
            ledger_id=ledger.id, move_type="sale_order", name="SALE-OVER-B",
            date_l1=date_obj(2026, 6, 2), state="posted",
            source_type="sale_order", source_id=612,
        )
        db.add(first)
        db.add(second)
        db.flush()
        first_line = make_line(db, first, accounts["1122"].id,
                               debit=Decimal("101"), partner_id=1,
                               partner_type="customer")
        second_line = make_line(db, second, accounts["1122"].id,
                                debit=Decimal("101"), partner_id=1,
                                partner_type="customer")

        receipt_move, receipt_line = self._linked_receipt(
            db, ledger, accounts, 611, date_obj(2026, 6, 5), 150)

        assert ReceivableEngine(db).auto_reconcile(receipt_move) == 1
        db.flush()

        assert first_line.amount_residual_l2 == Decimal("0")
        assert receipt_line.amount_residual_l2 == Decimal("49")
        assert second_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 1

    def test_linked_payment_overpayment_stays_unapplied(self, db, ledger, accounts):
        """关联付款先冲本单，超额部分不再 FIFO 冲其他采购单"""
        self._ensure_account(db)
        first = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-OVER-A",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="purchase_order", source_id=711,
        )
        second = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-OVER-B",
            date_l1=date_obj(2026, 6, 2), state="posted",
            source_type="purchase_order", source_id=712,
        )
        db.add(first)
        db.add(second)
        db.flush()
        first_line = make_line(db, first, accounts["2202"].id,
                               credit=Decimal("101"), partner_id=2,
                               partner_type="supplier")
        second_line = make_line(db, second, accounts["2202"].id,
                                credit=Decimal("101"), partner_id=2,
                                partner_type="supplier")

        payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "purchase_order", 711,
            date_obj(2026, 6, 5), 150)

        assert ReceivableEngine(db).auto_reconcile(payment_move) == 1
        db.flush()

        assert first_line.amount_residual_l2 == Decimal("0")
        assert payment_line.amount_residual_l2 == Decimal("49")
        assert second_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 1

    def test_new_purchase_skips_expense_linked_payment(self, db, ledger, accounts):
        """付款明确关联费用单时，新采购单不得占用"""
        self._ensure_account(db)
        expense = AccountMove(
            ledger_id=ledger.id, move_type="expense", name="EXP-OLD",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="expense", source_id=1001,
        )
        db.add(expense)
        db.flush()
        expense_line = make_line(db, expense, accounts["2202"].id,
                                 credit=Decimal("50"), partner_id=2,
                                 partner_type="supplier")
        expense_line.amount_residual_l2 = Decimal("0")
        expense_line.reconciled = True

        _payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "expense", 1001,
            date_obj(2026, 6, 5), 50)

        purchase = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-AFTER-EXP",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="purchase_order", source_id=1002,
        )
        db.add(purchase)
        db.flush()
        purchase_line = make_line(db, purchase, accounts["2202"].id,
                                  credit=Decimal("101"), partner_id=2,
                                  partner_type="supplier")

        assert ReceivableEngine(db).auto_reconcile(purchase) == 0
        db.flush()

        assert payment_line.amount_residual_l2 == Decimal("50")
        assert purchase_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_new_purchase_skips_fixed_asset_linked_payment(self, db, ledger, accounts):
        """付款明确关联固定资产时，新采购单不得占用"""
        self._ensure_account(db)
        _payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "fixed_asset", 2001,
            date_obj(2026, 6, 5), 50)

        purchase = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-AFTER-FA",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="purchase_order", source_id=2002,
        )
        db.add(purchase)
        db.flush()
        purchase_line = make_line(db, purchase, accounts["2202"].id,
                                  credit=Decimal("101"), partner_id=2,
                                  partner_type="supplier")

        assert ReceivableEngine(db).auto_reconcile(purchase) == 0
        db.flush()

        assert payment_line.amount_residual_l2 == Decimal("50")
        assert purchase_line.amount_residual_l2 == Decimal("101")
        assert db.query(AccountPartialReconcile).count() == 0

    def test_fixed_asset_payment_settles_own_asset(self, db, ledger, accounts):
        """付款关联固定资产时仍能核销该资产自身的应付"""
        self._ensure_account(db)
        asset = AccountMove(
            ledger_id=ledger.id, move_type="fixed_asset_purchase", name="FA-OWN",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="fixed_asset_purchase", source_id=2101,
        )
        db.add(asset)
        db.flush()
        asset_line = make_line(db, asset, accounts["2202"].id,
                               credit=Decimal("100"), partner_id=2,
                               partner_type="supplier")

        payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "fixed_asset", 2101,
            date_obj(2026, 6, 5), 100)

        assert ReceivableEngine(db).auto_reconcile(payment_move) == 1
        db.flush()

        assert asset_line.amount_residual_l2 == Decimal("0")
        assert payment_line.amount_residual_l2 == Decimal("0")

    def test_unlinked_payment_still_settles_new_purchase(self, db, ledger, accounts):
        """无其他单据关联的预付仍可被新采购单自动核销"""
        engine = ReceivableEngine(db)
        payment_move = make_move_on(db, ledger, date_obj(2026, 6, 1))
        payment_line = make_line(db, payment_move, accounts["2202"].id,
                                 debit=Decimal("100"), partner_id=2,
                                 partner_type="supplier")

        purchase = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-PREPAID",
            date_l1=date_obj(2026, 6, 10), state="posted",
            source_type="purchase_order", source_id=2102,
        )
        db.add(purchase)
        db.flush()
        purchase_line = make_line(db, purchase, accounts["2202"].id,
                                  credit=Decimal("100"), partner_id=2,
                                  partner_type="supplier")

        assert engine.auto_reconcile(purchase) == 1
        db.flush()

        assert purchase_line.amount_residual_l2 == Decimal("0")
        assert payment_line.amount_residual_l2 == Decimal("0")

    def test_same_purchase_payment_still_settles(self, db, ledger, accounts):
        """付款与采购单是同一业务单据时仍按显式关联优先核销"""
        self._ensure_account(db)
        purchase = AccountMove(
            ledger_id=ledger.id, move_type="purchase_order", name="PUR-SAME",
            date_l1=date_obj(2026, 6, 1), state="posted",
            source_type="purchase_order", source_id=2103,
        )
        db.add(purchase)
        db.flush()
        purchase_line = make_line(db, purchase, accounts["2202"].id,
                                  credit=Decimal("101"), partner_id=2,
                                  partner_type="supplier")

        payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "purchase_order", 2103,
            date_obj(2026, 6, 5), 101)

        assert ReceivableEngine(db).auto_reconcile(payment_move) == 1
        db.flush()

        assert purchase_line.amount_residual_l2 == Decimal("0")
        assert payment_line.amount_residual_l2 == Decimal("0")

    def test_source_less_move_cannot_take_linked_payment(self, db, ledger, accounts):
        """无来源余额不得擅自分配已关联单据的付款"""
        self._ensure_account(db)
        _payment_move, payment_line = self._linked_payment(
            db, ledger, accounts, "purchase_order", 2104,
            date_obj(2026, 6, 1), 50)

        manual = make_move_on(db, ledger, date_obj(2026, 6, 10))
        manual_line = make_line(db, manual, accounts["2202"].id,
                                credit=Decimal("50"), partner_id=2,
                                partner_type="supplier")

        assert ReceivableEngine(db).auto_reconcile(manual) == 0
        db.flush()

        assert payment_line.amount_residual_l2 == Decimal("50")
        assert manual_line.amount_residual_l2 == Decimal("50")
        assert db.query(AccountPartialReconcile).count() == 0

"""不变量测试套件 — 防止 "Truth Source Bypass"（同一凭证借贷用了不同数据源）

这类 bug 的典型表现：
- 采购退货借方应付用原发票单价，贷方库存用移动加权平均成本 → 借贷不平衡
- 反向 StockMove.total_cost 用 avg_cost 而非原入库金额 → 库存账面价值偏离

本测试套件用"先入低价货 → 后入高价货 A → 退货 A"的场景，
强制让 A 的 StockMove.unit_cost 被稀释（≠ 原发票单价），
断言凭证借贷和 StockMove 必须用同一真相源（原发票单价）。

运行：pytest tests/invariants/test_truth_source_invariants.py -v
"""
import uuid
import pytest
from sqlalchemy.orm import sessionmaker

import database
from decimal import Decimal
from datetime import datetime

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from commands.base import dispatch
from commands.orders import CreateInvoice, ReturnOrder
from models import Account, StockMove, Inventory, PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.factories import make_product, make_supplier
from test_support.auth import ensure_test_admin, issue_test_token
from test_support.db_builder import make_temp_file_db
from instance_identity import get_runtime_identity
from ledger_authority import bind_ledger_authority, ledger_authority_scope, require_authorized_ledger
from ledger_identity import ledger_write_scope
from utils import Q2

PURCHASE_DATE = datetime(2026, 6, 10)


@pytest.fixture
def db():
    """Fixture seed and independent readback share one isolated physical DB with real commands."""
    fixture_engine, FixtureSession, cleanup = make_temp_file_db("inv_truth_source_")
    guarded = database._make_engine(str(fixture_engine.url))
    try:
        database.run_schema_migrations(guarded)
        database._enable_wal(guarded)
        with FixtureSession() as fixture:
            fixture.info["truth_source_command_engine"] = guarded
            yield fixture
    finally:
        guarded.dispose()
        cleanup()


def _dispatch_order(cmd, fixture):
    """Use the same secure session and physical observation as the application transport."""
    assert not (fixture.new or fixture.dirty or fixture.deleted)
    fixture.rollback()
    factory = sessionmaker(bind=fixture.info["truth_source_command_engine"],
                           class_=database.SecureSession, autoflush=False,
                           expire_on_commit=False)
    # The test has an actual scoped browser token established by general_account.
    # This reproduces the application transport's scoped write grant; dispatch
    # independently checks the real principal and all transaction constraints.
    permission = database._request_write_perm.set(True)
    try:
        with factory() as actual:
            result = dispatch(cmd, actual)
        fixture.expire_all()
        return result
    finally:
        database._request_write_perm.reset(permission)


@pytest.fixture(scope="function")
def general_account(db, bootstrap_db):
    """使用已初始化的一般纳税人合成账与真实会话，直调正式命令。"""
    account = db.query(Account).filter(Account.id == 1).one()
    assert account.taxpayer_type_l3 == "general"
    user = ensure_test_admin(db, account_id=account.id)
    token = issue_test_token(db, user)
    authority = bind_ledger_authority(
        account.id, account.ledger_uid, get_runtime_identity()["instance_id"], token,
        lifecycle_revision=account.lifecycle_revision,
    )
    with ledger_authority_scope(authority), ledger_write_scope((account.id, account.ledger_uid)):
        verified = require_authorized_ledger(db, account_id=account.id)
        assert verified.ledger_uid == account.ledger_uid and verified.session_kind == "browser"
        yield account


def _get_ledger_account(db, code):
    """按科目代码查 LedgerAccount"""
    return db.query(LedgerAccount).filter(LedgerAccount.code == code).first()


def _get_move_lines_by_source(db, source_type, source_id=None):
    """按 source_model (+ source_id) 查凭证分录行，不传 source_id 则取最新一条"""
    q = db.query(AccountMove).filter(AccountMove.source_type == source_type)
    if source_id is not None:
        q = q.filter(AccountMove.source_id == source_id)
    else:
        q = q.order_by(AccountMove.id.desc())
    moves = q.all()
    lines = []
    for m in moves:
        lines.extend(db.query(AccountMoveLine).filter(AccountMoveLine.move_id == m.id).all())
    return lines


def _line_amount(lines, account_code, ledger_db):
    """取某科目代码的借贷金额"""
    la = _get_ledger_account(ledger_db, account_code)
    if not la:
        return Decimal("0"), Decimal("0")
    matched = [l for l in lines if l.ledger_account_id == la.id]
    debit = sum((l.debit_l2 or Decimal("0")) for l in matched)
    credit = sum((l.credit_l2 or Decimal("0")) for l in matched)
    return debit, credit


def _create_purchase_invoice(db, pid, supplier_id, qty, unit_price, tax_rate):
    """创建进项发票并自动生成采购单，返回 Invoice。

    发票是进项税真相源：unit_price 为不含税单价，金额三段由 qty×unit_price 推导。
    """
    unit_price = Decimal(str(unit_price))
    tax_rate = Decimal(str(tax_rate))
    amount_without_tax = (Decimal(str(qty)) * unit_price).quantize(Q2)
    tax_amount = (amount_without_tax * tax_rate).quantize(Q2)
    amount_with_tax = (amount_without_tax + tax_amount).quantize(Q2)
    return _dispatch_order(CreateInvoice(
        account_id=1, operator="user",
        invoice_no=f"INV-TS-{uuid.uuid4().hex[:8]}",
        direction="in", invoice_type="special",
        tax_rate=tax_rate,
        amount_without_tax=amount_without_tax,
        tax_amount=tax_amount,
        amount_with_tax=amount_with_tax,
        counterparty_name="测试供应商", partner_id=supplier_id,
        seller_name="测试供应商", buyer_name="本公司",
        issue_date=PURCHASE_DATE.strftime("%Y-%m-%d"),
        business_date=PURCHASE_DATE.strftime("%Y-%m-%d"),
        purchase_order_action="auto_create", purpose="resale",
        items=[{"product_id": pid, "quantity": qty,
                "unit_price": str(unit_price), "tax_rate": str(tax_rate)}],
        # GT-D06：进项专票按已认证录入，采购成本保持不含税口径
        certification_status='certified',
        certification_date=PURCHASE_DATE,
        payment_method='company'), db)


def _setup_diluted_stock(db):
    """搭建"均价被稀释"的测试场景（不含税口径）。

    先入低价货 5 件单价 500 → 库存 5 件，不含税均价 500
    再入高价货 A 10 件单价 1000 → A 入库时不含税均价 = (2500+10000)/15 = 833.33
    → A 的 StockMove.unit_cost = 833.33（被稀释），但 A 的原入库不含税单价是 1000

    返回 (product, order_a) — order_a 是被退货的采购单。
    """
    p = make_product(db, account_id=1, purchase_price=Decimal("1000"), sale_price=Decimal("1500"))
    supplier = make_supplier(db, account_id=1, name="测试供应商")
    db.commit()

    # 1. 先入低价货（稀释均价）
    _create_purchase_invoice(db, p.id, supplier.id, 5, Decimal("500"), Decimal("0.13"))

    # 2. 再入高价货 A（A 的 unit_cost 被稀释到 833.33）
    invoice_a = _create_purchase_invoice(db, p.id, supplier.id, 10, Decimal("1000"), Decimal("0.13"))
    order_a = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice_a.related_order_id).first()

    return p, order_a


class Test采购退货借贷同源:
    """不变量：采购退货的借方应付 / 贷方库存 / 贷方税额 必须用同一数据源（原发票单价）

    场景：先入低价 5×500 → 再入高价 A 10×1000（均为不含税口径）
    → A 的 StockMove.unit_cost 被稀释为 833.33（≠ 原入库不含税单价 1000）
    → 退货 A 中 1 件
    → 退货凭证必须用 A 的原发票不含税单价 1000，不能用稀释后的 avg_cost 833.33
    """

    def test_场景验证_A的unit_cost被稀释(self, db, general_account):
        """前置验证：确认 A 的 StockMove.unit_cost 被稀释到 833.33（否则测试场景失效）"""
        p, order_a = _setup_diluted_stock(db)
        move_a = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order",
            StockMove.source_id == order_a.id,
            StockMove.product_id == p.id,
        ).first()
        assert move_a.unit_cost_l2 == Decimal("833.333333"), (
            f"A 的 unit_cost 应被稀释到 833.33，实际 {move_a.unit_cost_l2}。"
            f"若为 1000 说明测试场景失效，无法检测 bug。"
        )

    @pytest.mark.parametrize("code, side, expected, why", [
        pytest.param("1405", "credit", "1000.00",
                     "贷方库存必须用原发票单价；若为 833.33 说明误用了移动加权平均成本",
                     id="cr_1405_inventory"),
        pytest.param("222102", "credit", "130.00",
                     "贷方税额转出 = 原发票单价 × 税率", id="cr_222102_input_vat"),
        pytest.param("2202", "debit", "1130.00",
                     "借方应付 = 原发票价税合计", id="dr_2202_payable"),
    ])
    def test_采购退货三个科目行都取原发票事实(self, db, general_account,
                                             code, side, expected, why):
        """不变量：退货凭证的三个科目行都必须取原发票事实，不得用移动加权平均。

        三行分别对应库存、进项税转出、应付；任一行取错源都会在这里红。
        """
        p, order_a = _setup_diluted_stock(db)

        _dispatch_order(ReturnOrder(order_type="purchase",
            account_id=1, operator="user",
            order_id=order_a.id,
            return_date="2026-06-20",
            idempotency_key=f"truth-source-return-{order_a.id}-{p.id}",
            reason="测试退货",
            items=[{"product_id": p.id, "quantity": 1}],
        ), db)

        lines = _get_move_lines_by_source(db, "purchase_return")
        assert lines, "退货凭证应生成分录"

        debit, credit = _line_amount(lines, code, db)
        actual = credit if side == "credit" else debit
        assert actual == Decimal(expected), f"{code} {side}: {why}（实际 {actual}）"

    def test_采购退货借贷平衡且三方同源(self, db, general_account):
        """综合不变量：Dr 2202 == Cr 1405 + Cr 222102，且都基于原发票单价"""
        p, order_a = _setup_diluted_stock(db)

        _dispatch_order(ReturnOrder(order_type="purchase",
            account_id=1, operator="user",
            order_id=order_a.id,
            return_date="2026-06-20",
            idempotency_key=f"truth-source-return-{order_a.id}-{p.id}",
            reason="测试退货",
            items=[{"product_id": p.id, "quantity": 1}],
        ), db)

        lines = _get_move_lines_by_source(db, "purchase_return")
        debit_2202, _ = _line_amount(lines, "2202", db)
        _, credit_1405 = _line_amount(lines, "1405", db)
        _, credit_222102 = _line_amount(lines, "222102", db)

        # 借贷平衡
        assert debit_2202 == credit_1405 + credit_222102, (
            f"借贷不平衡：Dr 2202={debit_2202}, Cr 1405={credit_1405} + Cr 222102={credit_222102}"
        )
        # 三方同源：都基于原发票单价 1000
        assert debit_2202 == Decimal("1130.00")
        assert credit_1405 == Decimal("1000.00")
        assert credit_222102 == Decimal("130.00")


class Test反向StockMove同源:
    """不变量：反向 StockMove.total_cost 必须按原入库 total_cost 比例分摊

    场景：先入低价 5×500 → 再入高价 A 10×1000（均为不含税口径）
    → A 的 StockMove.total_cost = 10000（原入库不含税金额），unit_cost = 833.33（稀释后）
    → 退货 A 中 1 件
    → 反向 StockMove.total_cost 必须是 1000（=10000/10×1），不是 833.33
    """

    def test_反向StockMove总成本等于原入库按比例分摊(self, db, general_account):
        p, order_a = _setup_diluted_stock(db)

        _dispatch_order(ReturnOrder(order_type="purchase",
            account_id=1, operator="user",
            order_id=order_a.id,
            return_date="2026-06-20",
            idempotency_key=f"truth-source-return-{order_a.id}-{p.id}",
            reason="测试退货",
            items=[{"product_id": p.id, "quantity": 1}],
        ), db)

        rev_move = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.product_id == p.id,
        ).first()
        assert rev_move, "应生成反向 StockMove"

        # 反向 total_cost = 原入库不含税单价 × 退货数量 = 1000
        assert rev_move.total_cost_l2 == Decimal("1000.00"), (
            f"反向 StockMove.total_cost 必须按原入库金额比例分摊："
            f"期望 1000.00，实际 {rev_move.total_cost_l2}。"
            f"若为 833.33 说明误用了 avg_cost"
        )

    def test_库存账面价值等于StockMove求和(self, db, general_account):
        """不变量：Inventory.total_value == sum(方向 × StockMove.total_cost)

        如果反向 StockMove 用错成本源，两者会偏离。
        """
        p, order_a = _setup_diluted_stock(db)

        _dispatch_order(ReturnOrder(order_type="purchase",
            account_id=1, operator="user",
            order_id=order_a.id,
            return_date="2026-06-20",
            idempotency_key=f"truth-source-return-{order_a.id}-{p.id}",
            reason="测试退货",
            items=[{"product_id": p.id, "quantity": 1}],
        ), db)

        inv = db.query(Inventory).filter(Inventory.product_id == p.id).first()
        moves = db.query(StockMove).filter(StockMove.product_id == p.id).all()

        def _signed_total_cost(move):
            # NULL 成本不许默认抹平成 0：缺值直接红，否则「成本丢失」会被这条求和吞掉
            assert move.total_cost_l2 is not None, (
                f"StockMove id={move.id} total_cost_l2 为空，库存求和拒绝默认抹平")
            cost = Decimal(str(move.total_cost_l2))
            # 求和时考虑方向：quantity>0 入库加，quantity<0 出库/退货减
            return cost if Decimal(str(move.quantity_l1)) > 0 else -cost

        sum_total_cost = sum((_signed_total_cost(m) for m in moves), Decimal("0"))

        assert inv.total_value_l4 == sum_total_cost, (
            f"库存账面价值 {inv.total_value_l4} ≠ StockMove 求和 {sum_total_cost}。"
            f"差异说明反向冲销用了错误成本源。"
        )

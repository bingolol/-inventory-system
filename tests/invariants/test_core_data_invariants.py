"""不变量测试套件 — 核心数据不变量（#154）

覆盖 `docs/架构/单一真相源原则.md` §4.2 数据审核检查项里最硬的两条，
把"人工审核清单"变成数据层门禁：任何模块口径分叉都会在数据层变红。

1. COGS 一致：利润表 `cost_of_goods_sold` == 销售家族 StockMove 求和
   （出库计正、红冲/整单取消冲回计负）。跨 3 个期间、跨纳税人身份段，
   含采购退货与销售红冲。
2. 三段平衡全量遍历：临时账本里每张发票（票头+票面行）、每条采购单行、
   每张订单头行合计都满足 不含税 + 税额 == 价税合计，逐分相等无容差。

COGS 右值口径（#154 拍板 2026-11-01）：§4.2 字面只写 `source_type='sale_order'`，
漏了销售红冲家族。实测红冲场景报表按相反分录冲减成本（正确），字面求和偏大，
差额恰为那条 `sale_order_reversal` 流水；因此本套件右值取销售家族。

每条不变量都配"故意改坏数据后必须变红"的破坏自检，防止永真断言。

运行：pytest tests/invariants/test_core_data_invariants.py -v
"""
import uuid
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

import pytest
from sqlalchemy import text

from test_support import command_session as command_fixtures

db = command_fixtures.command_session


@pytest.fixture(autouse=True)
def authorized_account(db, bootstrap_db):
    with command_fixtures.signed_in(db, 1):
        yield

from commands.base import dispatch
from commands.month_end import MonthEndClose
from commands.orders import CreateInvoice, ReturnOrder, ReverseInvoice
from services.report_statements import read_income_statement
from errors import BusinessError
from factories import make_product
from models import Account, Customer, Invoice, InvoiceItem, PurchaseItem, PurchaseOrder, SaleOrder, StockMove, Supplier
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.taxpayer_history import record_type_change
from utils import Q2
from utils.price import line_amount_from

ACCOUNT_ID = 1
# 销售家族：正向出库 + 红冲/整单取消的反向冲回
_SALE_FAMILY = ("sale_order", "sale_order_reversal")
# 期间窗口，与报表 start/end 口径一致（含首尾日整天）
_PERIODS = {
    "2026-01": (datetime(2026, 1, 1), datetime(2026, 1, 31, 23, 59, 59)),
    "2026-02": (datetime(2026, 2, 1), datetime(2026, 2, 28, 23, 59, 59)),
    "2026-03": (datetime(2026, 3, 1), datetime(2026, 3, 31, 23, 59, 59)),
    "全期": (datetime(2026, 1, 1), datetime(2026, 3, 31, 23, 59, 59)),
}


def _d(v):
    return Decimal(str(v if v is not None else 0))


def _half_up(value):
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _sale_cogs(move):
    """销售家族流水折算为已销售成本：出库=正向成本，红冲/取消=冲回。

    total_cost 的符号在两类冲回里并不一致（采购红冲存正、销售红冲存负），
    一律取绝对值后按数量方向定号，与 AS-03 的库存求和同源。
    """
    cost = abs(_d(move.total_cost_l2))
    return cost if _d(move.quantity_l1) < 0 else -cost


def _cogs_from_stock_moves(db, start, end):
    moves = db.query(StockMove).filter(
        StockMove.account_id == ACCOUNT_ID,
        StockMove.source_type.in_(_SALE_FAMILY),
    ).all()
    return sum(
        (_sale_cogs(m) for m in moves if m.move_date_l1 and start <= m.move_date_l1 <= end),
        Decimal("0"),
    ).quantize(Q2)


def _report_cogs(db, start, end):
    report = read_income_statement(
        db, ACCOUNT_ID, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    return _d(report["cost_of_goods_sold"])


def _cogs_violations(db):
    """逐期比对利润表 COGS 与销售家族 StockMove 求和，返回不一致清单。"""
    violations = []
    for label, (start, end) in _PERIODS.items():
        actual = _report_cogs(db, start, end)
        expected = _cogs_from_stock_moves(db, start, end)
        if actual != expected:
            violations.append(
                f"期间 {label}: 利润表 cost_of_goods_sold={actual} ≠ "
                f"Σ(销售家族 StockMove.total_cost 按方向)={expected}，差 {actual - expected}")
    return violations


def _balance_violations(db):
    """全量遍历三段平衡，返回 (违规清单, 已检查行数)。

    行数用于证明遍历非空，防止在空库上永真通过。
    """
    problems = []
    checked = 0

    def _check(where, net, tax, gross):
        nonlocal checked
        checked += 1
        if _d(net) + _d(tax) != _d(gross):
            problems.append(
                f"{where}: 不含税 {_d(net)} + 税额 {_d(tax)} = "
                f"{_d(net) + _d(tax)} ≠ 价税合计 {_d(gross)}")

    def _check_totals(where, lines, header_net, header_tax, header_gross):
        nonlocal checked
        checked += 1
        totals = (
            sum((_d(li.total_price_l1) for li in lines), Decimal("0")),
            sum((_d(li.tax_amount_l1) for li in lines), Decimal("0")),
            sum((_d(li.amount_with_tax_l1) for li in lines), Decimal("0")),
        )
        if totals != (_d(header_net), _d(header_tax), _d(header_gross)):
            problems.append(
                f"{where} 行合计≠单头: 行 {totals} 单头 "
                f"({_d(header_net)}, {_d(header_tax)}, {_d(header_gross)})")

    for inv in db.query(Invoice).filter(Invoice.account_id == ACCOUNT_ID).all():
        _check(f"发票 {inv.invoice_no} 票头", inv.amount_without_tax_l1,
               inv.tax_amount_l1, inv.amount_with_tax_l1)
        for line in inv.items:
            if line.tax_amount_l1 is None or line.amount_with_tax_l1 is None:
                problems.append(
                    f"发票 {inv.invoice_no} 行 id={line.id}: 行税额/行含税为空，三段无法核对")
                continue
            _check(f"发票 {inv.invoice_no} 行 id={line.id}",
                   line.total_price_l1, line.tax_amount_l1, line.amount_with_tax_l1)
        _check_totals(f"发票 {inv.invoice_no}", inv.items,
                      inv.amount_without_tax_l1, inv.tax_amount_l1, inv.amount_with_tax_l1)

    for order in db.query(PurchaseOrder).filter(
            PurchaseOrder.account_id == ACCOUNT_ID).all():
        for line in order.items:
            _check(f"采购单 #{order.id} 行 id={line.id}",
                   line.total_price_l1, line.tax_amount_l1, line.amount_with_tax_l1)
        _check_totals(f"采购单 #{order.id}", order.items,
                      _d(order.total_price_l1) - _d(order.tax_amount_l1),
                      order.tax_amount_l1, order.total_price_l1)

    # SaleItem 只有不含税小计，没有行税额/行含税字段，按头行合计核对
    for order in db.query(SaleOrder).filter(SaleOrder.account_id == ACCOUNT_ID).all():
        checked += 1
        line_net = sum((_d(li.total_price_l1) for li in order.items), Decimal("0"))
        header_net = _d(order.total_price_l1) - _d(order.tax_amount_l1)
        if line_net != header_net:
            problems.append(
                f"销售单 #{order.id} 行净额合计 {line_net} ≠ 单头不含税 {header_net}")

    return problems, checked


def _invoice(db, direction, lines, rate, issue_date, invoice_type, header=None):
    """走正式开票接口建票并自动生成关联单据。

    lines: [(product_id, quantity, unit_price)]；多行票每行须给税额与含税
           [(product_id, quantity, unit_price, line_tax, line_gross)]
    header: (不含税, 税额, 价税合计)，省略时按 Σ行不含税 × 税率 half-up 推导。
    """
    if header is None:
        net = sum((line_amount_from(ln[1], ln[2]) for ln in lines), Decimal("0")).quantize(Q2)
        tax = _half_up(net * _d(rate))
        header = (net, tax, net + tax)
    items = []
    for ln in lines:
        item = {"product_id": ln[0], "quantity": ln[1],
                "unit_price": str(ln[2]), "tax_rate": str(rate)}
        if len(ln) == 5:
            item["tax_amount"] = str(ln[3])
            item["amount_with_tax"] = str(ln[4])
        items.append(item)
    invoice = dispatch(CreateInvoice(
        account_id=ACCOUNT_ID, operator="user",
        invoice_no=f"INV-CI-{uuid.uuid4().hex[:8]}",
        direction=direction, invoice_type=invoice_type, tax_rate=_d(rate),
        amount_without_tax=header[0], tax_amount=header[1], amount_with_tax=header[2],
        counterparty_name="测试供应商" if direction == "in" else "测试客户",
        seller_name="测试供应商" if direction == "in" else "本公司",
        buyer_name="本公司" if direction == "in" else "测试客户",
        issue_date=issue_date, business_date=issue_date,
        purpose="resale" if direction == "in" else None,
        purchase_order_action="auto_create" if direction == "in" else None,
        sale_order_action="auto_create" if direction == "out" else None,
        items=items,
        # GT-D06：进项专票按已认证录入（本文件验证含税成本口径，不验证认证流程）
        certification_status='certified' if direction == "in" and invoice_type == "special" else 'n_a',
        certification_date=(date.fromisoformat(issue_date) if isinstance(issue_date, str) else issue_date)
        if direction == "in" and invoice_type == "special" else None,
        payment_method='company'), db)
    db.commit()
    return invoice


def _switch_identity(db, new_type, effective):
    account = db.query(Account).filter(Account.id == ACCOUNT_ID).one()
    record_type_change(db, account, new_type, effective_date=effective,
                       basis="不变量测试身份切换")
    db.commit()


def _close(db, period):
    dispatch(MonthEndClose(account_id=ACCOUNT_ID, operator="user", period=period, require_confirm=True), db)
    db.commit()


def _build_book(db):
    """跨期 + 跨身份段 + 退货 + 红冲 + 半分界/尾差的造数链路。

    2026-01 一般纳税人 13%：采购 100 件 → 销售 20 件 → 月结
    2026-02 小规模 1%（2-01 生效，采购含税全额入成本）：采购 50 件 +
      半分界/尾差三张小额采购票 → 销售 10 件 → 月结
    2026-03 一般纳税人 13%（3-01 切回）：采购 20 件 → 销售 15 件 →
      销售红冲 5 件 → 跨期采购退货 10 件（原单在 1 月）→ 月结
    """
    p1 = make_product(db, account_id=ACCOUNT_ID, purchase_price=Decimal("100"),
                      sale_price=Decimal("200"))
    p2 = make_product(db, account_id=ACCOUNT_ID, purchase_price=Decimal("10"),
                      sale_price=Decimal("20"))
    p3 = make_product(db, account_id=ACCOUNT_ID, purchase_price=Decimal("10"),
                      sale_price=Decimal("20"))
    # 供应商主数据与发票对方名称一致：月结放行核对按供应商核对分户应付余额，
    # 无供应商主数据时采购单无供应商归属、总账应付分户挂在 #0 上会被判为未解释差异。
    db.add(Supplier(account_id=ACCOUNT_ID, name="测试供应商"))
    db.add(Customer(account_id=ACCOUNT_ID, name="测试客户"))
    db.commit()

    # ── 2026-01 一般纳税人 ──
    purchase_jan = _invoice(db, "in", [(p1.id, 100, "100.00")],
                            "0.13", "2026-01-05", "special")
    _invoice(db, "out", [(p1.id, 20, "200.00")], "0.13", "2026-01-15", "special")
    _close(db, "2026-01")

    # ── 2026-02 小规模 1%：进项不可抵扣，含税全额进成本 ──
    _switch_identity(db, "small_scale", date(2026, 2, 1))
    _invoice(db, "in", [(p1.id, 50, "100.00")], "0.01", "2026-02-10", "ordinary")
    # 半分界：12.50 × 1% = 0.125 → 0.13
    _invoice(db, "in", [(p2.id, 1, "12.50")], "0.01", "2026-02-11", "ordinary")
    # 半分界：行净额 3 × 0.335 = 1.005 → 1.01（系统侧 line_amount_from 舍入）
    _invoice(db, "in", [(p2.id, 3, "0.335")], "0.01", "2026-02-12", "ordinary",
             header=(Decimal("1.01"), Decimal("0.01"), Decimal("1.02")))
    # 整尾差：两行各自 half-up 得 1.01 + 0.13 = 1.14，整票税额 1.13，尾差归尾行
    _invoice(db, "in", [(p2.id, 1, "100.50", Decimal("1.01"), Decimal("101.51")),
                        (p3.id, 1, "12.50", Decimal("0.12"), Decimal("12.62"))],
             "0.01", "2026-02-13", "ordinary",
             header=(Decimal("113.00"), Decimal("1.13"), Decimal("114.13")))
    _invoice(db, "out", [(p1.id, 10, "200.00")], "0.01", "2026-02-20", "ordinary")
    _close(db, "2026-02")

    # ── 2026-03 切回一般纳税人 ──
    _switch_identity(db, "general", date(2026, 3, 1))
    _invoice(db, "in", [(p1.id, 20, "120.00")], "0.13", "2026-03-05", "special")
    sale_mar = _invoice(db, "out", [(p1.id, 15, "220.00")],
                        "0.13", "2026-03-10", "special")

    # 销售红冲：对 3 月销售票开 5 件红字票并入账
    original = db.query(Invoice).filter(Invoice.id == sale_mar.id).one()
    blue_line = sorted(original.items, key=lambda li: li.id)[0]
    red = dispatch(CreateInvoice(
        account_id=ACCOUNT_ID, operator="user",
        invoice_no=f"INV-CI-RED-{uuid.uuid4().hex[:8]}",
        direction="out", invoice_type="special", tax_rate=None,
        amount_without_tax=Decimal("-1100.00"), tax_amount=Decimal("-143.00"),
        amount_with_tax=Decimal("-1243.00"),
        counterparty_name="测试客户", seller_name="本公司", buyer_name="测试客户",
        issue_date="2026-03-20", is_red_invoice=True,
        related_original_invoice_id=original.id, change_type="return",
        change_date="2026-03-20",
        items=[{"product_id": p1.id, "quantity": 5, "unit_price": "220.00",
                "tax_rate": "0.13", "amount_without_tax": "-1100.00",
                "tax_amount": "-143.00", "amount_with_tax": "-1243.00",
                "original_invoice_item_id": blue_line.id}],
    certification_status='n_a', payment_method='company'), db)
    db.commit()
    dispatch(ReverseInvoice(account_id=ACCOUNT_ID, operator="user",
                            original_invoice_id=original.id, red_invoice_id=red.id,
                            reason="不变量测试销售红冲"), db)
    db.commit()

    # 跨期采购退货：退掉已月结的 1 月采购单 10 件
    return_order = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == purchase_jan.related_order_id).one()
    dispatch(ReturnOrder(account_id=ACCOUNT_ID, operator="user", order_type="purchase",
                         order_id=return_order.id, return_date="2026-03-25",
                         idempotency_key=f"core-return-{return_order.id}-20260325",
                         reason="不变量测试采购退货",
                         items=[{"product_id": p1.id, "quantity": 10}]), db)
    db.commit()
    _close(db, "2026-03")

    return {"p1": p1, "red": red, "purchase_jan": purchase_jan}


class TestCOGS一致:
    """不变量：利润表 cost_of_goods_sold == Σ(销售家族 StockMove.total_cost 按方向)"""

    def test_场景验证_身份段与小规模含税成本生效(self, db):
        """前置验证：确认跨身份段真的改变了成本，否则 COGS 用例只在测单一段。"""
        book = _build_book(db)
        feb = db.query(StockMove).filter(
            StockMove.account_id == ACCOUNT_ID,
            StockMove.source_type == "purchase_order",
            StockMove.product_id == book["p1"].id,
            StockMove.move_date_l1 >= datetime(2026, 2, 1),
            StockMove.move_date_l1 < datetime(2026, 3, 1),
        ).first()
        # 2026-02-10 采购 50 件 @100 不含税 + 1% 不可抵扣 → 含税全额 5050 进成本
        assert feb.total_cost_l2 == Decimal("5050.00"), (
            f"小规模段采购成本应为含税全额 5050.00，实际 {feb.total_cost_l2}；"
            f"若为 5000 说明身份切换未生效，跨身份段场景失效"
        )
        jan = db.query(StockMove).filter(
            StockMove.account_id == ACCOUNT_ID,
            StockMove.source_type == "purchase_order",
            StockMove.product_id == book["p1"].id,
        ).order_by(StockMove.id).first()
        assert jan.total_cost_l2 == Decimal("10000.00"), (
            f"一般纳税人段采购成本应为不含税 10000.00，实际 {jan.total_cost_l2}")

    def test_COGS跨期跨身份段等于StockMove求和(self, db):
        book = _build_book(db)
        assert _cogs_violations(db) == [], "COGS 不变量被破坏"
        # 场景确实含红冲与退货流水，否则等于只测了无冲销的平凡情形
        source_types = {m.source_type for m in db.query(StockMove).filter(
            StockMove.account_id == ACCOUNT_ID).all()}
        assert {"sale_order", "sale_order_reversal",
                "purchase_order_reversal"} <= source_types, (
            f"造数链路缺少冲回流水，实际 source_type={sorted(source_types)}")
        assert book["red"].is_red_invoice is True

    def test_COGS月结后不被结转凭证污染(self, db):
        """月结把 6401 余额结转到 4103；利润表 COGS 仍须等于 StockMove 求和。"""
        _build_book(db)
        close_lines = db.query(AccountMoveLine).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
            AccountMove.source_type == "period_close",
            LedgerAccount.code == "6401").count()
        assert close_lines > 0, "月结应产生结转 6401 的分录，否则本用例没有压力"
        assert _report_cogs(db, datetime(2026, 1, 1), datetime(2026, 3, 31, 23, 59, 59)) \
            == _cogs_from_stock_moves(db, *_PERIODS["全期"])


class Test三段平衡全量遍历:
    """不变量：每张发票（票头+票面行）、每条采购单行、每个订单头行合计逐分相等"""

    def test_全量遍历三段平衡(self, db):
        _build_book(db)
        problems, checked = _balance_violations(db)
        assert problems == [], "三段平衡被破坏:\n" + "\n".join(problems)
        assert checked >= 40, f"遍历行数 {checked} 过少，断言可能在空转"

    def test_半分界与尾差落库后仍三段平衡(self, db):
        _build_book(db)
        stored = {(_d(li.total_price_l1), _d(li.tax_amount_l1), _d(li.amount_with_tax_l1))
                  for li in db.query(InvoiceItem).join(
                      Invoice, InvoiceItem.invoice_id == Invoice.id).filter(
                      Invoice.account_id == ACCOUNT_ID).all()}
        # 1.005 → 1.01（行净额由系统 数量×单价 half-up 得出）
        assert (Decimal("1.01"), Decimal("0.01"), Decimal("1.02")) in stored, \
            f"半分界 1.005→1.01 未落库，实得 {sorted(stored)}"
        # 0.125 → 0.13（单行票税额按整票税额兜底）
        assert (Decimal("12.50"), Decimal("0.13"), Decimal("12.63")) in stored, \
            f"半分界 0.125→0.13 未落库，实得 {sorted(stored)}"
        # 尾差归尾行：整票税额 1.13，两行 1.01 / 0.12，每行仍三段平衡
        assert (Decimal("100.50"), Decimal("1.01"), Decimal("101.51")) in stored
        assert (Decimal("12.50"), Decimal("0.12"), Decimal("12.62")) in stored

    def test_红冲票三段平衡(self, db):
        book = _build_book(db)
        red = db.query(Invoice).filter(Invoice.id == book["red"].id).one()
        assert _d(red.amount_without_tax_l1) + _d(red.tax_amount_l1) \
            == _d(red.amount_with_tax_l1)
        assert _d(red.amount_with_tax_l1) < 0, "红字发票价税合计必须为负"
        assert [(_d(li.total_price_l1), _d(li.tax_amount_l1), _d(li.amount_with_tax_l1))
                for li in red.items] == [(Decimal("-1100.00"), Decimal("-143.00"),
                                          Decimal("-1243.00"))]


class Test破坏自检:
    """每条不变量配一个"故意改坏数据后必须变红"的用例，防永真断言"""

    def test_改坏StockMove成本后COGS不变量变红(self, db):
        _build_book(db)
        assert _cogs_violations(db) == [], "改坏前 COGS 不变量必须已经成立"

        move = db.query(StockMove).filter(
            StockMove.account_id == ACCOUNT_ID,
            StockMove.source_type == "sale_order",
        ).order_by(StockMove.id).first()
        tampered = _d(move.total_cost_l2) + Decimal("100.00")

        # 第一道防线：ORM 护栏拦住对真相源流水的常规修改
        move.total_cost_l2 = tampered
        with pytest.raises(BusinessError):
            db.flush()
        db.rollback()

        # 第二道防线：绕过护栏的脏写（模拟其他模块直接落库）必须被不变量抓到
        db.execute(text("UPDATE stock_moves SET total_cost_l2 = :v WHERE id = :i"),
                   {"v": str(tampered), "i": str(move.id)})
        db.expire_all()

        violations = _cogs_violations(db)
        assert violations, (
            "把销售出库 StockMove.total_cost 改成另一个值后不变量仍成立，"
            "说明断言永真（报表与流水求和取了同一个源）"
        )

    def test_改坏成本结转分录后COGS不变量变红(self, db):
        """报表侧分叉：6401 借方被改坏，流水求和没变，不变量必须变红。"""
        _build_book(db)
        assert _cogs_violations(db) == [], "改坏前 COGS 不变量必须已经成立"

        account_6401 = db.query(LedgerAccount).filter(
            LedgerAccount.code == "6401").first()
        line = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == account_6401.id,
            AccountMoveLine.debit_l2 > 0).order_by(AccountMoveLine.id).first()
        line.debit_l2 = _d(line.debit_l2) + Decimal("0.01")
        db.flush()

        violations = _cogs_violations(db)
        assert violations, (
            "把 6401 借方分录改坏 0.01 后不变量仍成立，说明利润表 COGS "
            "和 StockMove 求和读的是同一个源，测不出口径分叉"
        )

    @staticmethod
    def _break_invoice_line(db):
        line = db.query(InvoiceItem).join(
            Invoice, InvoiceItem.invoice_id == Invoice.id).filter(
            Invoice.account_id == ACCOUNT_ID,
            InvoiceItem.tax_amount_l1.isnot(None)).order_by(InvoiceItem.id).first()
        line.tax_amount_l1 = _d(line.tax_amount_l1) + Decimal("0.01")
        return "把某条发票行税额 +0.01 后三段平衡仍成立，说明遍历没覆盖到该行"

    @staticmethod
    def _break_purchase_line(db):
        line = db.query(PurchaseItem).join(
            PurchaseOrder, PurchaseItem.order_id == PurchaseOrder.id).filter(
            PurchaseOrder.account_id == ACCOUNT_ID).order_by(PurchaseItem.id).first()
        line.amount_with_tax_l1 = _d(line.amount_with_tax_l1) + Decimal("0.01")
        return "把某条采购单行含税 +0.01 后三段平衡仍成立，说明遍历没覆盖到该行"

    @pytest.mark.parametrize("breaker", [
        pytest.param(_break_invoice_line.__func__, id="发票行"),
        pytest.param(_break_purchase_line.__func__, id="采购单行"),
    ])
    def test_改坏单据行金额后三段平衡变红(self, db, breaker):
        """把一行金额改坏 0.01，三段平衡必须变红（证明遍历覆盖到该行）。

        两种单据走同一条不变量，只换被改的模型与字段；
        「改坏前必须已平衡」这条前置在两边都要断，否则红可能是别的原因。
        """
        _build_book(db)
        problems, _ = _balance_violations(db)
        assert problems == [], "改坏前三段平衡必须已经成立"

        message = breaker(db)
        db.flush()

        problems, _ = _balance_violations(db)
        assert problems, message

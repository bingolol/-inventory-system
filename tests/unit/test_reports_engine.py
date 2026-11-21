"""P3: ReportEngine + IS 定义 端到端测试"""
import pytest
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import Account
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance, AccountMove, AccountMoveLine
from crud.finance._snapshot import LedgerSnapshot

CHART = [
    ("1001", "库存现金", "asset"),
    ("4103", "本年利润", "equity"),
    ("6001", "主营业务收入", "income"),
    ("6051", "其他业务收入", "income"),
    ("6401", "主营业务成本", "expense"),
    ("6403", "税金及附加", "expense"),
    ("640302", "税金及附加-城建税", "expense"),
    ("6601", "管理费用", "expense"),
    ("6602", "销售费用", "expense"),
    ("6603", "财务费用", "expense"),
    ("6301", "营业外收入", "income"),
    ("6111", "资产处置收益", "income"),
    ("6701", "营业外支出", "expense"),
    ("6711", "营业外支出—税收滞纳金", "expense"),
    ("6801", "所得税费用", "expense"),
]


@pytest.fixture
def is_test_db():
    engine = sa_create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    acc = Account(id=1, name="IS测试", code="is_test", type="company",
                  taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(acc)
    db.flush()
    ledger = Ledger(code=acc.code, name=acc.name, type=acc.type,
                    taxpayer_type_l3=acc.taxpayer_type_l3)
    db.add(ledger)
    db.flush()

    la = {}
    for ccode, cname, ctype in CHART:
        x = LedgerAccount(ledger_id=ledger.id, code=ccode, name=cname,
                          account_type=ctype, is_leaf=True, is_active=True)
        db.add(x)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=x.id, balance_l4=0))
        la[ccode] = x
    db.flush()

    # 收入：6001 贷方 1000
    m1 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 6, 15).date(),
                     source_type="sale", source_id=1, name="SALE-001",
                     state="posted")
    db.add(m1)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["1001"].id,
                        debit_l2=Decimal("1130"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1000")),
    ])

    # 费用：6601 借方 200
    m2 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 6, 20).date(),
                     source_type="expense", source_id=1, name="EXP-001",
                     state="posted")
    db.add(m2)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["6601"].id,
                        debit_l2=Decimal("200"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["1001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("200")),
    ])

    # 期间结转（应被 pnl 排除）
    m3 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 6, 30).date(),
                     source_type="period_close", source_id=0, name="CLOSE-06",
                     state="posted")
    db.add(m3)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=m3.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("1000"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m3.id, ledger_account_id=la["4103"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1000")),
    ])

    db.commit()
    return db, la, ledger


def test_old_is_vs_new_engine(is_test_db):
    """旧版 generate_income_statement 与新 ReportEngine 输出一致"""
    db, la, ledger = is_test_db

    start = "2025-01-01"
    end = "2025-06-30"

    from crud.finance.income_statement import generate_income_statement
    old = generate_income_statement(db, account_id=1, start_date=start, end_date=end)

    from reports.engine import ReportEngine
    from reports.definitions.income_statement import INCOME_STATEMENT

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt,
                              period_start=datetime(2025, 1, 1),
                              period_end=end_dt)
    engine = ReportEngine()
    new = engine.execute(INCOME_STATEMENT, snapshot)

    assert Decimal(str(new["revenue"])) == Decimal(str(old["revenue"]))
    assert Decimal(str(new["cost_of_goods_sold"])) == Decimal(str(old["cost_of_goods_sold"]))
    assert Decimal(str(new["net_profit"])) == Decimal(str(old["net_profit"]))
    assert Decimal(str(new["gross_profit_total"])) == Decimal(str(old["gross_profit_total"]))


def test_trace_mode_returns_contributions(is_test_db):
    """trace=true 时返回 AML ids"""
    db, la, ledger = is_test_db

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt,
                              period_start=datetime(2025, 1, 1),
                              period_end=end_dt)

    from reports.engine import ReportEngine
    from reports.definitions.income_statement import INCOME_STATEMENT

    engine = ReportEngine()
    result = engine.execute(INCOME_STATEMENT, snapshot, trace=True)

    assert "contributions" in result["revenue"]
    assert len(result["revenue"]["contributions"]) > 0
    # 种子精确值回归（#122）：收入 6001 贷方 1000
    assert result["revenue"]["value"] == 1000
    # 单条净贡献（#266）：贷方行的贡献按字段方向取值
    assert result["revenue"]["contributions"][0]["amount"] == 1000.0
    # 期间净额字段(管理费用 6601 借 200)的单条贡献 = 该行借-贷
    assert result["administrative_expenses"]["value"] == 200
    assert result["administrative_expenses"]["contributions"][0]["amount"] == 200.0


# ── trace 贡献项业务票面字段（行内下钻 biz_*）三态 ──
# 组装点：ReportEngine._format_contributions；来源链：AccountMove.source_type/source_id
# → SourceRef 成对校验 → 按 EntityType 查业务原表。解析不到票面事实显式 null。

def _add_posted_move(db, ledger, la, *, code, debit, credit, source_type, source_id,
                     name, date):
    """建一张 posted 凭证 + 单科目分录行，返回凭证。"""
    move = AccountMove(ledger_id=ledger.id, move_type="entry", date_l1=date,
                       source_type=source_type, source_id=source_id, name=name,
                       state="posted")
    db.add(move)
    db.flush()
    db.add(AccountMoveLine(move_id=move.id, ledger_account_id=la[code].id,
                           debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _trace_contributions(db, snapshot, engine, move):
    """取一张凭证的全部分录行 id，直接过 _format_contributions 组装口。"""
    from reports.engine import ReportEngine

    aml_ids = [line.id for line in db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == move.id).all()]
    amounts = {aid: Decimal("100") for aid in aml_ids}
    return ReportEngine()._format_contributions(aml_ids, amounts, snapshot)


def test_trace_contributions_biz_fields_invoice_driven_sale_order(is_test_db):
    """有票面发票：发票驱动销售单贡献项带发票号/往来方/票面日期。

    散客单取关联发票号与系统语义「散客」；带客户且无关联发票号的旧单
    回退销售单号与客户主数据名——都是原表写入值，不编造。
    """
    from models import SaleOrder

    db, la, ledger = is_test_db
    scatter_order = SaleOrder(
        account_id=1, order_no="SO-2025-001", customer_id=None, order_type="retail",
        total_price_l1=Decimal("100"), tax_amount_l1=Decimal("0"), has_invoice_l1=True,
        payment_status="paid", auto_generated_from="INV-2025-100",
        sale_date_l1=datetime(2025, 6, 15))
    named_order = SaleOrder(
        account_id=1, order_no="SO-2025-002", customer_id=None, order_type="retail",
        total_price_l1=Decimal("200"), tax_amount_l1=Decimal("0"), has_invoice_l1=True,
        payment_status="paid", auto_generated_from=None,
        sale_date_l1=datetime(2025, 6, 18))
    db.add_all([scatter_order, named_order])
    db.flush()
    from models import Customer
    customer = Customer(account_id=1, name="客户甲")
    db.add(customer)
    db.flush()
    named_order.customer_id = customer.id
    db.flush()

    scatter_move = _add_posted_move(
        db, ledger, la, code="6001", debit=Decimal("0"), credit=Decimal("100"),
        source_type="sale_order", source_id=scatter_order.id,
        name="SALE-2025-001", date=datetime(2025, 6, 15).date())
    named_move = _add_posted_move(
        db, ledger, la, code="6001", debit=Decimal("0"), credit=Decimal("100"),
        source_type="sale_order", source_id=named_order.id,
        name="SALE-2025-002", date=datetime(2025, 6, 18).date())
    db.commit()

    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()

    scatter_items = _trace_contributions(db, snapshot, engine, scatter_move)
    assert len(scatter_items) == 1
    item = scatter_items[0]
    assert item["biz_type_label"] == "销售订单"
    # 发票驱动订单的票面编号取写入时登记的关联发票号，优先于系统单号
    assert item["biz_doc_no"] == "INV-2025-100"
    # 散客是系统既有语义（customer_id 可空=散客）
    assert item["biz_counterparty"] == "散客"
    # 票面日期取销售单 sale_date_l1，与凭证 move_date 同日但不同源
    assert item["biz_date"] == "2025-06-15"

    named_items = _trace_contributions(db, snapshot, engine, named_move)
    item = named_items[0]
    assert item["biz_type_label"] == "销售订单"
    # 无关联发票号回退单据自身编号
    assert item["biz_doc_no"] == "SO-2025-002"
    assert item["biz_counterparty"] == "客户甲"
    assert item["biz_date"] == "2025-06-18"


def test_trace_contributions_biz_fields_expense(is_test_db):
    """有费用单：费用单无编号列与往来方列，两个票面字段落显式 null 不编造。"""
    from models import Expense

    db, la, ledger = is_test_db
    expense = Expense(
        account_id=1, category="房租", functional_category="管理费用",
        amount_l1=Decimal("100"), expense_date_l1=datetime(2025, 6, 20),
        payment_method="company", payment_status="paid")
    db.add(expense)
    db.flush()
    move = _add_posted_move(
        db, ledger, la, code="6601", debit=Decimal("100"), credit=Decimal("0"),
        source_type="expense", source_id=expense.id,
        name="EXP-2025-001", date=datetime(2025, 6, 21).date())
    db.commit()

    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()

    items = _trace_contributions(db, snapshot, engine, move)
    assert len(items) == 1
    item = items[0]
    assert item["biz_type_label"] == "费用单"
    assert item["biz_doc_no"] is None
    assert item["biz_counterparty"] is None
    # 票面日期取费用单 expense_date_l1
    assert item["biz_date"] == "2025-06-20"
    # 既有字段不变：凭证行信息照旧携带
    assert item["move_name"] == "EXP-2025-001"
    assert item["amount"] == 100.0


def test_trace_contributions_biz_fields_aggregate_gap(is_test_db):
    """聚合/内部口径无票面：类型标签照显示，票面三事实全 null。"""
    db, la, ledger = is_test_db

    # period_close 凭证 source_id=0：类型与标识不成对，票面解析不发生
    close_move = _add_posted_move(
        db, ledger, la, code="4103", debit=Decimal("0"), credit=Decimal("100"),
        source_type="period_close", source_id=0,
        name="CLOSE-2025-06", date=datetime(2025, 6, 30).date())
    # opening_balance 有标识但不在票面映射内（期初兜底）
    opening_move = _add_posted_move(
        db, ledger, la, code="1001", debit=Decimal("100"), credit=Decimal("0"),
        source_type="opening_balance", source_id=42,
        name="OPEN-2025", date=datetime(2025, 1, 1).date())
    db.commit()

    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()

    close_items = _trace_contributions(db, snapshot, engine, close_move)
    item = close_items[0]
    assert item["biz_type_label"] == "期末结转"
    assert item["biz_doc_no"] is None
    assert item["biz_counterparty"] is None
    assert item["biz_date"] is None

    opening_items = _trace_contributions(db, snapshot, engine, opening_move)
    item = opening_items[0]
    assert item["biz_type_label"] == "期初余额"
    assert item["biz_doc_no"] is None
    assert item["biz_counterparty"] is None
    assert item["biz_date"] is None


def test_trace_contributions_biz_fields_red_invoice(is_test_db):
    """红票级联凭证（source=invoice + 红票 id）贡献项带票号/往来方/开票日期（#337）。

    往来方按方向取：销项票取买方名称；票面日期取开票日期，与凭证记账日不同源。
    """
    from models import Invoice

    db, la, ledger = is_test_db
    red = Invoice(
        account_id=1, invoice_no="RED-2025-0717", direction="out",
        invoice_type="special", amount_without_tax_l1=Decimal("-100"),
        tax_amount_l1=Decimal("-13"), amount_with_tax_l1=Decimal("-113"),
        counterparty_name="本账本", seller_name="本账本", buyer_name="客户甲",
        issue_date_l1=datetime(2025, 6, 20), is_red_invoice=True,
        change_type_l1="return", review_status_l1="not_required",
        certification_status_l3="n_a",
    )
    db.add(red)
    db.flush()
    move = _add_posted_move(
        db, ledger, la, code="6001", debit=Decimal("100"), credit=Decimal("0"),
        source_type="invoice", source_id=red.id,
        name="RED-2025-0717", date=datetime(2025, 6, 21).date())
    db.commit()

    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()

    items = _trace_contributions(db, snapshot, engine, move)
    assert len(items) == 1
    item = items[0]
    assert item["biz_type_label"] == "发票"
    assert item["biz_doc_no"] == "RED-2025-0717"
    # 销项票往来方取买方
    assert item["biz_counterparty"] == "客户甲"
    # 票面日期取开票日期，与凭证记账日不同源
    assert item["biz_date"] == "2025-06-20"


def test_trace_contributions_biz_fields_sale_return_synthetic_key_gap(is_test_db):
    """退货流程凭证（sale_return + 合成时间戳键）票面三事实显式 null（#337）。

    合成时间戳不指向任何单据表（退货操作键，与反向 StockMove 共用），按
    「类型+标识」反查构不出票面事实——落显式缺口，不抛错、不猜、不编造票号。
    """
    db, la, ledger = is_test_db
    synthetic_key = 1750000000000  # 退货操作的毫秒时间戳键
    move = _add_posted_move(
        db, ledger, la, code="6001", debit=Decimal("100"), credit=Decimal("0"),
        source_type="sale_return", source_id=synthetic_key,
        name="RET-2025-001", date=datetime(2025, 6, 20).date())
    db.commit()

    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()

    items = _trace_contributions(db, snapshot, engine, move)
    assert len(items) == 1
    item = items[0]
    assert item["biz_type_label"] == "销售退货"
    assert item["biz_doc_no"] is None
    assert item["biz_counterparty"] is None
    assert item["biz_date"] is None


def test_trace_contributions_biz_fields_tuple_shape(is_test_db):
    """(source_type, txn_id) 形态的贡献项同样带 biz_* 四键（null），形状统一。"""
    db, la, ledger = is_test_db
    from reports.engine import ReportEngine

    end_dt = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=end_dt)
    engine = ReportEngine()
    items = engine._format_contributions(
        [("bank_entry", 7)], {("bank_entry", 7): Decimal("50")}, snapshot)
    assert len(items) == 1
    assert items[0]["source_type"] == "bank_entry"
    assert items[0]["biz_type_label"] is None
    assert items[0]["biz_doc_no"] is None
    assert items[0]["biz_counterparty"] is None
    assert items[0]["biz_date"] is None

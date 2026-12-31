"""P5: CF 定义测试"""
import pytest
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import Account, BankAccount, BankTransaction, CashFlowTransaction
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance
from operation_result import EntityType
from crud.finance._snapshot import LedgerSnapshot

BANK_CHART = [
    ("1001", "库存现金", "asset"), ("1002", "银行存款", "asset"),
    ("3001", "实收资本", "equity"),
    ("6001", "主营业务收入", "income"), ("6601", "管理费用", "expense"),
    ("222103", "应交增值税-小规模", "liability"),
]


@pytest.fixture
def cf_test_db():
    engine = sa_create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    acc = Account(id=1, name="CF测试", code="cf_test", type="company",
                  taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(acc); db.flush()
    ledger = Ledger(account_uid=acc.ledger_uid, code=acc.code, name=acc.name, type=acc.type,
                    taxpayer_type_l3=acc.taxpayer_type_l3)
    db.add(ledger); db.flush()

    la = {}
    for ccode, cname, ctype in BANK_CHART:
        x = LedgerAccount(ledger_id=ledger.id, code=ccode, name=cname,
                          account_type=ctype, is_leaf=True, is_active=True)
        db.add(x); db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=x.id, balance_l4=0))
        la[ccode] = x
    db.flush()

    # 银行账户
    ba = BankAccount(account_id=1, bank_name="测试银行",
                     account_number="123456", balance_l4=Decimal("0"))
    db.add(ba); db.flush()

    # 销售收款（CF01 = 销售商品收到现金）；#216 后列无默认值，测试构造显式给分类
    tx1 = BankTransaction(is_reversed=False,
        account_id=1, bank_account_id=ba.id,
        transaction_type="inflow", amount_l1=Decimal("11300"),
        transaction_date_l1=datetime(2025, 3, 15),
        balance_after_l4=Decimal("11300"),
        source_type="sale_order", source_id=1,
        flow_category_l2="operating", cash_flow_item_code_l2="CF01",
        description="销售收款",
    )
    # 费用支付（CF06 = 支付其他经营现金）
    tx2 = BankTransaction(is_reversed=False,
        account_id=1, bank_account_id=ba.id,
        transaction_type="outflow", amount_l1=Decimal("2000"),
        transaction_date_l1=datetime(2025, 3, 20),
        balance_after_l4=Decimal("9300"),
        source_type="expense", source_id=1,
        flow_category_l2="operating", cash_flow_item_code_l2="CF06",
        description="支付办公费",
    )
    db.add_all([tx1, tx2])
    db.commit()
    return db, la


def test_cf_self_consistent(cf_test_db):
    """CF 内部一致性：net_cash_flow == net_operating + net_investing + net_financing"""
    db, la = cf_test_db

    from reports.engine import ReportEngine
    from reports.definitions.cash_flow import CASH_FLOW

    start = datetime(2025, 1, 1)
    end = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, period_start=start, period_end=end)

    engine = ReportEngine()
    result = engine.execute(CASH_FLOW, sn)

    net = result["net_operating"] + result["net_investing"] + result["net_financing"]
    assert abs(net - result["net_cash_flow"]) < 0.02

    ending = result["beginning_cash"] + result["net_cash_flow"]
    assert abs(ending - result["ending_cash"]) < 0.02


def test_cf_classified_amounts(cf_test_db):
    """销售收款应收进 CF01（正数），费用支付应收进 CF06（负数）"""
    db, la = cf_test_db

    from reports.engine import ReportEngine
    from reports.definitions.cash_flow import CASH_FLOW

    start = datetime(2025, 1, 1)
    end = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, period_start=start, period_end=end)

    engine = ReportEngine()
    result = engine.execute(CASH_FLOW, sn)

    # 断精确金额，不只断符号：只断 `> 0` / `< 0` 时写成 0.01 也绿
    # 种子数据：销售收款 11300（CF01）、费用支付 2000（CF06）
    assert Decimal(str(result["CF01"])) == Decimal("11300.00"), result["CF01"]
    assert Decimal(str(result["CF06"])) == Decimal("-2000.00"), result["CF06"]
    assert Decimal(str(result["operating_inflows"])) == Decimal("11300.00"), \
        result["operating_inflows"]
    assert Decimal(str(result["operating_outflows"])) == Decimal("-2000.00"), \
        result["operating_outflows"]


def test_cf_trace_returns_txn_contributions(cf_test_db):
    """CF trace 模式返回 txn 级别的 contributions"""
    db, la = cf_test_db

    from reports.engine import ReportEngine
    from reports.definitions.cash_flow import CASH_FLOW

    start = datetime(2025, 1, 1)
    end = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, period_start=start, period_end=end)

    engine = ReportEngine()
    result = engine.execute(CASH_FLOW, sn, trace=True)

    cf01 = result["CF01"]
    assert isinstance(cf01, dict)
    assert "contributions" in cf01
    assert len(cf01["contributions"]) == 1
    contrib = cf01["contributions"][0]
    # #210：贡献项的来源类型取 EntityType 成员，不再是 bank_txn 这类第三种写法
    assert contrib["source_type"] == EntityType.BANK_ENTRY.value
    # #266：分类缓存只有每码净额，交易型单条金额落显式缺口（null），不折 0
    assert contrib["amount"] is None
def test_sql_cash_txns_value_reads_type_column(cf_test_db):
    """回归：独立 SQL 的现金流水净额必须走 CashFlowTransaction.type 列。

    此处曾与 engine.py 的 _resolve_cash_txns 同形错用 transaction_type
    （该模型只有 type），G-42 抓出 engine 侧后同步修 SQL 侧并钉住。
    """
    from reports.reconcile import _sql_cash_txns_value

    db, _la = cf_test_db
    db.add(CashFlowTransaction(
        account_id=1, type="inflow", amount_l1=Decimal("100.00"),
        flow_category_l2="operating", transaction_date_l1=datetime(2026, 9, 10),
    ))
    db.add(CashFlowTransaction(
        account_id=1, type="outflow", amount_l1=Decimal("30.00"),
        flow_category_l2="operating", transaction_date_l1=datetime(2026, 9, 20),
    ))
    db.add(CashFlowTransaction(
        account_id=1, type="inflow", amount_l1=Decimal("999.00"),
        flow_category_l2="operating", transaction_date_l1=datetime(2026, 10, 5),
    ))
    db.flush()

    assert _sql_cash_txns_value(db, 1) == Decimal("1069.00")
    assert _sql_cash_txns_value(db, 1, bs_cutoff=datetime(2026, 9, 30)) == Decimal("70.00")
    assert _sql_cash_txns_value(db, 1, bs_cutoff=datetime(2026, 9, 19)) == Decimal("100.00")

"""P7: trace API 集成测试"""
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
    ("1002", "银行存款", "asset"),
    ("1122", "应收账款", "asset"),
    ("2202", "应付账款", "liability"),
    ("222103", "应交增值税-小规模", "liability"),
    ("3001", "实收资本", "equity"),
    ("4103", "本年利润", "equity"),
    ("6001", "主营业务收入", "income"),
    ("6401", "主营业务成本", "expense"),
    ("6601", "管理费用", "expense"),
    ("6801", "所得税费用", "expense"),
]


@pytest.fixture
def api_test_db():
    engine = sa_create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    acc = Account(id=1, name="API测试", code="api_test", type="company",
                  taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(acc); db.flush()
    ledger = Ledger(code=acc.code, name=acc.name, type=acc.type,
                    taxpayer_type_l3=acc.taxpayer_type_l3)
    db.add(ledger); db.flush()

    la = {}
    for ccode, cname, ctype in CHART:
        x = LedgerAccount(ledger_id=ledger.id, code=ccode, name=cname,
                          account_type=ctype, is_leaf=True, is_active=True)
        db.add(x); db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=x.id, balance_l4=0))
        la[ccode] = x
    db.flush()

    # 实收资本
    mv = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 1, 10).date(),
                     source_type="opening", source_id=0, name="INIT-001",
                     state="posted")
    db.add(mv); db.flush()
    db.add_all([
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["1002"].id,
                        debit_l2=Decimal("50000"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["3001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("50000")),
    ])

    # 收入
    m1 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 6, 15).date(),
                     source_type="sale", source_id=1, name="SALE-001",
                     state="posted")
    db.add(m1); db.flush()
    db.add_all([
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["1122"].id,
                        debit_l2=Decimal("11300"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("10000")),
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["222103"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1300")),
    ])

    # 结转
    m2 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 6, 30).date(),
                     source_type="period_close", source_id=0, name="CLOSE-06",
                     state="posted")
    db.add(m2); db.flush()
    db.add_all([
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("10000"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["4103"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("10000")),
    ])

    db.commit()
    return db, la


def test_bs_no_trace_returns_flat(api_test_db):
    """trace=false 返回平铺数字"""
    db, la = api_test_db
    cutoff = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff)

    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, sn, trace=False, source_mode="ledger")

    assert isinstance(result["total_assets"], float)
    assert isinstance(result["accounts_receivable"], float)
    # 种子精确值回归（#122）：1002 借 50000 + 1122 借 11300
    assert result["total_assets"] == 61300
    assert result["accounts_receivable"] == 11300


def test_bs_trace_returns_nested(api_test_db):
    """trace=true 返回嵌套 contributions"""
    db, la = api_test_db
    cutoff = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff)

    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, sn, trace=True, source_mode="ledger")

    assert isinstance(result["accounts_receivable"], dict)
    assert "value" in result["accounts_receivable"]
    assert "contributions" in result["accounts_receivable"]
    # value 精确值 + 贡献归属（#122）：AR 唯一来源是 SALE-001 的 1122 借方
    assert result["accounts_receivable"]["value"] == 11300
    assert len(result["accounts_receivable"]["contributions"]) == 1
    assert result["accounts_receivable"]["contributions"][0]["move_name"] == "SALE-001"
    # 单条净贡献（#266）：借向余额的贡献 = 该行借-贷
    assert result["accounts_receivable"]["contributions"][0]["amount"] == 11300.0
    # 贷向余额（实收资本 贷 50000）的贡献按贷-借取正
    paid_in = result["paid_in_capital"]
    assert paid_in["value"] == 50000
    assert paid_in["contributions"][0]["amount"] == 50000.0
    # 货币资金经 ESCAPE_HATCH(借向净额) + SUM_FIELDS(+1) 线程,金额不落缺口
    assert result["monetary_funds"]["contributions"][0]["amount"] == 50000.0


def test_is_trace_returns_nested(api_test_db):
    """IS trace 模式返回 contributions"""
    db, la = api_test_db
    ed = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, bs_cutoff=ed,
                        period_start=datetime(2025, 1, 1), period_end=ed)

    from reports.engine import ReportEngine
    from reports.definitions.income_statement import INCOME_STATEMENT

    engine = ReportEngine()
    result = engine.execute(INCOME_STATEMENT, sn, trace=True)

    assert isinstance(result["revenue"], dict)
    assert "contributions" in result["revenue"]
    # PNL_EXCLUDED 桶排除 period_close:6001 只剩 SALE-001 的贷方行
    assert len(result["revenue"]["contributions"]) == 1
    # 种子期间收入 = 6001 贷方 10000（#122 精确值）
    assert result["revenue"]["value"] == 10000
    # 组合字段贷方 part(+1)与借方 part(-1)的净贡献合并后 = 该行贷-借（#266）
    assert result["revenue"]["contributions"][0]["amount"] == 10000.0


def test_bs_balanced(api_test_db):
    """BS 必须平衡"""
    db, la = api_test_db
    cutoff = datetime(2025, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff)

    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, sn, trace=False, source_mode="ledger")

    diff = abs(result["total_assets"] - (result["total_liabilities"] + result["total_equity"]))
    assert diff < 0.02, f"不平衡: diff={diff}"

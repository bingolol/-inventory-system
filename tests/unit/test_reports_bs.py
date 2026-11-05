"""P4: BS 定义对比测试 — 核心验证：BS 自身平衡 + trace 可用"""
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
    ("1002", "银行存款", "asset"),
    ("1122", "应收账款", "asset"),
    ("1123", "预付账款", "asset"),
    ("1405", "库存商品", "asset"),
    ("1601", "固定资产", "asset"),
    ("1602", "累计折旧", "liability"),
    ("1701", "无形资产", "asset"),
    ("1702", "累计摊销", "liability"),
    ("1901", "其他流动资产", "asset"),
    ("2202", "应付账款", "liability"),
    ("2211", "应付职工薪酬", "liability"),
    ("222101", "应交增值税-销项", "liability"),
    ("222102", "应交增值税-进项", "liability"),
    ("222103", "应交增值税-小规模", "liability"),
    ("222105", "应交所得税", "liability"),
    ("222107", "应交增值税-未交", "liability"),
    ("222108", "应交个人所得税", "liability"),
    ("2241", "其他应付款", "liability"),
    ("2501", "长期借款", "liability"),
    ("3001", "实收资本", "equity"),
    ("4001", "生产成本", "asset"),
    ("4103", "本年利润", "equity"),
    ("4104", "利润分配", "equity"),
    ("6001", "主营业务收入", "income"),
    ("6401", "主营业务成本", "expense"),
    ("6601", "管理费用", "expense"),
    ("6602", "销售费用", "expense"),
    ("6603", "财务费用", "expense"),
    ("6801", "所得税费用", "expense"),
]


@pytest.fixture
def bs_test_db():
    engine = sa_create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    acc = Account(id=1, name="BS测试", code="bs_test", type="company",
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

    # 实收资本 100000 → 银行存款
    mv = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 1, 10).date(),
                     source_type="opening", source_id=0, name="INIT-001",
                     state="posted")
    db.add(mv)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["1002"].id,
                        debit_l2=Decimal("100000"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["3001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("100000")),
    ])

    # 销售：应收 11300，收入 10000，增值税 1300
    m1 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 3, 15).date(),
                     source_type="sale", source_id=1, name="SALE-001",
                     state="posted")
    db.add(m1)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["1122"].id,
                        debit_l2=Decimal("11300"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("10000")),
        AccountMoveLine(move_id=m1.id, ledger_account_id=la["222103"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1300")),
    ])

    # 月末：收入结转至本年利润
    m2 = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 3, 31).date(),
                     source_type="period_close", source_id=0, name="CLOSE-03",
                     state="posted")
    db.add(m2)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["6001"].id,
                        debit_l2=Decimal("10000"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=m2.id, ledger_account_id=la["4103"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("10000")),
    ])

    db.commit()
    return db, la, ledger


def test_bs_self_balanced(bs_test_db):
    """引擎生成的 BS 自身平衡：total_assets == total_liabilities + total_equity"""
    db, la, ledger = bs_test_db

    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    cutoff = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff)
    engine = ReportEngine()
    new = engine.execute(BALANCE_SHEET, snapshot, source_mode="ledger")

    ta = float(new["total_assets"])
    tl = float(new["total_liabilities"])
    te = float(new["total_equity"])
    diff = abs(ta - (tl + te))
    assert diff < 0.02, f"不平衡: assets={ta}, liab={tl}, equity={te}, diff={diff}"

    # 科目映射精确值回归：种子已知（银行存款 100000 / 应收 11300 / 实收资本 100000），
    # 映射写错产出 0 值时这里立即红（#122 高 2）
    assert new["monetary_funds"] == 100000
    assert new["accounts_receivable"] == 11300
    assert new["paid_in_capital"] == 100000
    assert new["vat_payable_l1"] >= 0
    assert float(new["tax_payable"]) > 0


def test_bs_work_in_progress_reads_production_cost(bs_test_db):
    """「在产品」行取 4001 生产成本期末借方余额（#168/C5）。

    附录体系不设「在产品」总账科目：4001 生产成本的期末借方余额就是在产品成本；
    本用例走外包安装费挂归集的真实形态（借 4001 / 贷 2202），断言第11行取到该金额
    且存货合计含它。旧实现借用 1402（附录里是在途物资）时，这两项都会是 0。
    """
    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    db, la, ledger = bs_test_db
    mv = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 4, 30).date(),
                     source_type="project_cost_entry", source_id=1, name="PROJECT-COST-001",
                     state="posted")
    db.add(mv)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["4001"].id,
                        debit_l2=Decimal("1500.00"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=mv.id, ledger_account_id=la["2202"].id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1500.00")),
    ])
    db.commit()

    snapshot = LedgerSnapshot(db, account_id=1,
                              bs_cutoff=datetime(2025, 6, 30, 23, 59, 59))
    result = ReportEngine().execute(BALANCE_SHEET, snapshot)

    assert result["work_in_progress"] == 1500
    assert result["inventory"] == 1500


def test_bs_trace_returns_contributions(bs_test_db):
    """BS trace 模式返回 contributions"""
    db, la, ledger = bs_test_db

    cutoff = datetime(2025, 6, 30, 23, 59, 59)
    snapshot = LedgerSnapshot(db, account_id=1, bs_cutoff=cutoff)

    from reports.engine import ReportEngine
    from reports.definitions.balance_sheet import BALANCE_SHEET

    engine = ReportEngine()
    result = engine.execute(BALANCE_SHEET, snapshot, trace=True)

    assert isinstance(result["accounts_receivable"], dict)
    assert "value" in result["accounts_receivable"]
    assert "contributions" in result["accounts_receivable"]
    assert len(result["accounts_receivable"]["contributions"]) > 0
    # 种子精确值回归（#122）：AR 唯一来源 1122 借 11300
    assert result["accounts_receivable"]["value"] == 11300
    # 单条净贡献（#266）与行值同源
    assert result["accounts_receivable"]["contributions"][0]["amount"] == 11300.0


def _one_sided_asset_line(db, la, ledger, amount, name):
    """直写单腿资产分录制造 BS 差额（只用于布置不平场景，绕过 AS-01）"""
    mv = AccountMove(ledger_id=ledger.id, move_type="entry",
                     date_l1=datetime(2025, 4, 30).date(),
                     source_type="test", source_id=0, name=name,
                     state="posted")
    db.add(mv)
    db.flush()
    db.add(AccountMoveLine(move_id=mv.id, ledger_account_id=la["1002"].id,
                           debit_l2=Decimal(amount), credit_l2=Decimal("0")))
    db.commit()


def test_bs_balanced_gate_one_cent_balanced_two_cents_not(bs_test_db):
    """BS 平衡判据边界（#145）：资产-负债-权益 差一分仍判平，差二分即不平。

    期望值取替换前 `Decimal('0.01')` 字面量的判定结果：crud 侧是 `<=`，
    accounting_check 侧是 `>`，两侧各锁一次，防止换常量翻判。
    """
    from crud.finance.balance_sheet import generate_balance_sheet
    from routers.accounting_check import check_balance_sheet

    db, la, ledger = bs_test_db

    def verdicts():
        bs = generate_balance_sheet(db, 1, "2025-06-30")
        check = check_balance_sheet(date="2025-06-30", account_id=1, db=db)
        return bs["balanced"], check["valid"], check.get("violations") or []

    assert verdicts()[:2] == (True, True)

    _one_sided_asset_line(db, la, ledger, "0.01", "IMB-ONE-CENT")
    balanced, valid, _ = verdicts()
    assert balanced is True
    assert valid is True

    _one_sided_asset_line(db, la, ledger, "0.01", "IMB-TWO-CENTS")
    balanced, valid, violations = verdicts()
    assert balanced is False
    assert valid is False
    assert any("资产负债表不平衡" in text for text in violations)


def test_bs_router_balanced_is_exact_decimal_verdict(bs_test_db):
    """报表接口 balanced 改 Decimal 后：平衡场景不变，真差一分即判不平（#145）。

    原表达式 `abs(float(ta) - float(tle)) < 0.01` 在 100000.01/0.03-0.02 这类
    量级上被 float 噪声压成 0.0099999…，会把真差一分的 BS 误判为平；
    换 Decimal 后按 MONEY_TOLERANCE 严格小于判定，一分差即为不平。
    """
    from routers.financial_reports import get_balance_sheet
    from utils.price import MONEY_TOLERANCE

    db, la, ledger = bs_test_db

    def totals():
        result = get_balance_sheet(date="2025-06-30", trace=False, reconcile=False,
                                   source_mode="invoice", account_id=1, db=db)
        return (result, Decimal(str(result["total_assets"])),
                Decimal(str(result["total_liabilities_and_equity"])))

    result, ta, tle = totals()
    assert ta - tle == Decimal("0")
    assert result["balanced"] is True

    _one_sided_asset_line(db, la, ledger, "0.01", "IMB-ROUTER")
    result, ta, tle = totals()
    assert abs(ta - tle) == MONEY_TOLERANCE
    assert result["balanced"] is False

"""IntangibleAssetEngine 单元测试 — 日期规则：当月增加当月摊；处置当月不再摊"""
from datetime import date
from decimal import Decimal
import pytest
from models import IntangibleAsset, Account
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from engine_intangible_asset import IntangibleAssetEngine


@pytest.fixture
def account(db):
    a = Account(id=1, name="测试", type="company", code="test", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, account):
    l = Ledger(id=1, account_uid=account.ledger_uid, name="测试账本", type="company", code="test")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accts(db, ledger, account):
    seed = [
        ("1701", "无形资产", "asset"),
        ("1702", "累计摊销", "asset"),
        ("6601", "管理费用", "expense"),
        ("6301", "营业外收入", "income"),
        ("6701", "营业外支出", "expense"),
    ]
    result = {}
    for code, name, atype in seed:
        a = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
        db.add(a)
        db.flush()
        result[code] = a
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, account.id)
    db.commit()
    return result


def _create_asset(db, **overrides):
    defaults = dict(
        account_id=1,
        asset_code="IA-TEST-001",
        name="测试软件",
        category="软件",
        original_value_l1=Decimal("120000"),
        useful_life_l3=60,  # 60月=5年 (L3政策: useful_life 以月为单位)
        start_date_l1=date(2025, 1, 1),
        accumulated_amortization_l4=Decimal("0"),
        status="使用中",
    )
    defaults.update(overrides)
    asset = IntangibleAsset(**defaults)
    db.add(asset)
    db.flush()
    return asset


class TestMonthlyAmortizationCalculation:

    def test_straight_line_basic(self, db, account, accts):
        asset = _create_asset(db)
        eng = IntangibleAssetEngine(db, account_id=1)
        result = eng.calculate_monthly(asset)
        assert result == Decimal("2000.00")

    def test_already_fully_amortized(self, db, account, accts):
        asset = _create_asset(db, accumulated_amortization_l4=Decimal("120000"))
        eng = IntangibleAssetEngine(db, account_id=1)
        result = eng.calculate_monthly(asset)
        assert result == Decimal("0")


class TestRecordAmortizationDateLogic:
    """核心日期规则：当月增加当月摊；处置当月不再摊"""

    @pytest.mark.parametrize("start_date, label", [
        pytest.param(date(2025, 6, 15), "当月新增当月摊", id="in_month_added"),
        pytest.param(date(2025, 1, 10), "早于期间新增，本期照摊", id="after_start"),
    ])
    def test_amortize_when_period_not_before_start(self, db, account, accts,
                                                  start_date, label):
        """期间不早于起始月 → 计提一个月，金额 2000.00。

        两档只有起始日不同：「当月新增」与「早于期间」是两个业务口径，
        都该各跑一次；「期间早于起始」的负向由 test_skip_period_before_start 独占。
        """
        asset = _create_asset(db, start_date_l1=start_date)
        eng = IntangibleAssetEngine(db, account_id=1)
        amort = eng.record_amortization(asset.id, period="2025-06")
        assert amort is not None, label
        assert amort.amount_l2 == Decimal("2000.00"), label

    def test_skip_period_before_start(self, db, account, accts):
        """2025-06 新增，2025-05 不计提"""
        asset = _create_asset(db, start_date_l1=date(2025, 6, 15))
        eng = IntangibleAssetEngine(db, account_id=1)
        amort = eng.record_amortization(asset.id, period="2025-05")
        assert amort is None

    def test_skip_retired_asset(self, db, account, accts):
        """已报废资产不计提"""
        asset = _create_asset(db, status="已报废")
        eng = IntangibleAssetEngine(db, account_id=1)
        amort = eng.record_amortization(asset.id, period="2025-06")
        assert amort is None

    def test_updates_accumulated_amortization(self, db, account, accts):
        asset = _create_asset(db)
        eng = IntangibleAssetEngine(db, account_id=1)
        eng.record_amortization(asset.id, period="2025-06")
        db.refresh(asset)
        assert asset.accumulated_amortization_l4 == Decimal("2000.00")

    def test_idempotent_same_period(self, db, account, accts):
        asset = _create_asset(db)
        eng = IntangibleAssetEngine(db, account_id=1)
        amort1 = eng.record_amortization(asset.id, period="2025-06")
        amort2 = eng.record_amortization(asset.id, period="2025-06")
        assert amort1.id == amort2.id
        db.refresh(asset)
        assert asset.accumulated_amortization_l4 == Decimal("2000.00")

    def test_multiple_periods(self, db, account, accts):
        asset = _create_asset(db)
        eng = IntangibleAssetEngine(db, account_id=1)
        eng.record_amortization(asset.id, period="2025-06")
        eng.record_amortization(asset.id, period="2025-07")
        db.refresh(asset)
        assert asset.accumulated_amortization_l4 == Decimal("4000.00")


class TestBatchAmortize:

    def test_batch_processes_all_active(self, db, account, accts):
        _create_asset(db, asset_code="IA-001")
        _create_asset(db, asset_code="IA-002", original_value_l1=Decimal("60000"), useful_life_l3=36)  # 36月=3年
        eng = IntangibleAssetEngine(db, account_id=1)
        results = eng.batch_amortize(period="2025-06")
        assert len(results) == 2
        # 只断条数时「漏算一笔但列表长度不变」测不出来；补两笔金额
        # 120000/60 = 2000.00、60000/36 = 1666.67
        amounts = sorted(Decimal(str(item.amount_l2)) for item in results)
        assert amounts == [Decimal("1666.67"), Decimal("2000.00")], amounts

    def test_batch_skips_retired(self, db, account, accts):
        _create_asset(db, asset_code="IA-001")
        _create_asset(db, asset_code="IA-002", status="已报废")
        eng = IntangibleAssetEngine(db, account_id=1)
        results = eng.batch_amortize(period="2025-06")
        assert len(results) == 1


class TestRecordDisposal:

    def test_disposal_scrap(self, db, account, accts):
        """报废（无处置收入）→ 状态变为已报废，且凭证把净值结转进 6701。

        原来只断状态，凭证漏记或金额错都看不出来；
        accts fixture 里已备好 1701/1702/6701，这里用上。
        """
        asset = _create_asset(db, accumulated_amortization_l4=Decimal("100000"))
        eng = IntangibleAssetEngine(db, account_id=1)
        eng.record_disposal(asset.id, disposal_date=date(2025, 6, 30))
        db.refresh(asset)
        assert asset.status == "已报废"

        # 净值 = 原值 120000 − 累计摊销 100000 = 20000，全额进营业外支出
        move = db.query(AccountMove).filter(
            AccountMove.source_type == "intangible_asset_disposal",
        ).order_by(AccountMove.id.desc()).first()
        assert move is not None, "报废未生成凭证"
        lines = {
            line.ledger_account_id: line
            for line in db.query(AccountMoveLine).filter(
                AccountMoveLine.move_id == move.id).all()
        }
        # 1701 无形资产贷方结转原值
        assert lines[accts["1701"].id].credit_l2 == Decimal("120000")
        # 1702 累计摊销借方冲销
        assert lines[accts["1702"].id].debit_l2 == Decimal("100000")
        # 6701 营业外支出借方记净值
        assert lines[accts["6701"].id].debit_l2 == Decimal("20000")

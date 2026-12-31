"""FixedAssetEngine 单元测试 — TDD RED → GREEN → Refactor"""
from datetime import date
from decimal import Decimal
import pytest
from models import FixedAsset, Account, BankAccount, BankTransaction
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from engine_fixed_asset import FixedAssetEngine
from operation_result import EntityType


@pytest.fixture
def account(db):
    a = Account(id=1, name="测试", type="company", code="test", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, account):
    l = Ledger(id=1, name="测试账本", type="company", code="test", account_uid=account.ledger_uid)
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accts(db, ledger, account):
    seed = [
        ("1002", "银行存款", "asset"),
        ("1601", "固定资产", "asset"),
        ("1602", "累计折旧", "asset"),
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
        asset_code="FA-TEST-001",
        name="测试设备",
        category="机器设备",
        original_value_l1=Decimal("120000"),
        salvage_rate_l3=Decimal("0.05"),
        useful_life_l3=60,  # 60月=5年 (L3政策: useful_life 以月为单位)
        depreciation_method_l3="年限平均法",
        start_date_l1=date(2025, 1, 1),
        accumulated_depreciation_l4=Decimal("0"),
        status="在用",
    )
    defaults.update(overrides)
    asset = FixedAsset(**defaults)
    db.add(asset)
    db.flush()
    return asset


class TestMonthlyDepreciationCalculation:

    def test_straight_line_basic(self, db, account, accts):
        asset = _create_asset(db)
        eng = FixedAssetEngine(db, account_id=1)
        result = eng.calculate_monthly(asset)
        assert result == Decimal("1900.00")

    def test_straight_line_partial_year(self, db, account, accts):
        asset = _create_asset(db, original_value_l1=Decimal("60000"),
                              salvage_rate_l3=Decimal("0"), useful_life_l3=36,  # 36月=3年
                              asset_code="FA-TEST-002")
        eng = FixedAssetEngine(db, account_id=1)
        result = eng.calculate_monthly(asset)
        assert result == Decimal("1666.67")

    def test_already_fully_depreciated(self, db, account, accts):
        asset = _create_asset(db, accumulated_depreciation_l4=Decimal("114000"))
        eng = FixedAssetEngine(db, account_id=1)
        result = eng.calculate_monthly(asset)
        assert result == Decimal("0")


class TestRecordDepreciation:

    def test_creates_journal_entry(self, db, account, accts):
        asset = _create_asset(db)
        eng = FixedAssetEngine(db, account_id=1)
        dep = eng.record_depreciation(asset.id, period="2025-06")
        assert dep is not None
        assert dep.asset_id == asset.id
        assert dep.period == "2025-06"
        assert dep.amount_l2 == Decimal("1900.00")

    def test_updates_accumulated_depreciation(self, db, account, accts):
        asset = _create_asset(db)
        eng = FixedAssetEngine(db, account_id=1)
        eng.record_depreciation(asset.id, period="2025-06")
        db.refresh(asset)
        assert asset.accumulated_depreciation_l4 == Decimal("1900.00")

    def test_idempotent_same_period(self, db, account, accts):
        asset = _create_asset(db)
        eng = FixedAssetEngine(db, account_id=1)
        dep1 = eng.record_depreciation(asset.id, period="2025-06")
        dep2 = eng.record_depreciation(asset.id, period="2025-06")
        assert dep1.id == dep2.id
        db.refresh(asset)
        assert asset.accumulated_depreciation_l4 == Decimal("1900.00")

    def test_multiple_periods(self, db, account, accts):
        asset = _create_asset(db)
        eng = FixedAssetEngine(db, account_id=1)
        eng.record_depreciation(asset.id, period="2025-06")
        eng.record_depreciation(asset.id, period="2025-07")
        db.refresh(asset)
        assert asset.accumulated_depreciation_l4 == Decimal("3800.00")

    def test_skip_retired_asset(self, db, account, accts):
        asset = _create_asset(db, status="报废")
        eng = FixedAssetEngine(db, account_id=1)
        dep = eng.record_depreciation(asset.id, period="2025-06")
        assert dep is None

    def test_stop_at_salvage_value(self, db, account, accts):
        asset = _create_asset(db, accumulated_depreciation_l4=Decimal("113000"))
        eng = FixedAssetEngine(db, account_id=1)
        dep = eng.record_depreciation(asset.id, period="2025-06")
        assert dep.amount_l2 == Decimal("1000.00")
        db.refresh(asset)
        assert asset.accumulated_depreciation_l4 == Decimal("114000.00")


class TestBatchDepreciate:

    def test_batch_processes_all_active(self, db, account, accts):
        _create_asset(db, asset_code="FA-001")
        _create_asset(db, asset_code="FA-002",
                      original_value_l1=Decimal("60000"),
                      useful_life_l3=36)  # 36月=3年
        eng = FixedAssetEngine(db, account_id=1)
        results = eng.batch_depreciate(period="2025-06")
        assert len(results) == 2

    def test_batch_skips_retired(self, db, account, accts):
        _create_asset(db, asset_code="FA-001")
        _create_asset(db, asset_code="FA-002", status="报废")
        eng = FixedAssetEngine(db, account_id=1)
        results = eng.batch_depreciate(period="2025-06")
        assert len(results) == 1


class TestRecordDisposal:
    """处置四态：状态置报废，并按差额方向与金额过账营业外收支。

    小企业会计准则：处置损益一律走营业外收支——盈利贷 6301、亏损借 6701、
    保本无损益行；报废（处置价 0）按账面净值借 6701。
    期望值全部落在参数表，不在用例体内按状态分叉。
    """

    # (资产代码, 处置价, 6301借, 6301贷, 6701借, 6701贷, 1002借)
    CASES = [
        pytest.param(None, "0", "0", "0", "20000.00", "0", "0", id="报废"),
        pytest.param("FA-PROFIT", "30000", "0", "10000.00", "0", "0", "30000.00", id="处置盈利"),
        pytest.param("FA-LOSS", "5000", "0", "0", "15000.00", "0", "5000.00", id="处置亏损"),
        pytest.param("FA-BREAK", "20000", "0", "0", "0", "0", "20000.00", id="处置保本"),
    ]

    def _posted_lines(self, db, asset_id):
        """取该资产处置凭证全部分录（科目代码, 借, 贷）"""
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
            AccountMove.source_id == asset_id,
            AccountMove.is_reversal == False,
        ).all()
        assert moves, f"资产 {asset_id} 处置未生成凭证"
        rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id.in_([m.id for m in moves])).all()
        return [(code, Decimal(str(d or 0)), Decimal(str(c or 0))) for code, d, c in rows]

    def _net(self, lines, code):
        debit = sum((d for c, d, _ in lines if c == code), Decimal("0"))
        credit = sum((cr for c, _, cr in lines if c == code), Decimal("0"))
        return debit, credit

    @pytest.mark.parametrize(
        "asset_code,disposal_price,gain_debit,gain_credit,loss_debit,loss_credit,bank_debit",
        CASES)
    def test_disposal_posts_operating_gain_loss(self, db, account, accts,
                                                asset_code, disposal_price,
                                                gain_debit, gain_credit,
                                                loss_debit, loss_credit, bank_debit):
        """处置（四态，净值均 20000）后置报废并过账营业外收支"""
        kwargs = {"asset_code": asset_code} if asset_code else {}
        # 120000 元、无残值、六个月折旧。处置前的 100000 元须有五笔实际折旧及凭证。
        asset = _create_asset(db, start_date_l1=date(2024, 12, 1),
                              useful_life_l3=6, salvage_rate_l3=Decimal("0"), **kwargs)
        eng = FixedAssetEngine(db, account_id=1)
        for month in range(1, 6):
            dep = eng.record_depreciation(asset.id, period=f"2025-{month:02d}")
            assert dep.amount_l2 == Decimal("20000.00")
        assert asset.accumulated_depreciation_l4 == Decimal("100000.00")
        bank = BankAccount(account_id=1, bank_name="合成银行", account_number="SYNTH-ASSET", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        eng.record_disposal(asset.id, disposal_price=Decimal(disposal_price),
                            disposal_date=date(2025, 6, 30),
                            bank_account_id=bank.id if Decimal(disposal_price) > 0 else None)
        entries = db.query(BankTransaction).filter_by(account_id=asset.account_id,
            source_type=EntityType.FIXED_ASSET_DISPOSAL.value, source_id=asset.id).all()
        assert sum((row.amount_l1 for row in entries), Decimal("0")) == Decimal(bank_debit)
        assert bank.balance_l4 == Decimal(bank_debit)
        db.refresh(asset)
        assert asset.status == "报废"

        lines = self._posted_lines(db, asset.id)

        # 冲销账面价值：借累计折旧 100000、贷原值 120000
        assert self._net(lines, "1602") == (Decimal("100000.00"), Decimal("0"))
        assert self._net(lines, "1601") == (Decimal("0"), Decimal("120000.00"))

        # 处置款入银行、损益科目方向与金额精确匹配
        assert self._net(lines, "1002") == (Decimal(bank_debit), Decimal("0"))
        assert self._net(lines, "6301") == (Decimal(gain_debit), Decimal(gain_credit))
        assert self._net(lines, "6701") == (Decimal(loss_debit), Decimal(loss_credit))

        # 借贷平衡
        assert sum(d for _, d, _ in lines) == sum(cr for _, _, cr in lines)

"""#405 报表读取适配器 — 统一入口、缺键报错与对账覆盖。

接缝：所有生产报表调用方统一从 `services.report_statements` 取数。
本文件只断言该入口的外部行为：金额、平衡标志、对账身份与缺账本报错，
不断言内部 resolver 或私有函数。
"""
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from errors import BusinessError, ErrorCode
from models import Account
from models_finance import (
    AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance,
)
from utils import end_of_day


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

# 基线账：期初 100000 → 采购存货 6000 → 销售 11300（收入 10000 / 销项 1300）
# → 结转成本 6000 → 管理费用 2000 → 三项期间结转。期末：
# 资产 = 银行 92000 + 应收 11300 = 103300；
# 负债 + 权益 = 销项 1300 + （实收 100000 + 本年利润 2000）= 103300。
EXPECTED_TOTAL_ASSETS = 103300.0
EXPECTED_MONETARY_FUNDS = 92000.0
EXPECTED_REVENUE = 10000.0
EXPECTED_COGS = 6000.0
EXPECTED_GROSS_PROFIT = 4000.0
EXPECTED_NET_PROFIT = 2000.0


@pytest.fixture
def statement_reads_test_db():
    """报表读取适配器需要独立科目表与固定种子，共享 db 表达不了这套期末账。"""
    engine = sa_create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    account = Account(id=1, name="报表读取适配器测试", code="statement_reads_test",
                      type="company", taxpayer_type_l3="small_scale",
                      urban_tax_rate_tier_l3="city")
    db.add(account)
    db.flush()
    ledger = Ledger(account_uid=account.ledger_uid, code=account.code, name=account.name, type=account.type,
                    taxpayer_type_l3=account.taxpayer_type_l3)
    db.add(ledger)
    db.flush()

    accounts = {}
    for code, name, account_type in CHART:
        row = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                            account_type=account_type, is_leaf=True, is_active=True)
        db.add(row)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=row.id, balance_l4=0))
        accounts[code] = row
    db.flush()

    def add_move(on_date, lines, *, source_type="manual", name="MV"):
        move = AccountMove(ledger_id=ledger.id, move_type="entry", date_l1=on_date,
                           source_type=source_type, source_id=0, name=name, state="posted")
        db.add(move)
        db.flush()
        for code, debit, credit in lines:
            db.add(AccountMoveLine(
                move_id=move.id, ledger_account_id=accounts[code].id,
                debit_l2=debit, credit_l2=credit, amount_residual_l2=debit or credit,
            ))
        db.flush()

    add_move(datetime(2025, 1, 1).date(), [
        ("1002", Decimal("100000"), Decimal("0")),
        ("3001", Decimal("0"), Decimal("100000")),
    ], source_type="opening_balance", name="OPEN-001")
    add_move(datetime(2025, 2, 1).date(), [
        ("1405", Decimal("6000"), Decimal("0")),
        ("1002", Decimal("0"), Decimal("6000")),
    ], source_type="purchase_order", name="PUR-001")
    add_move(datetime(2025, 3, 15).date(), [
        ("1122", Decimal("11300"), Decimal("0")),
        ("6001", Decimal("0"), Decimal("10000")),
        ("222103", Decimal("0"), Decimal("1300")),
    ], source_type="sale_order", name="SALE-001")
    add_move(datetime(2025, 3, 31).date(), [
        ("6401", Decimal("6000"), Decimal("0")),
        ("1405", Decimal("0"), Decimal("6000")),
    ], source_type="sale_order", name="COGS-001")
    add_move(datetime(2025, 3, 31).date(), [
        ("6601", Decimal("2000"), Decimal("0")),
        ("1002", Decimal("0"), Decimal("2000")),
    ], source_type="expense", name="EXP-001")
    add_move(datetime(2025, 3, 31).date(), [
        ("6001", Decimal("10000"), Decimal("0")),
        ("4103", Decimal("0"), Decimal("10000")),
    ], source_type="period_close", name="CLOSE-001")
    add_move(datetime(2025, 3, 31).date(), [
        ("4103", Decimal("6000"), Decimal("0")),
        ("6401", Decimal("0"), Decimal("6000")),
    ], source_type="period_close", name="CLOSE-002")
    add_move(datetime(2025, 3, 31).date(), [
        ("4103", Decimal("2000"), Decimal("0")),
        ("6601", Decimal("0"), Decimal("2000")),
    ], source_type="period_close", name="CLOSE-003")

    db.commit()
    try:
        yield db, accounts
    finally:
        db.close()


def _cutoff(day=31):
    return end_of_day(datetime(2025, 3, day))


def test_read_balance_sheet_matches_engine_and_marks_balanced(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.engine import ReportEngine
    from services.report_statements import read_balance_sheet

    result = read_balance_sheet(db, 1, "2025-03-31")

    assert result["total_assets"] == EXPECTED_TOTAL_ASSETS
    assert result["monetary_funds"] == EXPECTED_MONETARY_FUNDS
    assert result["total_liabilities_and_equity"] == EXPECTED_TOTAL_ASSETS
    assert result["balanced"] is True
    assert "_reconciliation" not in result

    direct = ReportEngine().execute(
        BALANCE_SHEET, LedgerSnapshot(db, 1, bs_cutoff=_cutoff()), source_mode="invoice")
    for key, value in direct.items():
        assert result[key] == value, f"{key} 与引擎直算不一致"


def test_read_income_statement_matches_engine(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.engine import ReportEngine
    from services.report_statements import read_income_statement

    result = read_income_statement(db, 1, "2025-01-01", "2025-03-31")

    assert result["revenue"] == EXPECTED_REVENUE
    assert result["cost_of_goods_sold"] == EXPECTED_COGS
    assert result["gross_profit"] == EXPECTED_GROSS_PROFIT
    assert result["net_profit"] == EXPECTED_NET_PROFIT

    direct = ReportEngine().execute(
        INCOME_STATEMENT,
        LedgerSnapshot(db, 1, bs_cutoff=_cutoff(), period_start=datetime(2025, 1, 1),
                       period_end=_cutoff()),
        source_mode="invoice",
    )
    for key, value in direct.items():
        assert result[key] == value, f"{key} 与引擎直算不一致"


def test_income_statement_source_modes_match_engine(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.engine import ReportEngine
    from services.report_statements import read_income_statement

    for mode in ("invoice", "ledger", "both"):
        result = read_income_statement(
            db, 1, "2025-01-01", "2025-03-31", source_mode=mode)
        direct = ReportEngine().execute(
            INCOME_STATEMENT,
            LedgerSnapshot(db, 1, bs_cutoff=_cutoff(), period_start=datetime(2025, 1, 1),
                           period_end=_cutoff()),
            source_mode=mode,
        )
        for key, value in direct.items():
            if isinstance(value, dict) and "value" in value:
                assert result[key]["value"] == value["value"], f"{mode}/{key}"
            else:
                assert result[key] == value, f"{mode}/{key}"


def test_reconcile_payload_covers_every_field(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.definitions.income_statement import INCOME_STATEMENT
    from reports.reconcile import EvidenceIdentity, ReconciliationStatus
    from services.report_statements import read_balance_sheet, read_income_statement

    cases = [
        (read_balance_sheet(db, 1, "2025-03-31", reconcile=True), BALANCE_SHEET, "balance_sheet"),
        (read_income_statement(db, 1, "2025-01-01", "2025-03-31", reconcile=True),
         INCOME_STATEMENT, "income_statement"),
    ]

    for result, fields, report_type in cases:
        payload = result["_reconciliation"]
        assert payload["report_type"] == report_type
        # 对账不比对 label=None 的内部辅助字段（如 _vat_net），其余字段一个不少。
        labeled_fields = [field for field in fields if field.label is not None]
        assert payload["summary"]["total"] == len(labeled_fields)
        for field in payload["fields"]:
            assert field["identity"] in EvidenceIdentity.VALUES, field["key"]
            if field["identity"] == EvidenceIdentity.SKIPPED:
                assert field["skip_reason"], f"{field['key']} 跳过但没写原因"
                assert field["sql_value"] is None
            else:
                assert field["sql_value"] is not None, f"{field['key']} 声称验证却没有 SQL 值"
                assert isinstance(field["matched"], bool)
        assert payload["summary"]["status"] in ReconciliationStatus.VALUES


def test_source_modes_match_engine_and_keep_balanced(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from crud.finance._snapshot import LedgerSnapshot
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.engine import ReportEngine
    from services.report_statements import read_balance_sheet

    for mode in ("invoice", "ledger", "both"):
        result = read_balance_sheet(db, 1, "2025-03-31", source_mode=mode)
        direct = ReportEngine().execute(
            BALANCE_SHEET, LedgerSnapshot(db, 1, bs_cutoff=_cutoff()), source_mode=mode)
        for key, value in direct.items():
            if isinstance(value, dict) and "value" in value:
                assert result[key]["value"] == value["value"], f"{mode}/{key}"
            else:
                assert result[key] == value, f"{mode}/{key}"
        assert result["balanced"] is True
        if mode == "both":
            assert isinstance(result["total_assets"], dict)


def test_trace_result_keeps_nested_readings(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from services.report_statements import read_balance_sheet

    result = read_balance_sheet(db, 1, "2025-03-31", trace=True)

    assert result["total_assets"]["value"] == EXPECTED_TOTAL_ASSETS
    assert result["balanced"] is True


def test_read_definition_is_the_primitive_for_cwbb(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from services.report_statements import StatementWindow, read_definition

    result = read_definition(
        db, 1, BALANCE_SHEET, StatementWindow(bs_cutoff=_cutoff()))

    assert result["total_assets"] == EXPECTED_TOTAL_ASSETS
    assert result["total_liabilities_and_equity"] == EXPECTED_TOTAL_ASSETS


def test_read_cash_flow_is_available_for_cwbb(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.reconcile import EvidenceIdentity
    from services.report_statements import read_cash_flow

    result = read_cash_flow(db, 1, "2025-01-01", "2025-03-31", reconcile=True)

    # 基线账没有银行流水或现金分类，净现金流为 0；关键是没有分录也不报 0 假平衡。
    assert result["net_cash_flow"] == 0
    payload = result["_reconciliation"]
    assert payload["report_type"] == "cash_flow"
    labeled_fields = [field for field in CASH_FLOW if field.label is not None]
    assert payload["summary"]["total"] == len(labeled_fields)
    for field in payload["fields"]:
        assert field["identity"] in EvidenceIdentity.VALUES, field["key"]
        if field["identity"] == EvidenceIdentity.SKIPPED:
            assert field["skip_reason"], f"{field['key']} 跳过但没写原因"

    confirmed = read_cash_flow(
        db, 1, "2025-01-01", "2025-03-31", confirmed_classification_only=True)
    assert "net_cash_flow" in confirmed


def test_invalid_source_mode_is_rejected(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from services.report_statements import read_balance_sheet

    with pytest.raises(BusinessError) as exc:
        read_balance_sheet(db, 1, "2025-03-31", source_mode="not_a_mode")

    assert exc.value.code == ErrorCode.VALIDATION_ERROR


def test_gap_check_flags_bank_and_inventory_without_ledger_rows():
    from services.report_statements import _collect_statement_gaps

    class Snap:
        def bank_transactions(self):
            return [object()]

        def stock_moves(self):
            return [object()]

        def trace_cum_dc_prefix(self, code):
            return Decimal("0"), Decimal("0"), []

    gaps = _collect_statement_gaps(Snap())

    assert {gap["code"] for gap in gaps} == {
        "bank_ledger_missing", "inventory_ledger_missing"}
    assert all(gap["next_action"] for gap in gaps)
    assert all(gap["fields"] for gap in gaps)


def test_gap_check_silent_when_ledger_has_rows():
    from services.report_statements import _collect_statement_gaps

    class Snap:
        def bank_transactions(self):
            return [object()]

        def stock_moves(self):
            return [object()]

        def trace_cum_dc_prefix(self, code):
            return Decimal("0"), Decimal("0"), [1]

    assert _collect_statement_gaps(Snap()) == []


def test_missing_ledger_raises_ledger_not_initialized(statement_reads_test_db):
    db, _accounts = statement_reads_test_db
    from services.report_statements import read_balance_sheet

    other = Account(id=2, name="无总账账套", code="statement_reads_no_ledger",
                    type="company", taxpayer_type_l3="small_scale",
                    urban_tax_rate_tier_l3="city")
    db.add(other)
    db.commit()

    with pytest.raises(BusinessError) as exc:
        read_balance_sheet(db, other.id, "2025-03-31")

    assert exc.value.code == ErrorCode.LEDGER_NOT_INITIALIZED

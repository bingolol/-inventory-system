"""#265 报送底稿混源：第三条对账 side（底稿行 vs DSL 字段）现役用例

底稿的资产负债表/现金流量表走 DSL，利润表走 legacy 直算；第三条 side 给同一张
官方底稿加与 DSL 的逐字段比对，差异只报不改真值。资产负债表与现金流量表两侧
同源，载荷必须标记 self_evident，不能冒充独立验证（reports/reconcile.py 的
reconcile_cwbb_draft，行次映射唯一真相源在 reports/cwbb_lines.py）。

本文件钉六件事：
1. 映射表防漂移：三张行次表行次连续、DSL 键必须存在于对应报表定义、
   缺口登记字段不得与定义冲突；
2. 正证——基线账（全部过账、主科目、无期初存货）底稿与 DSL 逐行一致，
   三表各官方可见列 mismatched_count == 0；现金流 22 行全部匹配但属于自证列，
   BS/IS 带 DSL 覆盖缺口 → partial_verified；
3. HTTP 侧——?reconcile=true 只追加 _reconciliation 键，底稿既有响应键
   逐键不变（只读第二意见的硬约束）；载荷用 #273 的 status/顶层计数；
4. 反证 A——BS 存货其中行的期初排除口径分歧（exclude_opening）：开一张
   opening_balance 凭证挂 1403，底稿行排除它、DSL 含它，比对必报该行差异，
   撤掉后绿；
5. 反证 B/C——现金流确认分类与未确认分类：对方科目 6601 的现金流水两侧同归
   CF06；无确认依据的银行流水不进金额、相关行转 pending，并带分类缺口告警；
6. draft 凭证口径一致——draft 费用凭证对快照、legacy 直查、DSL、对账 SQL
   一致不可见，底稿照常出数且行与 DSL 零差异；同凭证过账后两侧都含它。
   独立直查校验保留：两路真分歧时报错 data 带两侧利润总额与差异，
   文案指引检查未过账凭证。

对账框架既有用例在 tests/invariants/test_report_reconcile_264.py；
本文件只加不改，那里仅按 #265 新契约更新了 ESCAPE_HATCH 三条资产字段的
跳过断言（第二路径落地后不再跳过）。
"""
import pytest
from datetime import date, datetime
from decimal import Decimal

from account_codes import (
    ADMINISTRATIVE_EXPENSES,
    BANK_DEPOSITS,
    CASH_ON_HAND,
    FINANCIAL_EXPENSES,
    MAIN_BUSINESS_COST,
    MAIN_BUSINESS_INCOME,
    PAID_IN_CAPITAL,
    RAW_MATERIALS,
    SHORT_TERM_LOANS,
    ACCOUNTS_RECEIVABLE,
    VAT_OUTPUT,
)
from errors import BusinessError, ErrorCode
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.definitions.income_statement import INCOME_STATEMENT

# 基线账金额（与 test_report_reconcile_264.py 的 book 同一套数据）
CAPITAL = Decimal("100000")
LOAN = Decimal("5000")
SALE_TOTAL = Decimal("11300")
SALE_INCOME = Decimal("10000")
SALE_VAT = Decimal("1300")
COGS = Decimal("6000")
ADMIN_EXP = Decimal("2000")
# 反证用数据
OPENING_RM = Decimal("3000")     # 期初存货挂 1403（底稿排除、DSL 含）
BUSINESS_RM = Decimal("500")     # 正式采购挂 1403（两侧都含）
CF_TX_AMOUNT = Decimal("88")     # 手动现金流水（确认 CF06 vs 推断 CF05）
BANK_6603_AMOUNT = Decimal("66")  # 6603 银行流水（特判 CF06 vs 推断 CF05）
EXTRA_EXP = Decimal("800")       # 追加损益凭证金额（draft 不可见 / posted 两侧可见）

# #273 线上 summary 键集（#351 增 self_evident：这一列的第二意见是否与底稿同源）
_SUMMARY_KEYS = {"total", "verified", "matched", "mismatched",
                 "skipped", "all_matched", "status", "self_evident"}


def _day(day):
    return date(2026, 6, day)


def _ledger_account_id(db, ledger_id, code):
    from models_finance import LedgerAccount
    return db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).one()[0]


def _add_move(db, ledger_id, on_date, lines, *, source_type="sale", state="posted",
              name="MV", source_id=0):
    """直写一条凭证作为场景数据；lines 为 [(科目码, 借, 贷)]。

    形态与 tests/invariants/test_report_reconcile_264.py 的 _add_move 一致，
    另开 source_id 供「凭证指向流水实体」的确认分类场景。state 可传 'draft'——
    AccountMove.state 的列默认值，不需要为用例另开口子。
    """
    from models_finance import AccountMove, AccountMoveLine
    move = AccountMove(ledger_id=ledger_id, move_type="entry", date_l1=on_date,
                       source_type=source_type, source_id=source_id, name=name, state=state)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=_ledger_account_id(db, ledger_id, code),
            debit_l2=debit, credit_l2=credit, amount_residual_l2=debit or credit,
        ))
    db.flush()
    return move


@pytest.fixture
def ledger_id(db, bootstrap_db):
    from models import Account
    from models_finance import Ledger
    acc = db.query(Account).filter(Account.id == 1).one()
    return db.query(Ledger.id).filter(Ledger.code == acc.code).one()[0]


@pytest.fixture
def book(db, ledger_id):
    """基线账：凭证全部已过账、全部记在主科目、source_type 非空、无期初存货。"""
    _add_move(db, ledger_id, _day(1), [
        (BANK_DEPOSITS, CAPITAL, Decimal("0")),
        (PAID_IN_CAPITAL, Decimal("0"), CAPITAL),
    ], source_type="opening", name="BASE-CAP")
    _add_move(db, ledger_id, _day(2), [
        (BANK_DEPOSITS, LOAN, Decimal("0")),
        (SHORT_TERM_LOANS, Decimal("0"), LOAN),
    ], source_type="loan", name="BASE-LOAN")
    _add_move(db, ledger_id, _day(10), [
        (ACCOUNTS_RECEIVABLE, SALE_TOTAL, Decimal("0")),
        (MAIN_BUSINESS_INCOME, Decimal("0"), SALE_INCOME),
        (VAT_OUTPUT, Decimal("0"), SALE_VAT),
    ], source_type="sale", name="BASE-SALE")
    _add_move(db, ledger_id, _day(12), [
        (MAIN_BUSINESS_COST, COGS, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), COGS),
    ], source_type="sale", name="BASE-COGS")
    _add_move(db, ledger_id, _day(15), [
        (ADMINISTRATIVE_EXPENSES, ADMIN_EXP, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), ADMIN_EXP),
    ], source_type="expense", name="BASE-EXP")
    db.commit()
    return ledger_id


def _cwbb(db, report_type="monthly", report_date="2026-06-30"):
    """生成底稿 + 第三条 side 比对，返回 (report, recon_payload)。"""
    from crud.finance import generate_cwbb_xqykjzz
    from models import Account
    from reports.reconcile import reconcile_cwbb_draft
    account = db.query(Account).filter(Account.id == 1).one()
    report = generate_cwbb_xqykjzz(db, 1, report_type, report_date, account)
    payload = reconcile_cwbb_draft(db, 1, report, report_type)
    return report, payload


def _col(payload, statement, column):
    return payload[statement][column]


def _row(result, key):
    hits = [f for f in result["fields"] if f["key"] == key]
    assert len(hits) == 1, f"键 {key} 在载荷里出现 {len(hits)} 次，应为 1 次"
    return hits[0]


def _mismatches(result):
    return [(f["key"], f["engine_value"], f["sql_value"], f["diff"])
            for f in result["fields"] if not f["matched"] and not f["skipped"]]


class TestCwbbLineMappingTables:
    """映射表唯一真相源防漂移：键存在、行次连续、缺口登记不与定义冲突。"""

    def test_mapping_dsl_keys_exist_in_definitions(self):
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        bs_keys = {f.key for f in BALANCE_SHEET}
        is_keys = {f.key for f in INCOME_STATEMENT}
        cf_keys = {f.key for f in CASH_FLOW}
        for line in CWBB_BALANCE_SHEET_LINES:
            assert set(line.dsl_keys) <= bs_keys, f"BS 行 {line.line_no} 引用了定义里不存在的字段"
        for line in CWBB_INCOME_STATEMENT_LINES:
            assert set(line.dsl_keys) <= is_keys, f"IS 行 {line.line_no} 引用了定义里不存在的字段"
            assert set(line.missing_dsl) & is_keys == set(), \
                f"IS 行 {line.line_no} 的 missing_dsl 登记与定义冲突（字段其实存在）"
        for line in CWBB_CASH_FLOW_LINES:
            assert set(line.dsl_keys) <= cf_keys, f"CF 行 {line.line_no} 引用了定义里不存在的字段"

    def test_mapping_line_numbers_are_contiguous(self):
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        assert [l.line_no for l in CWBB_BALANCE_SHEET_LINES] == list(range(1, 54))
        assert [l.line_no for l in CWBB_INCOME_STATEMENT_LINES] == list(range(1, 33))
        assert [l.line_no for l in CWBB_CASH_FLOW_LINES] == list(range(1, 23))

    def test_draft_assembly_consumes_mapping_tables(self, db, book):
        """拼装输出逐行来自映射表：行次与行名同序一致，映射表与拼装不会各改各的。"""
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        report, _ = _cwbb(db)
        for statement, lines in (
            ("balance_sheet", CWBB_BALANCE_SHEET_LINES),
            ("income_statement", CWBB_INCOME_STATEMENT_LINES),
            ("cash_flow_statement", CWBB_CASH_FLOW_LINES),
        ):
            rows = report[statement]
            assert [r["line_no"] for r in rows] == [l.line_no for l in lines], statement
            assert [r["name"] for r in rows] == [l.name for l in lines], statement


class TestDraftReconcilePositive:
    """正证：两路径一致时三表各官方可见列零差异，状态与覆盖面可辨。"""

    def test_baseline_draft_matches_dsl_row_by_row(self, db, book):
        report, payload = _cwbb(db)

        assert len(report["balance_sheet"]) == 53
        assert len(report["income_statement"]) == 32
        assert len(report["cash_flow_statement"]) == 22

        for statement, columns in (
            ("balance_sheet", ("end", "start")),
            ("income_statement", ("period", "cumulative")),
            ("cash_flow_statement", ("period", "cumulative")),
        ):
            for column in columns:
                res = _col(payload, statement, column)
                assert res["summary"]["mismatched"] == 0, \
                    (statement, column, _mismatches(res))
                assert res["verified_count"] > 0
                assert res["summary"]["status"] in ("partial_verified", "all_verified_matched")
                assert res["summary"]["all_matched"] is True
                assert set(res["summary"]) == _SUMMARY_KEYS

        # BS：20 行官方固有无取数行跳过（no_dsl_field），第 13 行周转材料因 1411
        # 未建账转第四态跳过（not_applicable，#248），其余 32 行全部验证
        bs_end = _col(payload, "balance_sheet", "end")
        assert bs_end["summary"]["skipped"] == 21
        assert bs_end["summary"]["verified"] == 32
        assert bs_end["summary"]["status"] == "partial_verified"
        # #351：BS 两列的第二意见与底稿同源，比对通过不证明口径正确。
        # 这是一等事实，必须显式出现在载荷里（顶层与 summary 都有）。
        assert bs_end["self_evident"] is True
        assert bs_end["summary"]["self_evident"] is True
        assert "同源" in bs_end["self_evident_reason"]
        assert {f["skip_reason"] for f in bs_end["fields"] if f["skipped"]} == \
            {"no_dsl_field", "not_applicable"}
        turnover = _row(bs_end, "turnover_materials")
        assert turnover["skipped"] is True
        assert turnover["skip_reason"] == "not_applicable"
        assert turnover["sql_value"] is None

        # IS：#361 补齐 12 个字段后，无 DSL 对应的行从 16 降到 6（都是官方固有无取数行），
        # 另加 1 行 environmental_tax 缺口登记 + 3 行 draft_row_pending（基线账没有
        # 开办费/业务招待费/研究费用的费用单，底稿按待确认呈现，不填 0）→ 验证行数 15 → 21
        is_period = _col(payload, "income_statement", "period")
        assert is_period["summary"]["skipped"] == 11, _mismatches(is_period)
        assert is_period["summary"]["verified"] == 21
        assert is_period["summary"]["status"] == "partial_verified"
        skip_reasons = {f["key"]: f["skip_reason"] for f in is_period["fields"] if f["skipped"]}
        # 官方固有无取数行：6 行（营业税 + 投资收益 + 政府补助 + 坏账 + 两项无法收回/灾害）
        assert [key for key, reason in skip_reasons.items() if reason == "no_dsl_field"] == [
            "line_05", "line_20", "line_23", "line_25", "line_26", "line_27", "line_28"]
        assert _row(is_period, "education_surcharge_l1+local_education_surcharge_l1")["skip_reason"] == "partial_dsl_coverage"
        assert "environmental_tax" in _row(is_period, "education_surcharge_l1+local_education_surcharge_l1")["note"]
        # #361 交付面：12 个新字段不再因「DSL 无字段」被跳过
        for key in ("resource_tax", "land_appreciation_tax", "property_tax", "land_use_tax",
                    "vehicle_vessel_tax", "stamp_tax", "goods_repair", "advertising",
                    "interest_net_expense"):
            assert key not in skip_reasons, f'{key} 仍被跳过：{skip_reasons.get(key)}'

        # CF：22 行全部有 DSL 对应且全部验证 → 唯一全验证态
        for column in ("period", "cumulative"):
            cf = _col(payload, "cash_flow_statement", column)
            assert cf["summary"]["skipped"] == 0
            assert cf["summary"]["verified"] == 22
            assert cf["summary"]["status"] == "all_verified_matched", _mismatches(cf)

        # IS 仍走 legacy 直算，是独立第二意见；CF 已与底稿同走确认分类 DSL，必须标自证。
        for column in ("period", "cumulative"):
            is_leaf = _col(payload, "income_statement", column)
            assert is_leaf["self_evident"] is False
            assert is_leaf["summary"]["self_evident"] is False
            cf_leaf = _col(payload, "cash_flow_statement", column)
            assert cf_leaf["self_evident"] is True
            assert cf_leaf["summary"]["self_evident"] is True
            assert "同源" in cf_leaf["self_evident_reason"]

        # 具体行：两侧同值
        cap = _row(bs_end, "paid_in_capital")
        assert cap["engine_value"] == Decimal(str(CAPITAL)) and cap["sql_value"] == Decimal(str(CAPITAL))
        profit = _row(_col(payload, "income_statement", "period"), "net_profit")
        assert profit["engine_value"] == Decimal(str(SALE_INCOME - COGS - ADMIN_EXP))
        assert profit["sql_value"] == Decimal(str(SALE_INCOME - COGS - ADMIN_EXP))

    def test_annual_report_compares_cumulative_and_prior(self, db, book):
        """年报官方可见列为 累计+上年（本期列隐藏不比）：两列都出载荷且零差异。

        上年列（2025）在基线账无数据，两侧同 0；BS 仍比 期末+年初 两列。
        """
        _, payload = _cwbb(db, report_type="annual", report_date="2026-12-31")
        for statement, expected_columns in (
            ("balance_sheet", {"end", "start"}),
            ("income_statement", {"cumulative", "prior"}),
            ("cash_flow_statement", {"cumulative", "prior"}),
        ):
            assert set(payload[statement]) == expected_columns, statement
            for column, res in payload[statement].items():
                assert res["summary"]["mismatched"] == 0, (statement, column, _mismatches(res))
        prior = _col(payload, "income_statement", "prior")
        # 年报「上年」列比月报多验 3 行：上年期间没有费用单，底稿不会把开办费/
        # 业务招待费/研究费用标成 draft_row_pending，这三行按 DSL 值正常比对。
        assert prior["summary"]["verified"] == 24
        profit = _row(prior, "net_profit")
        assert profit["engine_value"] == 0.0 and profit["sql_value"] == 0.0
        cumulative = _col(payload, "income_statement", "cumulative")
        assert _row(cumulative, "net_profit")["engine_value"] == Decimal(str(SALE_INCOME - COGS - ADMIN_EXP))

    def test_display_calibers_are_declared_not_hidden(self, db, book):
        """展示口径进载荷 note：abs（第19行）与 negate（流出明细行）按映射表声明归一。"""
        _, payload = _cwbb(db)
        line19 = _row(_col(payload, "balance_sheet", "end"), "accumulated_depreciation")
        assert line19["matched"] is True
        assert "abs" in line19["note"], "第19行的 abs 展示口径必须在载荷里声明"
        cf = _col(payload, "cash_flow_statement", "period")
        cf03 = _row(cf, "CF03")
        assert "negate" in cf03["note"], "流出明细行的 negate 展示口径必须在载荷里声明"
        cf01 = _row(cf, "CF01")
        assert cf01["note"] == "", "流入明细行无展示变换，note 应为空"

    def test_draft_pnl_voucher_invisible_on_both_sides_no_block(self, db, book, ledger_id):
        """draft 费用凭证四条路径一致不可见：底稿照常出数，行与 DSL 零差异不含 draft。

        legacy income_statement 三处直查与快照侧同口径（只统计已过账凭证）后，
        draft 凭证对快照、独立直查、DSL、对账 SQL 一致不可见——独立直查校验
        不再被 draft 打爆，底稿行不吸收 draft，legacy 报表的费用明细待确认
        来源同样不收 draft 凭证。
        """
        from crud.finance import generate_income_statement
        from models import Account
        account = db.query(Account).filter(Account.id == 1).one()
        _, base = _cwbb(db)
        assert _col(base, "balance_sheet", "end")["summary"]["mismatched"] == 0

        savepoint = db.begin_nested()
        draft_move = _add_move(db, ledger_id, _day(25), [
            (ADMINISTRATIVE_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="expense", state="draft", name="DRAFT-EXP")
        db.flush()

        # 不再阻断：底稿正常生成，IS 行与 DSL 同值且都不含 draft
        _, payload = _cwbb(db)
        is_period = _col(payload, "income_statement", "period")
        assert is_period["summary"]["mismatched"] == 0, _mismatches(is_period)
        row = _row(is_period, "administrative_expenses")
        assert row["engine_value"] == Decimal(str(ADMIN_EXP)), "DSL 侧不应吸收 draft 凭证"
        assert row["sql_value"] == Decimal(str(ADMIN_EXP)), "底稿行不应吸收 draft 凭证"
        profit = _row(is_period, "net_profit")
        assert profit["engine_value"] == profit["sql_value"] == \
            float(SALE_INCOME - COGS - ADMIN_EXP)

        # legacy 直查路径自身也过 draft 不可见：利润表明细待确认来源不收 draft 凭证
        result = generate_income_statement(db, 1, "2026-06-01", "2026-06-30")
        unknown_moves = [u["move_id"] for u
                         in result["expense_details"]["unknown"][ADMINISTRATIVE_EXPENSES]]
        assert draft_move.id not in unknown_moves, "费用明细待确认来源不应吸收 draft 凭证"
        assert result["financial_detail_move_ids"] == [], "财务费用明细来源不应吸收 draft 凭证"

        savepoint.rollback()
        _, back = _cwbb(db)
        assert _col(back, "balance_sheet", "end")["summary"]["mismatched"] == 0

    def test_draft_bank_financial_voucher_invisible_in_legacy_direct_query(self, db, book, ledger_id):
        """draft 银行手续费凭证不进 legacy 财务费用直查：来源凭证、净额都不含它。

        _bank_financial_details 的 state 过滤单独验证：银行流水实体存在且
        draft 凭证指向它时，仍不得进财务费用确认明细。现金流量的流水口径
        是另一域的既有行为，这里只钉利润表直查，不生成底稿。
        """
        from crud.finance import generate_income_statement
        from models import BankAccount, BankTransaction
        bank = BankAccount(account_id=1, bank_name="draft 直查测试银行",
                           account_number="DRAFT-FIN", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        tx = BankTransaction(is_reversed=False, account_id=1, bank_account_id=bank.id, transaction_type="outflow",
                             amount_l1=EXTRA_EXP, balance_after_l4=Decimal("0"),
                             transaction_date_l1=datetime(2026, 6, 25, 9, 0, 0),
                             description="draft 手续费", flow_category_l2="operating")
        db.add(tx)
        db.flush()
        _add_move(db, ledger_id, _day(25), [
            (FINANCIAL_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="bank_entry", source_id=tx.id, state="draft", name="DRAFT-FIN")
        db.flush()

        result = generate_income_statement(db, 1, "2026-06-01", "2026-06-30")
        assert result["financial_detail_move_ids"] == [], "draft 银行凭证不应进财务费用来源"
        assert result["interest_net_expense"] == 0.0, "draft 银行凭证不应进利息净支出"
        assert result["financial_unclassified"] == 0.0, "draft 银行凭证不应改变未确认差额"

    def test_posted_pnl_voucher_reaches_both_sides(self, db, book, ledger_id):
        """同一笔费用凭证过账后两侧都含它：底稿行与 DSL 同值，零差异。"""
        _, base = _cwbb(db)
        assert _col(base, "income_statement", "period")["summary"]["mismatched"] == 0

        savepoint = db.begin_nested()
        _add_move(db, ledger_id, _day(26), [
            (ADMINISTRATIVE_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="expense", state="posted", name="POSTED-EXP")
        db.flush()

        _, payload = _cwbb(db)
        is_period = _col(payload, "income_statement", "period")
        assert is_period["summary"]["mismatched"] == 0, _mismatches(is_period)
        expected_admin = float(ADMIN_EXP + EXTRA_EXP)
        row = _row(is_period, "administrative_expenses")
        assert row["engine_value"] == expected_admin, "DSL 侧应吸收已过账凭证"
        assert row["sql_value"] == expected_admin, "底稿行应吸收已过账凭证"
        expected_profit = float(SALE_INCOME - COGS - ADMIN_EXP - EXTRA_EXP)
        profit = _row(is_period, "net_profit")
        assert profit["engine_value"] == profit["sql_value"] == expected_profit

        savepoint.rollback()
        _, back = _cwbb(db)
        assert _col(back, "income_statement", "period")["summary"]["mismatched"] == 0


class TestDraftReconcileHttpPayload:
    """HTTP 侧：?reconcile=true 只追加载荷键，底稿既有响应键逐键不变。"""

    @pytest.fixture
    def client(self, db, book, monkeypatch):
        from main import app
        import database
        from database import get_db
        from sqlalchemy.orm import sessionmaker
        from test_support.auth import test_auth_headers
        from test_support.http_client import IsolatedTestClient
        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.get_bind()))
        app.dependency_overrides[get_db] = lambda: db
        test_auth_headers(account_id=1, db=db)
        with IsolatedTestClient(
                app, token_provider=lambda: test_auth_headers(account_id=1, db=db)) as c:
            c.headers.update({"X-Operator": "user", "X-Account-ID": "1"})
            yield c
        app.dependency_overrides.clear()

    def test_reconcile_param_appends_payload_without_touching_report(self, client):
        plain = client.get("/api/financial-reports/cwbb-xqykjzz",
                           params={"report_type": "monthly", "date": "2026-06-30"})
        assert plain.status_code == 200, plain.text
        assert "_reconciliation" not in plain.json(), "未带 reconcile 参数时不应返回比对载荷"

        resp = client.get("/api/financial-reports/cwbb-xqykjzz",
                          params={"report_type": "monthly", "date": "2026-06-30",
                                  "reconcile": "true"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body) == set(plain.json()) | {"_reconciliation"}, "只许追加 _reconciliation 键"
        for key, value in plain.json().items():
            assert body[key] == value, f"既有响应键 {key} 被比对改写"

        recon = body["_reconciliation"]
        assert set(recon) == {"balance_sheet", "income_statement", "cash_flow_statement"}
        for statement, columns in (
            ("balance_sheet", ("end", "start")),
            ("income_statement", ("period", "cumulative")),
            ("cash_flow_statement", ("period", "cumulative")),
        ):
            for column in columns:
                leaf = recon[statement][column]
                assert leaf["report_type"] == f"cwbb_xqykjzz.{statement}@{column}"
                assert set(leaf["summary"]) == _SUMMARY_KEYS
                # #273 顶层计数控件并列可见，消费方不进 summary 也能判态
                assert leaf["verified_count"] == leaf["summary"]["verified"]
                assert leaf["skipped_count"] == leaf["summary"]["skipped"]
                for row in leaf["fields"]:
                    assert {"key", "label", "engine_value", "sql_value", "diff",
                            "matched", "skipped", "skip_reason", "note"} == set(row)

    def test_monthly_columns_and_hidden_prior(self, client):
        """官方可见列口径：月报比 本期+累计，上年列隐藏不比。"""
        resp = client.get("/api/financial-reports/cwbb-xqykjzz",
                          params={"report_type": "monthly", "date": "2026-06-30",
                                  "reconcile": "true"})
        recon = resp.json()["_reconciliation"]
        assert set(recon["balance_sheet"]) == {"end", "start"}
        assert set(recon["income_statement"]) == {"period", "cumulative"}
        assert set(recon["cash_flow_statement"]) == {"period", "cumulative"}


class TestDraftReconcileCounterEvidence:
    """反证：真实分歧源必报差异，撤掉后绿。没做反证不算落地。"""

    def test_bs_opening_exclusion_caliber_divergence_is_reported(self, db, book, ledger_id):
        """反证 A：期初排除口径分歧（cwbb 行 10-13 exclude_opening）必报差异。

        opening_balance 来源挂 1403：底稿存货其中行排除它、DSL 侧含它——
        这是底稿拼装里按行号特判的口径分支（:141 的 line_no not in (10,11,12,13)
        过滤），比对侧原样暴露不归一。撤掉后绿。
        """
        _, base = _cwbb(db)
        assert _col(base, "balance_sheet", "end")["summary"]["mismatched"] == 0

        savepoint = db.begin_nested()
        # 期初凭证挂 1403；再开一笔正式采购保证底稿行数值非 0（0 会被待确认清成 None）
        _add_move(db, ledger_id, date(2026, 1, 1), [
            (RAW_MATERIALS, OPENING_RM, Decimal("0")),
            (PAID_IN_CAPITAL, Decimal("0"), OPENING_RM),
        ], source_type="opening_balance", name="OPEN-RM")
        _add_move(db, ledger_id, _day(16), [
            (RAW_MATERIALS, BUSINESS_RM, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), BUSINESS_RM),
        ], source_type="purchase", name="BUY-RM")
        db.flush()

        _, payload = _cwbb(db)
        end_res = _col(payload, "balance_sheet", "end")
        assert end_res["summary"]["status"] == "mismatch_found", _mismatches(end_res)
        row = _row(end_res, "raw_materials")
        assert row["matched"] is False
        assert row["engine_value"] == Decimal(str(OPENING_RM + BUSINESS_RM)), "DSL 侧应含期初存货"
        assert row["sql_value"] == Decimal(str(BUSINESS_RM)), "底稿行应排除未分类历史期初"
        assert row["diff"] == Decimal(str(OPENING_RM))
        assert "期初" in row["note"], "口径分歧必须在 note 里点明不归一"
        # 年初列：底稿行数值为 0 被待确认清成 None → 不硬比（空不是 0），显式跳过
        start_res = _col(payload, "balance_sheet", "start")
        srow = _row(start_res, "raw_materials")
        assert srow["skipped"] is True and srow["skip_reason"] == "draft_row_pending"

        savepoint.rollback()
        _, back = _cwbb(db)
        assert _col(back, "balance_sheet", "end")["summary"]["mismatched"] == 0
        assert _col(back, "balance_sheet", "end")["summary"]["status"] == "partial_verified"

    def test_cf_confirmed_classification_is_shared_path(self, db, book, ledger_id):
        """确认分类的现金流水：底稿与 DSL 同归 CF06，比对零差异且标记自证。"""
        _, base = _cwbb(db)
        assert _col(base, "cash_flow_statement", "period")["summary"]["mismatched"] == 0

        savepoint = db.begin_nested()
        from models import CashFlowTransaction
        tx = CashFlowTransaction(account_id=1, type="outflow", amount_l1=CF_TX_AMOUNT,
                                 transaction_date_l1=datetime(2026, 6, 20, 12, 0, 0),
                                 description="缴纳税费", flow_category_l2="operating")
        db.add(tx)
        db.flush()
        _add_move(db, ledger_id, _day(20), [
            (ADMINISTRATIVE_EXPENSES, CF_TX_AMOUNT, Decimal("0")),
            (CASH_ON_HAND, Decimal("0"), CF_TX_AMOUNT),
        ], source_type="cash_flow", source_id=tx.id, name="CF-TX")
        db.flush()
        from crud.finance._snapshot import LedgerSnapshot
        from crud.finance.cash_flow_classifier import classify_confirmed_cash_flow
        check_sn = LedgerSnapshot(db, 1, bs_cutoff=datetime(2026, 6, 1),
                                 period_start=datetime(2026, 6, 1),
                                 period_end=datetime(2026, 6, 30, 23, 59, 59))
        from models_finance import AccountMove
        check_move = db.query(AccountMove).filter_by(name='CF-TX').one()
        assert check_move.source_type == 'cash_flow' and check_move.source_id == tx.id
        assert check_sn.has_ledger
        assert check_sn.ledger.id == ledger_id, (check_sn.ledger.id, ledger_id)
        assert check_sn.cutoff == datetime(2026, 6, 1)
        assert check_sn.window_end == datetime(2026, 6, 30, 23, 59, 59)
        from models_finance import AccountMoveLine, LedgerAccount
        matched_rows = db.query(AccountMove.id).join(
            AccountMoveLine, AccountMoveLine.move_id == AccountMove.id
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
        ).filter(
            LedgerAccount.ledger_id == ledger_id,
            AccountMove.state == 'posted',
            AccountMove.date_l1 <= datetime(2026, 6, 30, 23, 59, 59),
        ).count()
        assert matched_rows > 0, (ledger_id, check_move.ledger_id, check_move.date_l1, check_move.state)
        assert check_sn.source_account_codes('cash_flow', tx.id) == {ADMINISTRATIVE_EXPENSES, CASH_ON_HAND}, (
            check_sn.trace_row_count,
            [(row.source_type, row.source_id, row.code) for row in check_sn.iter_trace_rows()],
        )
        assert classify_confirmed_cash_flow(check_sn, tx) == 'CF06'

        _, payload = _cwbb(db)
        for column in ("period", "cumulative"):
            res = _col(payload, "cash_flow_statement", column)
            assert res["summary"]["mismatched"] == 0, (column, _mismatches(res))
            assert res["self_evident"] is True
            assert _row(res, "CF05")["matched"] is True
            row6 = _row(res, "CF06")
            assert row6["matched"] is True
            assert row6["engine_value"] == Decimal(str(CF_TX_AMOUNT)), row6
            assert row6["sql_value"] == Decimal(str(CF_TX_AMOUNT)), row6
            assert _row(res, "net_cash_flow")["matched"] is True
            assert _row(res, "ending_cash")["matched"] is True

        savepoint.rollback()
        _, back = _cwbb(db)
        assert _col(back, "cash_flow_statement", "period")["summary"]["mismatched"] == 0
        assert _col(back, "cash_flow_statement", "period")["self_evident"] is True

    def test_cf_unconfirmed_bank_flow_is_excluded_and_reported(self, db, book):
        """无确认依据的银行流水：不进金额，相关行 pending，分类缺口带来源。"""
        _, base = _cwbb(db)
        assert _col(base, "cash_flow_statement", "period")["summary"]["mismatched"] == 0

        savepoint = db.begin_nested()
        from models import BankAccount, BankTransaction
        bank = BankAccount(account_id=1, bank_name="对账测试银行",
                           account_number="RECON-6603", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        tx = BankTransaction(is_reversed=False, account_id=1, bank_account_id=bank.id,
                             transaction_type="outflow", amount_l1=BANK_6603_AMOUNT,
                             balance_after_l4=Decimal("0"),
                             transaction_date_l1=datetime(2026, 6, 21, 9, 0, 0),
                             description="缴纳税费手续费", flow_category_l2="operating")
        db.add(tx)
        db.flush()

        report, payload = _cwbb(db)
        res = _col(payload, "cash_flow_statement", "period")
        assert res["summary"]["mismatched"] == 0, _mismatches(res)
        assert res["self_evident"] is True
        for key in ("CF05", "CF06"):
            row = _row(res, key)
            assert row["skipped"] is True
            assert row["skip_reason"] == "draft_row_pending"
        issue = next(item for item in report["precheck"]["issues"]
                     if item["code"] == "cash_flow_classification_missing")
        assert any(str(source.get("entity_id", "")) == str(tx.id)
                   or str(source.get("id", "")) == str(tx.id)
                   or str(source.get("source_id", "")) == str(tx.id)
                   for source in issue["sources"]), (tx.id, issue["sources"])
        for line_no in (5, 6):
            row = next(item for item in report["cash_flow_statement"] if item["line_no"] == line_no)
            assert row["period_amount"] is None
            assert row["period_status"] == "pending"

        savepoint.rollback()
        back_report, back_payload = _cwbb(db)
        assert _col(back_payload, "cash_flow_statement", "period")["summary"]["mismatched"] == 0
        assert not any(item["code"] == "cash_flow_classification_missing"
                       for item in back_report["precheck"]["issues"])


class TestIncomeStatementInvalidEvidence:
    """独立直查校验的反证：两路真分歧必报，报错带两侧利润总额与差异。

    校验本身是 #265 定性的证据链一环（差异源即证据），不许删校验或绕过
    凑平；draft 凭证不再触发它（正证见 TestDraftReconcilePositive），
    这里钉它对真分歧仍然当场硬阻断且报错指向未过账凭证。
    """

    def test_profit_mismatch_error_carries_both_profits_and_diff(self, db, book, monkeypatch):
        """独立直查利润总额被替换成错误值时校验必报：data 含两数与差异，文案指引查未过账凭证。"""
        import crud.finance.income_statement as income_statement_module
        from crud.finance import generate_income_statement

        wrong_profit = Decimal("123.45")
        monkeypatch.setattr(income_statement_module, "_ledger_independent_profit",
                            lambda *args, **kwargs: wrong_profit)

        with pytest.raises(BusinessError) as exc_info:
            generate_income_statement(db, 1, "2026-06-01", "2026-06-30")
        err = exc_info.value
        assert err.code == ErrorCode.INCOME_STATEMENT_INVALID

        report_profit = Decimal(str(err.data["report_profit"]))
        independent_profit = Decimal(str(err.data["ledger_independent_profit"]))
        diff = Decimal(str(err.data["diff"]))
        assert report_profit == Decimal(SALE_INCOME - COGS - ADMIN_EXP), "data 应带快照侧利润总额"
        assert independent_profit == wrong_profit, "data 应带独立直查侧利润总额"
        assert diff == report_profit - independent_profit, "data 应带两侧差异"
        assert err.data["period"] == "2026-06-01 至 2026-06-30"

        # 文案指向证据：两个数、差异都进 message，指引检查未过账凭证
        assert str(err.data["report_profit"]) in err.message
        assert str(err.data["ledger_independent_profit"]) in err.message
        assert str(err.data["diff"]) in err.message
        # 标签与数值的映射钉死（模板占位符对调变异实证过会漏）：数值标反会把
        # 用户引向错误的排查方向
        assert f"快照利润总额 {err.data['report_profit']}" in err.message
        assert (f"总账独立直查利润总额 {err.data['ledger_independent_profit']}"
                in err.message)
        assert "未过账" in err.message
        assert "未过账" in err.ai_instruction

"""#264 报表双取数路径对账（ReportReconciliation）现役用例

对账机制跑两条互不复用的取数路径：
- DSL 侧：ReportEngine 经 LedgerSnapshot 在内存折叠取数；
- SQL 侧：reports.reconcile 从 Source 声明派生的独立直查（_sql_ledger_query 等）。

本文件钉五件事：
1. 正证——两路径一致时，逐字段 engine_value / sql_value / diff / matched 的语义成立；
2. 边界数据形状两侧同语义——草稿凭证两侧都看不见、同一金额过账后两侧都看得见；
   source_type 为 NULL 的已过账凭证两侧都保留（排除条件 IS NULL OR NOT IN 与
   快照侧 NULL→"" 同语义）；子科目挂账在前缀与非前缀字段下各按同一套展开取数；
3. HTTP 侧——?reconcile=true 的 _reconciliation 载荷可辨，且对账取值恒为 invoice 口径；
4. HTTP 侧——source_mode 三种口径的响应形态，以及非法取值必须被拒绝；
5. 验证状态——summary.status 四态判据（#273）：现金流量表 28 行全跳过必须报
   "unverified" 且 all_matched 为 False（未验证 ≠ 通过），部分验证报
   "partial_verified"，无跳过全匹配报 "all_verified_matched"，有差异报
   "mismatch_found"；顶层 verified_count/skipped_count 在载荷可见。

两路径的取数条件逐项对齐：state 一律只认 'posted'（快照 _load 与对账 SQL 同过滤），
source_type 的 NULL 三值逻辑在排除条件里显式 OR IS NULL 消掉，COMPOSITE 的
prefix_match 两侧同一套展开语义（engine 只在 cum 分支认 part.prefix_match）。
不动 RECONCILE_TOLERANCE、不 monkeypatch 判定函数、不加 skip/xfail。
"""
import pytest
from datetime import datetime
from decimal import Decimal

from utils import end_of_day
from utils.price import RECONCILE_TOLERANCE
from crud.finance._snapshot import LedgerSnapshot
from reports.engine import ReportEngine
from reports.reconcile import ReconciliationStatus, ReportReconciliation, values_for_reconcile
from reports.dsl import Field, Formula, LEDGER_BALANCE, LEDGER_CREDIT
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.definitions.income_statement import INCOME_STATEMENT
from account_codes import (
    ACCOUNTS_RECEIVABLE, ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS,
    MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, PAID_IN_CAPITAL, SHORT_TERM_LOANS,
    TAX_SURCHARGE_CITY_CONSTRUCTION, TAXES_AND_SURCHARGES_EXPENSE, VAT_OUTPUT,
)

# 报表观察窗口：资产负债表截止日 / 利润表期间
BS_DATE = datetime(2026, 6, 30)
PERIOD_START = datetime(2026, 6, 1)
PERIOD_END = BS_DATE

# 基线凭证金额，供断言直接引用
CAPITAL = Decimal("100000")
LOAN = Decimal("5000")
SALE_TOTAL = Decimal("11300")
SALE_INCOME = Decimal("10000")
SALE_VAT = Decimal("1300")
COGS = Decimal("6000")
ADMIN_EXP = Decimal("2000")
# 边界形状用例的凭证金额（未过账/过账对照共用同一笔，NULL source_type 独立取值）
UNPOSTED_AMOUNT = Decimal("800")
NULL_SOURCE_AMOUNT = Decimal("900")
SUB_SURCHARGE = Decimal("500")
SUB_INCOME = Decimal("700")
# 边界形状用例自建的子科目：6001 的子科目，账套清单里没有，仅存在于用例临时账本
SUB_INCOME_CODE = "600101"

# to_dict 的载荷字段集（HTTP 侧形状判据）
_PAYLOAD_KEYS = {"key", "label", "identity", "engine_value", "sql_value", "diff",
                 "matched", "skip_reason", "note"}

# summary 的键集：三个验证身份各自的计数并列给出（#376），
# 计数与 status 全部由字段身份派生，消费方不自己减。
_SUMMARY_KEYS = {"total",
                 "independent_verified", "independent_matched", "independent_mismatched",
                 "self_evident_verified", "self_evident_matched", "self_evident_mismatched",
                 "skipped", "mismatched", "all_matched", "status"}

# 三个身份的取值（HTTP 线上契约）
_IDENTITY_VALUES = {"independent", "self_evident", "skipped"}

# 无 skip 最小报表（#273 全验证场景）：两个字段都是 CUM 公式，对账侧全部可独立验证。
# 银行存款累计 = 实收资本 + 借款 - 结转成本 - 管理费用（book 基线账）。
MINI_REPORT = [
    Field("mini_bank", "银行存款", source=LEDGER_BALANCE([BANK_DEPOSITS]), visible=True),
    Field("mini_capital", "实收资本", source=LEDGER_CREDIT([PAID_IN_CAPITAL]), visible=True),
]
MINI_BANK_BALANCE = CAPITAL + LOAN - COGS - ADMIN_EXP


def _day(day):
    return datetime(2026, 6, day).date()


def _bs_snapshot(db):
    return LedgerSnapshot(db, account_id=1, bs_cutoff=end_of_day(BS_DATE))


def _is_snapshot(db):
    return LedgerSnapshot(db, account_id=1, bs_cutoff=end_of_day(PERIOD_END),
                          period_start=PERIOD_START, period_end=end_of_day(PERIOD_END))


def _ledger_account_id(db, ledger_id, code):
    from models_finance import LedgerAccount
    return db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).one()[0]


def _add_move(db, ledger_id, on_date, lines, *, source_type="sale", state="posted", name="MV"):
    """直写一条凭证作为场景数据；lines 为 [(科目码, 借, 贷)]。

    形态与 tests/unit/test_engine_period_close.post_manual_move 一致：绕过
    JournalEngine 布置数据，不改生产码。state 可传 'draft'——那正是
    AccountMove.state 的列默认值，不需要为用例另开口子。
    """
    from models_finance import AccountMove, AccountMoveLine
    move = AccountMove(ledger_id=ledger_id, move_type="entry", date_l1=on_date,
                       source_type=source_type, source_id=0, name=name, state=state)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=_ledger_account_id(db, ledger_id, code),
            debit_l2=debit, credit_l2=credit, amount_residual_l2=debit or credit,
        ))
    db.flush()
    return move


def _add_sub_account(db, ledger_id, code, name, account_type):
    """在用例临时账本里补一行子科目，供「子科目挂账」场景造数据。

    形态与 tests/integration/test_engine_ledger.py 的直接插行一致；仅测试库，
    不碰账套清单（account_codes.CHART_OF_ACCOUNTS）。
    """
    from models_finance import LedgerAccount
    row = LedgerAccount(ledger_id=ledger_id, code=code, name=name,
                        account_type=account_type)
    db.add(row)
    db.flush()
    return row


def _reconcile_bs(db, source_mode="invoice"):
    """资产负债表对账：与 routers/financial_reports.py 的 invoice 口径主链路同形。"""
    sn = _bs_snapshot(db)
    result = ReportEngine().execute(BALANCE_SHEET, sn, trace=False, source_mode=source_mode)
    recon = ReportReconciliation(db, sn, report_type="balance_sheet")
    return recon.reconcile(BALANCE_SHEET, values_for_reconcile(result, BALANCE_SHEET),
                           source_mode="invoice")


def _reconcile_is(db):
    sn = _is_snapshot(db)
    result = ReportEngine().execute(INCOME_STATEMENT, sn, trace=False)
    recon = ReportReconciliation(db, sn, report_type="income_statement")
    return recon.reconcile(INCOME_STATEMENT, values_for_reconcile(result, INCOME_STATEMENT))


def _field(result, key):
    """按字段键取 FieldReconciliation；不靠位置索引，避免排序漂移。"""
    hit = [f for f in result.fields if f.key == key]
    assert len(hit) == 1, f"字段 {key} 在对账结果里出现 {len(hit)} 次，应为 1 次"
    return hit[0]


def _mismatch_lines(res):
    return [(f.key, str(f.engine_value), str(f.sql_value), str(f.diff)) for f in res.mismatches()]


@pytest.fixture
def ledger_id(db, bootstrap_db):
    from models import Account
    from models_finance import Ledger
    acc = db.query(Account).filter(Account.id == 1).one()
    return db.query(Ledger.id).filter(Ledger.code == acc.code).one()[0]


@pytest.fixture
def book(db, ledger_id):
    """基线账：凭证全部已过账、全部记在主科目、source_type 非空。

    这套数据下两条取数路径应当逐项一致；反证用例在此之上再加一条数据。
    返回 ledger_id，供用例继续布置分歧数据。
    """
    # 实收资本 100000 存入银行
    _add_move(db, ledger_id, _day(1), [
        (BANK_DEPOSITS, CAPITAL, Decimal("0")),
        (PAID_IN_CAPITAL, Decimal("0"), CAPITAL),
    ], source_type="opening", name="BASE-CAP")
    # 短期借款 5000
    _add_move(db, ledger_id, _day(2), [
        (BANK_DEPOSITS, LOAN, Decimal("0")),
        (SHORT_TERM_LOANS, Decimal("0"), LOAN),
    ], source_type="loan", name="BASE-LOAN")
    # 销售：应收 11300 / 主营收入 10000 / 销项税 1300
    _add_move(db, ledger_id, _day(10), [
        (ACCOUNTS_RECEIVABLE, SALE_TOTAL, Decimal("0")),
        (MAIN_BUSINESS_INCOME, Decimal("0"), SALE_INCOME),
        (VAT_OUTPUT, Decimal("0"), SALE_VAT),
    ], source_type="sale", name="BASE-SALE")
    # 结转成本 6000
    _add_move(db, ledger_id, _day(12), [
        (MAIN_BUSINESS_COST, COGS, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), COGS),
    ], source_type="sale", name="BASE-COGS")
    # 管理费用 2000
    _add_move(db, ledger_id, _day(15), [
        (ADMINISTRATIVE_EXPENSES, ADMIN_EXP, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), ADMIN_EXP),
    ], source_type="expense", name="BASE-EXP")
    db.commit()
    return ledger_id


class TestReconcileSemantics:
    """正证：两路径一致时逐字段语义成立（不是只断言 to_dict 非空）。"""

    def test_balance_sheet_field_values_and_diff_semantics(self, db, book):
        res = _reconcile_bs(db)

        assert res.report_type == "balance_sheet"
        for f in res.fields:
            assert f.identity in _IDENTITY_VALUES, f"{f.key} 身份取值不在契约里"
            if f.skipped:
                assert f.sql_value is None, f"{f.key} 跳过时 sql_value 必须为 None"
                assert f.diff is None, f"{f.key} 跳过项不产生数值差异"
                assert f.matched is False, f"{f.key} 「没验证」不是「匹配」"
                assert f.skip_reason, f"{f.key} 跳过项必须给出 skip_reason"
            else:
                assert f.sql_value is not None, f"{f.key} 有第二意见必须有 SQL 侧取值"
                assert f.diff == f.engine_value - f.sql_value, f"{f.key} diff 口径错"
                assert f.matched == (abs(f.diff) < RECONCILE_TOLERANCE), f"{f.key} matched 判定错"
                assert not f.skip_reason, f"{f.key} 非跳过不应带 skip_reason"

        assert res.mismatched_count == 0, _mismatch_lines(res)
        # BS 有独立验证也有跳过，所以不是「全部独立验证」
        assert res.all_matched is False
        assert res.status == "partial_verified"

        # 具体数值：主科目已过账数据两路径读到同一个数
        for key, expected in (("paid_in_capital", CAPITAL),
                              ("short_term_borrowings", LOAN),
                              ("accounts_receivable", SALE_TOTAL)):
            f = _field(res, key)
            assert f.label, f"{key} 应有报表行名"
            assert f.engine_value == expected, f"{key} DSL 侧取值不符"
            assert f.sql_value == expected, f"{key} SQL 侧取值不符"
            assert f.diff == Decimal("0"), f"{key} 一致时 diff 必须为 0"
            assert f.matched is True

        # 跳过项分类与原因可辨
        assert _field(res, "total_assets").skip_reason == "aggregation"
        # label=None 的内部辅助字段不进对账结果（_vat_net / _opening_retained 都是）
        assert all(f.label for f in res.fields), "对账结果不应出现 label 为空的字段"
        absent = {"_vat_net", "_opening_retained"} - {f.key for f in res.fields}
        assert absent == {"_vat_net", "_opening_retained"}, "label=None 字段应全部不进对账"
        # 跳过的字段数与报表定义里 SUM_FIELDS 行数一致，不能漏比；
        # 现金/银行/存货已是普通总账取数，走独立 SQL 第二路径，不再跳过
        assert res.skipped_count == sum(
            1 for f in BALANCE_SHEET
            if f.label is not None and f.source.formula == Formula.SUM_FIELDS)
        for hatch_key in ("ending_cash", "ending_bank", "inventory"):
            hatch = _field(res, hatch_key)
            assert not hatch.skipped, f"{hatch_key} 已登记等价 SQL 第二路径，不应跳过"
            assert hatch.matched is True, f"{hatch_key} 基线账两路径应一致"
            assert hatch.sql_value == hatch.engine_value, f"{hatch_key} 两侧取值应相同"

        s = res.to_dict()["summary"]
        # 三个身份各自计数，合起来等于总数——不靠调用方自己减
        assert (s["independent_verified"] + s["self_evident_verified"] + s["skipped"]
                == s["total"])
        assert (s["independent_matched"] + s["independent_mismatched"]
                == s["independent_verified"])
        assert s["mismatched"] == s["independent_mismatched"] + s["self_evident_mismatched"]
        assert s["all_matched"] is False
        # BS 有跳过 → 独立验证覆盖不全 → 部分验证态
        assert s["status"] == "partial_verified"

    def test_balance_sheet_reconciles_declared_internal_fields(self, db, book):
        """定义里声明过的下划线字段（如 _ap_credit_part）必须带真值进对账。

        它们是报表字段而不是接口附加元字段；被当元字段剔掉的话，对账侧会比出假差异。
        """
        res = _reconcile_bs(db)
        internal = _field(res, "_ap_credit_part")
        assert internal.sql_value is not None and not internal.skipped
        assert internal.engine_value == Decimal("0")
        assert internal.matched is True

    def test_income_statement_field_values_and_diff_semantics(self, db, book):
        res = _reconcile_is(db)

        assert res.report_type == "income_statement"
        for f in res.fields:
            assert f.identity in _IDENTITY_VALUES
            if f.skipped:
                assert f.sql_value is None and f.diff is None
                assert f.matched is False, "「没验证」不是「匹配」"
                assert f.skip_reason
            else:
                assert f.diff == f.engine_value - f.sql_value, f"{f.key} diff 口径错"
                assert f.matched == (abs(f.diff) < RECONCILE_TOLERANCE), f"{f.key} matched 判定错"

        assert res.mismatched_count == 0, _mismatch_lines(res)

        # 期间净额与 COMPOSITE 两条公式都真跑到了，且两侧同值
        for key, expected in (("cost_of_goods_sold", COGS),
                              ("administrative_expenses", ADMIN_EXP),
                              ("revenue", SALE_INCOME)):
            f = _field(res, key)
            assert f.engine_value == expected, f"{key} DSL 侧期间取值不符"
            assert f.sql_value == expected, f"{key} SQL 侧期间取值不符"
            assert f.diff == Decimal("0") and f.matched is True

        assert _field(res, "net_profit").skip_reason == "aggregation"
        # 税基利润走独立 SQL 前缀聚合重算，不再标记 skipped；两侧同值且计入独立验证
        tax_base = _field(res, "gross_profit_total")
        assert tax_base.skipped is False and tax_base.skip_reason == ""
        assert tax_base.identity == "independent"
        assert tax_base.sql_value == tax_base.engine_value
        assert tax_base.matched is True


class TestReconcileDataShapes:
    """边界数据形状下两路径同语义：本票修掉 state 与 source_type NULL 的取数缝隙后，
    这些形状不再构成分歧源；每条用例把形状钉在两侧同值上，防任一侧过滤单独漂移。"""

    def test_unposted_move_invisible_to_both_paths_on_balance_sheet(self, db, book):
        """草稿凭证两侧都看不见：不进报表数值，对账不报分歧。

        快照 _load 与对账 SQL 同按 state='posted' 取数，state='draft'（该列默认值）
        的凭证从两条路径一致地排除——未过账凭证按状态归位，而不是只被 SQL 侧看见。
        数据用 SAVEPOINT 撤销，不对真相源表发 DELETE/UPDATE。
        """
        clean = _field(_reconcile_bs(db), "short_term_borrowings")
        assert clean.matched is True and clean.engine_value == LOAN

        savepoint = db.begin_nested()
        _add_move(db, book, _day(20), [
            (BANK_DEPOSITS, UNPOSTED_AMOUNT, Decimal("0")),
            (SHORT_TERM_LOANS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="loan", state="draft", name="DRAFT-LOAN")

        f = _field(_reconcile_bs(db), "short_term_borrowings")
        assert f.matched is True, "草稿凭证两侧都看不见，不应报不匹配"
        assert f.engine_value == LOAN, "报表数值不应包含未过账凭证"
        assert f.sql_value == LOAN, "SQL 侧同按 state='posted' 取数"
        assert f.diff == Decimal("0")
        assert not f.skipped

        res = _reconcile_bs(db)
        assert res.mismatched_count == 0, _mismatch_lines(res)
        assert res.status == "partial_verified"

        savepoint.rollback()

        back = _field(_reconcile_bs(db), "short_term_borrowings")
        assert back.matched is True, "撤掉草稿数据后同一用例保持绿"
        assert back.diff == Decimal("0")
        assert back.engine_value == LOAN
        assert _reconcile_bs(db).mismatched_count == 0

    def test_posted_counterpart_visible_to_both_paths_on_balance_sheet(self, db, book):
        """正对照：同一笔金额 state='posted' 后两侧都含它。

        证明 state 过滤不是把数据弄丢，而是按状态归位——与上一条草稿用例配对。
        """
        savepoint = db.begin_nested()
        _add_move(db, book, _day(20), [
            (BANK_DEPOSITS, UNPOSTED_AMOUNT, Decimal("0")),
            (SHORT_TERM_LOANS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="loan", state="posted", name="POSTED-LOAN")

        f = _field(_reconcile_bs(db), "short_term_borrowings")
        assert f.matched is True
        assert f.engine_value == LOAN + UNPOSTED_AMOUNT, "DSL 侧应含已过账凭证"
        assert f.sql_value == LOAN + UNPOSTED_AMOUNT, "SQL 侧应含已过账凭证"
        assert f.diff == Decimal("0")

        savepoint.rollback()

        assert _field(_reconcile_bs(db), "short_term_borrowings").engine_value == LOAN
        assert _reconcile_bs(db).mismatched_count == 0

    def test_unposted_move_invisible_to_both_paths_on_income_statement(self, db, book):
        """同一状态归位在利润表侧（PERIOD_NET + 期间过滤）同样成立。"""
        assert _field(_reconcile_is(db), "administrative_expenses").matched is True

        savepoint = db.begin_nested()
        _add_move(db, book, _day(25), [
            (ADMINISTRATIVE_EXPENSES, UNPOSTED_AMOUNT, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="expense", state="draft", name="DRAFT-EXP")

        f = _field(_reconcile_is(db), "administrative_expenses")
        assert f.matched is True
        assert f.engine_value == ADMIN_EXP, "利润表数值不应包含未过账凭证"
        assert f.sql_value == ADMIN_EXP
        assert f.diff == Decimal("0")

        res = _reconcile_is(db)
        assert res.mismatched_count == 0, _mismatch_lines(res)

        savepoint.rollback()

        assert _field(_reconcile_is(db), "administrative_expenses").matched is True
        assert _reconcile_is(db).mismatched_count == 0

    def test_posted_counterpart_visible_to_both_paths_on_income_statement(self, db, book):
        """正对照：同一笔金额过账后利润表两侧都含它。"""
        savepoint = db.begin_nested()
        _add_move(db, book, _day(25), [
            (ADMINISTRATIVE_EXPENSES, UNPOSTED_AMOUNT, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="expense", state="posted", name="POSTED-EXP")

        f = _field(_reconcile_is(db), "administrative_expenses")
        assert f.matched is True
        assert f.engine_value == ADMIN_EXP + UNPOSTED_AMOUNT
        assert f.sql_value == ADMIN_EXP + UNPOSTED_AMOUNT
        assert f.diff == Decimal("0")

        savepoint.rollback()

        assert _reconcile_is(db).mismatched_count == 0

    def test_null_source_type_kept_by_both_paths_on_income_statement(self, db, book):
        """source_type 为 NULL 的已过账凭证两侧同语义：都保留，不比出假差异。

        快照侧把 NULL 归一为 ""（sm or ""）保留，旧 helpers 的 _lp 同为
        IS NULL OR NOT IN；SQL 侧 NOT IN 对 NULL 按三值逻辑求 NULL 会整行丢弃，
        排除条件显式 OR IS NULL 对齐。exclude 口径正是两路径曾相反的分歧点。
        """
        savepoint = db.begin_nested()
        _add_move(db, book, _day(21), [
            (ADMINISTRATIVE_EXPENSES, NULL_SOURCE_AMOUNT, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), NULL_SOURCE_AMOUNT),
        ], source_type=None, state="posted", name="NULL-SRC")

        f = _field(_reconcile_is(db), "administrative_expenses")
        assert f.matched is True, "source_type=NULL 的凭证两路径同保留，不应报不匹配"
        assert f.engine_value == ADMIN_EXP + NULL_SOURCE_AMOUNT, "DSL 侧应保留 NULL source_type 凭证"
        assert f.sql_value == ADMIN_EXP + NULL_SOURCE_AMOUNT, "SQL 侧应同保留，不得按三值逻辑丢弃"
        assert f.diff == Decimal("0")
        assert not f.skipped

        res = _reconcile_is(db)
        assert res.mismatched_count == 0, _mismatch_lines(res)

        savepoint.rollback()

        assert _field(_reconcile_is(db), "administrative_expenses").engine_value == ADMIN_EXP
        assert _reconcile_is(db).mismatched_count == 0

    def test_subaccount_posting_matches_across_prefix_expansion(self, db, book):
        """子科目挂账（640302）时 period_profit 两侧同一套前缀语义，读数一致。

        税金及附加明细记在子科目（640302）是标准账法（engine_journal 的
        6403xx 映射、tax_declaration_commands 的计提都落在子科目）：period_profit
        的 DSL 侧用 trace_cum_dc_prefix 覆盖 6403%，SQL 侧 _sql_ledger_query 对
        prefix_match 的 part 同样按 LIKE '6403%' 展开——两侧都吃进子科目明细，
        子科目挂账不比出假差异。
        """
        savepoint = db.begin_nested()
        _add_move(db, book, _day(18), [
            (TAX_SURCHARGE_CITY_CONSTRUCTION, SUB_SURCHARGE, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), SUB_SURCHARGE),
        ], source_type="tax_surcharge", name="SUB-SURCHARGE")

        expected = SALE_INCOME - COGS - ADMIN_EXP - SUB_SURCHARGE
        f = _field(_reconcile_bs(db), "period_profit")
        assert f.matched is True, "子科目挂账两侧都按前缀展开，不应报差异"
        # DSL 侧前缀匹配吃进 640302，费用增加 → 利润减少
        assert f.engine_value == expected, "DSL 侧应把 640302 明细折进 period_profit"
        assert f.sql_value == expected, "SQL 侧应按前缀语义吃进 640302 明细"
        assert f.diff == Decimal("0")
        assert not f.skipped

        res = _reconcile_bs(db)
        assert res.mismatched_count == 0, _mismatch_lines(res)

        savepoint.rollback()

        back = _field(_reconcile_bs(db), "period_profit")
        assert back.matched is True, "撤掉子科目数据后同一用例必须保持绿"
        assert back.diff == Decimal("0")
        assert back.engine_value == SALE_INCOME - COGS - ADMIN_EXP

    def test_main_code_posting_keeps_both_paths_consistent(self, db, book):
        """正对照：同一笔金额记在主科目 6403 本身时两路径一致。

        与上一条配对，证明分歧来自「子科目 vs 主科目」的匹配方式之差，
        而不是对账机制本身读不到损益科目。
        """
        savepoint = db.begin_nested()
        _add_move(db, book, _day(19), [
            (TAXES_AND_SURCHARGES_EXPENSE, SUB_SURCHARGE, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), SUB_SURCHARGE),
        ], source_type="tax_surcharge", name="MAIN-SURCHARGE")

        expected = SALE_INCOME - COGS - ADMIN_EXP - SUB_SURCHARGE
        f = _field(_reconcile_bs(db), "period_profit")
        assert f.engine_value == expected
        assert f.sql_value == expected
        assert f.matched is True
        assert f.diff == Decimal("0")

        savepoint.rollback()
        assert _reconcile_bs(db).mismatched_count == 0

    def test_non_prefix_composite_keeps_exact_match_on_subaccount_posting(self, db, book):
        """prefix_match=False 的 COMPOSITE 字段在子科目挂账时两侧都不吸收该明细。

        收入明细挂在子科目 600101（用例自建的 6001 子科目）时：IS revenue 的
        parts 未开 prefix_match，engine 按精确编码取数看不见它，SQL 侧同样必须
        精确匹配——若前缀展开泄漏进非前缀 part，sql_value 会多出该笔、当场红。
        同一笔在 BS 侧 period_profit（prefix_match=True）则两侧都按 6001% 展开
        读进利润，作为「子科目数据两条路径都可见」的正对照，排除数据本身造不出来的可能。
        """
        savepoint = db.begin_nested()
        _add_sub_account(db, book, SUB_INCOME_CODE, "主营业务收入-A产品", "income")
        _add_move(db, book, _day(16), [
            (BANK_DEPOSITS, SUB_INCOME, Decimal("0")),
            (SUB_INCOME_CODE, Decimal("0"), SUB_INCOME),
        ], source_type="sale", name="SUB-INCOME")

        # 反证主体：非前缀 COMPOSITE 字段两侧读数都停在主科目精确匹配
        f = _field(_reconcile_is(db), "revenue")
        assert f.engine_value == SALE_INCOME, "engine 对未开 prefix_match 的 part 应按精确编码取数"
        assert f.sql_value == SALE_INCOME, "SQL 侧同样应精确匹配，不得吸收子科目明细"
        assert f.matched is True and f.diff == Decimal("0")

        # 正对照：同一笔子科目明细，前缀字段两侧都读得到
        p = _field(_reconcile_bs(db), "period_profit")
        expected_profit = SALE_INCOME - COGS - ADMIN_EXP + SUB_INCOME
        assert p.engine_value == expected_profit, "DSL 侧应按前缀吃进 600101 明细"
        assert p.sql_value == expected_profit, "SQL 侧应按前缀吃进 600101 明细"
        assert p.matched is True and p.diff == Decimal("0")

        assert _reconcile_is(db).mismatched_count == 0, _mismatch_lines(_reconcile_is(db))
        assert _reconcile_bs(db).mismatched_count == 0

        savepoint.rollback()

        assert _field(_reconcile_is(db), "revenue").engine_value == SALE_INCOME
        assert _reconcile_is(db).mismatched_count == 0
        assert _reconcile_bs(db).mismatched_count == 0


class TestReconcileVerificationStatus:
    """验证身份与状态判据（#376）：三种身份各自有身份，状态由身份派生。

    票面缺陷（两代）：
    - 初代 all_matched = (mismatched == 0) 在空集上是空洞真——现金流 28 行全跳过
      时 verified_count == 0，all_matched 仍为 True；
    - 二代用 verified_count = total − skipped 把「自证」也算成已验证，靠前端读
      布尔补救；「验证了几项」仍由调用方自己减。
    现在：每个字段带一个身份（独立/自证/跳过），计数与 status 全部由身份派生：
    - all_matched = 全部字段独立验证且全部匹配（跳过的、自证的都不算）；
    - status 五态，判据见 ReconciliationStatus docstring；
    - 载荷并列给出三个身份的计数，消费方不自己减、不自己补。
    """

    def test_cash_flow_all_skipped_is_unverified_and_not_all_matched(self, db, book):
        """零验证态：现金流 28 行全跳过 → status=unverified，all_matched 不得为 True。"""
        sn = _is_snapshot(db)
        engine_result = ReportEngine().execute(CASH_FLOW, sn, trace=False)
        res = ReportReconciliation(db, sn, report_type="cash_flow").reconcile(
            CASH_FLOW, values_for_reconcile(engine_result, CASH_FLOW))

        # 票面现场：28 个可见字段全部跳过，独立验证数为 0
        assert res.total_count == 28, \
            f"现金流定义应为 28 个参与对账的字段，实际 {res.total_count}"
        assert res.skipped_count == 28
        assert res.independent_count == 0
        assert res.self_evident_count == 0
        assert all(f.skipped for f in res.fields)
        assert {f.key for f in res.fields if f.skip_reason == "opening"} == {"beginning_cash"}
        assert {f.skip_reason for f in res.fields} == {"classifier", "aggregation", "opening"}

        # 状态判定：未验证，且兼容布尔不得再报「全匹配」
        assert res.status == "unverified"
        assert res.all_matched is False, "零验证是空洞全匹配，不得与全通过同形（#273）"

        payload = res.to_dict()
        assert payload["summary"]["status"] == "unverified"
        assert payload["summary"]["all_matched"] is False
        assert payload["summary"]["independent_verified"] == 0
        # 顶层计数并列：消费方不进 summary 也能判出零验证
        assert payload["independent_verified"] == 0
        assert payload["self_evident_verified"] == 0
        assert payload["skipped_count"] == 28

    def test_partial_verification_reports_partial_verified(self, db, book):
        """部分验证态：BS/IS 有独立验证也有跳过，全匹配 → partial_verified。

        all_matched 现在只表示「全部字段独立验证且全部匹配」，所以部分验证时
        为 False：布尔不再是「验证过的地方没差异」，覆盖面缺口由 status 承担。
        """
        for res in (_reconcile_bs(db), _reconcile_is(db)):
            assert res.independent_count > 0
            assert res.skipped_count > 0
            assert res.mismatched_count == 0, _mismatch_lines(res)
            assert res.status == "partial_verified"
            assert res.all_matched is False, "独立验证覆盖不全时不得报「全匹配」"

            payload = res.to_dict()
            assert payload["summary"]["status"] == "partial_verified"
            assert payload["independent_verified"] == res.independent_count
            assert payload["skipped_count"] == res.skipped_count
            # 三个身份合起来等于总数：调用方不用自己减
            assert (payload["summary"]["independent_verified"]
                    + payload["summary"]["self_evident_verified"]
                    + payload["summary"]["skipped"]) == payload["summary"]["total"]

    def test_full_verification_reports_all_verified_matched(self, db, book):
        """全验证态：无 skip 字段集全部匹配 → all_verified_matched，唯一通过态。"""
        sn = _bs_snapshot(db)
        engine_result = ReportEngine().execute(MINI_REPORT, sn, trace=False)
        res = ReportReconciliation(db, sn, report_type="mini_report").reconcile(
            MINI_REPORT, values_for_reconcile(engine_result, MINI_REPORT))

        assert res.total_count == 2
        assert res.skipped_count == 0
        assert res.independent_count == 2
        assert res.self_evident_count == 0
        bank = _field(res, "mini_bank")
        capital = _field(res, "mini_capital")
        assert bank.sql_value == MINI_BANK_BALANCE and bank.matched is True
        assert capital.sql_value == CAPITAL and capital.matched is True

        assert res.status == "all_verified_matched"
        assert res.all_matched is True
        payload = res.to_dict()
        assert payload["summary"]["status"] == "all_verified_matched"
        assert payload["summary"]["all_matched"] is True
        assert payload["independent_verified"] == 2 and payload["skipped_count"] == 0

    def test_mismatch_reports_mismatch_found_regardless_of_coverage(self, db, book):
        """差异态：任一已验证字段不匹配 → mismatch_found，不得混进 partial_verified。

        取舍补位：折进 partial_verified 会把真实差异当「部分验证、暂无问题」
        benign 展示，重演本票要修的歧义藏问题；折进 all_verified_matched 则与
        all_matched=False 矛盾。差异是比覆盖面更严重的信号，单列一态。
        """
        sn = _bs_snapshot(db)
        divergent = {"mini_bank": float(MINI_BANK_BALANCE + 1), "mini_capital": float(CAPITAL)}
        res = ReportReconciliation(db, sn, report_type="mini_report").reconcile(
            MINI_REPORT, divergent)

        assert res.independent_count == 2
        assert res.mismatched_count == 1
        assert [f.key for f in res.mismatches()] == ["mini_bank"]
        assert res.status == "mismatch_found"
        assert res.all_matched is False
        assert res.to_dict()["summary"]["status"] == "mismatch_found"

    def test_self_evident_only_column_is_not_a_pass(self, db, book):
        """全自证列：全部字段都自证且匹配 → self_evident_only，不是「对账通过」。

        这一态是本票要修的病灶：两侧同源时比对通过只说明展示层映射与精度没错，
        不能证明口径对。它既不是 unverified（确实比过了），也不是
        all_verified_matched（没有独立验证）。
        """
        sn = _bs_snapshot(db)
        # 用库存字段构造全自证列：STOCK_MOVES 的两侧共用同一份聚合函数
        from reports.dsl import Field, STOCK_MOVES
        self_evident_report = [
            Field("stock_only", "存货（库存流水口径）", source=STOCK_MOVES(), visible=True),
        ]
        engine_result = ReportEngine().execute(self_evident_report, sn, trace=False)
        res = ReportReconciliation(db, sn, report_type="stock_only").reconcile(
            self_evident_report, values_for_reconcile(engine_result, self_evident_report))

        assert res.total_count == 1
        assert res.independent_count == 0
        assert res.self_evident_count == 1
        assert res.skipped_count == 0
        assert res.status == "self_evident_only"
        assert res.all_matched is False, "全自证不是「全部独立验证」"
        field = _field(res, "stock_only")
        assert field.self_evident is True
        assert "同源" in field.note, "自证字段必须写明为什么同源"
        payload = res.to_dict()
        assert payload["self_evident_verified"] == 1
        assert payload["independent_verified"] == 0
        assert payload["summary"]["status"] == "self_evident_only"

    def test_self_evident_mismatch_still_counts_as_mismatch(self, db, book):
        """自证抓到的差异同样是真差异：自证态也要报 mismatch_found。

        自证比对抓的是展示层映射错与精度差，这些是真实缺陷；把它当成
        「反正同源，差异不算」会把真错静默掉。
        """
        sn = _bs_snapshot(db)
        from reports.dsl import Field, STOCK_MOVES
        self_evident_report = [
            Field("stock_only", "存货（库存流水口径）", source=STOCK_MOVES(), visible=True),
        ]
        engine_result = ReportEngine().execute(self_evident_report, sn, trace=False)
        divergent = {"stock_only": float(engine_result["stock_only"]) + 100}
        res = ReportReconciliation(db, sn, report_type="stock_only").reconcile(
            self_evident_report, divergent)

        assert res.self_evident_count == 1
        assert res.self_evident_mismatched_count == 1
        assert res.status == "mismatch_found", "自证差异不得被当成「只是自证」放过"
        assert res.all_matched is False

    def test_skipped_field_is_never_matched(self, db, book):
        """跳过字段的 matched 恒为 False：「没验证」不许与「匹配」同形。"""
        res = _reconcile_bs(db)
        skipped = [f for f in res.fields if f.skipped]
        assert skipped, "BS 应有跳过字段"
        for f in skipped:
            assert f.matched is False
            assert f.diff is None
            assert f.engine_value is not None, "主路径确实算出了值，不能抹掉"
            assert f.skip_reason

    def test_counts_are_derived_not_declared(self, db, book):
        """计数只能由字段身份派生：手工构造的字段集与属性计数必须一致。"""
        from reports.reconcile import (
            EvidenceIdentity, FieldReconciliation, ReconciliationResult,
        )
        fields = [
            FieldReconciliation(key="a", label="A", engine_value=Decimal("1"),
                                sql_value=Decimal("1"), diff=Decimal("0"), matched=True,
                                identity=EvidenceIdentity.INDEPENDENT),
            FieldReconciliation(key="b", label="B", engine_value=Decimal("1"),
                                sql_value=Decimal("1"), diff=Decimal("0"), matched=True,
                                identity=EvidenceIdentity.SELF_EVIDENT),
            FieldReconciliation(key="c", label="C", engine_value=Decimal("1"),
                                sql_value=None, diff=None, matched=False,
                                identity=EvidenceIdentity.SKIPPED,
                                skip_reason="opening"),
        ]
        res = ReconciliationResult(report_type="mini", fields=fields)
        assert res.total_count == 3
        assert res.independent_count == 1
        assert res.self_evident_count == 1
        assert res.skipped_count == 1
        assert res.mismatched_count == 0
        assert res.status == "partial_verified"
        assert res.all_matched is False

        # 把自证那一条改成不匹配：状态立刻变差异，不用调用方补任何计数
        fields[1].matched = False
        fields[1].diff = Decimal("5")
        res2 = ReconciliationResult(report_type="mini", fields=fields)
        assert res2.self_evident_mismatched_count == 1
        assert res2.mismatched_count == 1
        assert res2.status == "mismatch_found"

    def test_status_values_are_pinned_to_wire_contract(self):
        """状态与身份取值都是 HTTP 线上契约：类常量与线上字面量必须一致。"""
        from reports.reconcile import EvidenceIdentity
        assert ReconciliationStatus.VALUES == {
            "unverified", "mismatch_found", "self_evident_only",
            "partial_verified", "all_verified_matched",
        }
        assert (ReconciliationStatus.UNVERIFIED, ReconciliationStatus.MISMATCH_FOUND,
                ReconciliationStatus.SELF_EVIDENT_ONLY,
                ReconciliationStatus.PARTIAL_VERIFIED,
                ReconciliationStatus.ALL_VERIFIED_MATCHED) == (
            "unverified", "mismatch_found", "self_evident_only",
            "partial_verified", "all_verified_matched")
        assert EvidenceIdentity.VALUES == {"independent", "self_evident", "skipped"}
        assert (EvidenceIdentity.INDEPENDENT, EvidenceIdentity.SELF_EVIDENT,
                EvidenceIdentity.SKIPPED) == ("independent", "self_evident", "skipped")


class TestReconcileHttpPayload:
    """HTTP 侧：?reconcile=true 载荷可辨，且对账取值恒为 invoice 口径。"""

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

    def test_balance_sheet_reconcile_payload_shape(self, client):
        plain = client.get("/api/financial-reports/balance-sheet", params={"date": "2026-06-30"})
        assert plain.status_code == 200, plain.text
        assert "_reconciliation" not in plain.json(), "未带 reconcile 参数时不应返回对账载荷"

        resp = client.get("/api/financial-reports/balance-sheet",
                          params={"date": "2026-06-30", "reconcile": "true"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["_reconciliation"]

        assert payload["report_type"] == "balance_sheet"
        assert set(payload["summary"]) == _SUMMARY_KEYS
        # BS 有独立验证也有跳过：独立验证覆盖不全，不是「全部独立验证」
        assert payload["summary"]["all_matched"] is False, payload["summary"]
        assert payload["summary"]["status"] == "partial_verified", payload["summary"]
        # 顶层三个身份计数并列（#376）：界面判「能不能显示对账通过」读它们 + status
        assert payload["independent_verified"] == payload["summary"]["independent_verified"]
        assert payload["self_evident_verified"] == payload["summary"]["self_evident_verified"]
        assert payload["skipped_count"] == payload["summary"]["skipped"]
        assert payload["independent_verified"] > 0 and payload["skipped_count"] > 0
        assert payload["summary"]["mismatched"] == 0

        by_key = {row["key"]: row for row in payload["fields"]}
        for row in by_key.values():
            assert set(row) == _PAYLOAD_KEYS, f"{row['key']} 载荷字段不符"
            assert row["identity"] in _IDENTITY_VALUES
            assert isinstance(row["engine_value"], float)
            assert isinstance(row["matched"], bool)
            if row["identity"] == "skipped":
                assert row["diff"] is None, f"{row['key']} 跳过项不产生数值差异"
                assert row["sql_value"] is None
            else:
                assert isinstance(row["diff"], float)

        # 已过账主科目数据：两侧同值，且与报表正文的读数一致
        capital = by_key["paid_in_capital"]
        assert capital["engine_value"] == Decimal(str(CAPITAL))
        assert capital["sql_value"] == Decimal(str(CAPITAL))
        assert capital["diff"] == 0.0 and capital["matched"] is True
        assert capital["identity"] == "independent"
        assert capital["label"]
        assert (payload["summary"]["independent_matched"]
                + payload["summary"]["independent_mismatched"]
                == payload["summary"]["independent_verified"])
        # 跳过项：sql_value 落 None，report 正文仍带该字段读数
        assert by_key["total_assets"]["identity"] == "skipped"
        assert by_key["total_assets"]["sql_value"] is None
        assert by_key["total_assets"]["skip_reason"] == "aggregation"

    def test_income_statement_reconcile_payload_shape(self, client):
        resp = client.get("/api/financial-reports/income-statement",
                          params={"start_date": "2026-06-01", "end_date": "2026-06-30",
                                  "reconcile": "true"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["_reconciliation"]

        assert payload["report_type"] == "income_statement"
        assert payload["summary"]["mismatched"] == 0, payload["fields"]
        # IS 同样有 skip 有独立验证且全匹配 → 部分验证态在 HTTP 侧可见
        assert payload["summary"]["status"] == "partial_verified", payload["summary"]
        assert payload["independent_verified"] > 0 and payload["skipped_count"] > 0
        by_key = {row["key"]: row for row in payload["fields"]}
        assert by_key["revenue"]["engine_value"] == Decimal(str(SALE_INCOME))
        assert by_key["revenue"]["sql_value"] == Decimal(str(SALE_INCOME))
        assert by_key["revenue"]["identity"] == "independent"
        assert by_key["cost_of_goods_sold"]["matched"] is True

    def test_reconcile_values_stay_invoice_caliber_across_source_modes(self, client):
        """financial_reports.py 的 source_mode != invoice 分支：重跑引擎取 invoice 口径。

        对账恒定按 invoice 口径取值，不随请求的 source_mode 漂移；ledger 口径请求
        必须与 invoice 口径请求给出逐字段相同的 _reconciliation。

        标量正文断言只适用于 invoice/ledger：both 口径下引擎返回嵌套
        {"value": ...} 读数，其形态与对账一致性由本类另两条用例钉住。
        """
        payloads = {}
        for mode in ("invoice", "ledger"):
            resp = client.get("/api/financial-reports/balance-sheet",
                              params={"date": "2026-06-30", "reconcile": "true",
                                      "source_mode": mode})
            assert resp.status_code == 200, f"{mode}: {resp.text}"
            body = resp.json()
            payloads[mode] = body["_reconciliation"]
            for row in payloads[mode]["fields"]:
                assert isinstance(row["engine_value"], float), \
                    f"{mode} 口径下 {row['key']} 的 engine_value 漏进了嵌套形态"
            # 正文标量口径未被对账改写
            assert isinstance(body["paid_in_capital"], float)

        # ledger 口径请求走的是 :41-44 重跑分支，载荷必须与 invoice 口径完全一致
        assert payloads["ledger"] == payloads["invoice"]
        assert payloads["ledger"]["summary"]["mismatched"] == 0

    def test_http_reconcile_ignores_unposted_move(self, db, book, client):
        """端到端正证：未过账凭证不进报表数值，?reconcile=true 不报不匹配。"""
        _add_move(db, book, _day(20), [
            (BANK_DEPOSITS, UNPOSTED_AMOUNT, Decimal("0")),
            (SHORT_TERM_LOANS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="loan", state="draft", name="HTTP-DRAFT-LOAN")
        db.commit()

        resp = client.get("/api/financial-reports/balance-sheet",
                          params={"date": "2026-06-30", "reconcile": "true"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["_reconciliation"]

        assert payload["summary"]["mismatched"] == 0, payload["summary"]
        assert payload["summary"]["status"] == "partial_verified"
        by_key = {row["key"]: row for row in payload["fields"]}
        row = by_key["short_term_borrowings"]
        assert row["engine_value"] == Decimal(str(LOAN)), "报表数值不应包含未过账凭证"
        assert row["sql_value"] == Decimal(str(LOAN))
        assert row["diff"] == 0.0 and row["matched"] is True
        assert row["identity"] == "independent"

    def test_http_reconcile_includes_posted_counterpart(self, db, book, client):
        """端到端正对照：同一笔金额过账后载荷两侧都含它（状态归位而非丢数据）。"""
        _add_move(db, book, _day(20), [
            (BANK_DEPOSITS, UNPOSTED_AMOUNT, Decimal("0")),
            (SHORT_TERM_LOANS, Decimal("0"), UNPOSTED_AMOUNT),
        ], source_type="loan", state="posted", name="HTTP-POSTED-LOAN")
        db.commit()

        resp = client.get("/api/financial-reports/balance-sheet",
                          params={"date": "2026-06-30", "reconcile": "true"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["_reconciliation"]

        assert payload["summary"]["mismatched"] == 0, payload["summary"]
        by_key = {row["key"]: row for row in payload["fields"]}
        row = by_key["short_term_borrowings"]
        assert row["engine_value"] == Decimal(str(LOAN + UNPOSTED_AMOUNT))
        assert row["sql_value"] == Decimal(str(LOAN + UNPOSTED_AMOUNT))
        assert row["diff"] == 0.0 and row["matched"] is True
        assert row["identity"] == "independent"

    def test_balance_sheet_source_mode_shapes(self, client):
        """三种取数口径都放行；both 的正文是嵌套读数，balanced 只读数不派生新金额。"""
        url = "/api/financial-reports/balance-sheet"
        base = {"date": "2026-06-30"}
        responses = {
            "invoice": client.get(url, params={**base, "source_mode": "invoice"}),
            "ledger": client.get(url, params={**base, "source_mode": "ledger"}),
            "both": client.get(url, params={**base, "source_mode": "both"}),
            "both+trace": client.get(url, params={**base, "source_mode": "both", "trace": "true"}),
        }
        for mode, resp in responses.items():
            assert resp.status_code == 200, f"{mode}: {resp.text}"

        plain = responses["invoice"].json()
        for mode in ("invoice", "ledger"):
            assert isinstance(responses[mode].json()["paid_in_capital"], float), \
                f"{mode} 正文应为标量"
        for mode in ("both", "both+trace"):
            body = responses[mode].json()
            assert set(body) == set(plain), f"{mode} 正文键集被改写"
            assert isinstance(body["balanced"], bool)
            assert body["balanced"] == plain["balanced"]
            for key, value in plain.items():
                if key == "balanced":
                    continue
                assert isinstance(body[key], dict), f"{mode}.{key} 应为嵌套读数"
                assert body[key]["value"] == value, f"{mode}.{key} 与 invoice 口径不一致"

    def test_reconcile_stays_invoice_caliber_with_both(self, client):
        """both 口径下 _reconciliation 仍与 invoice 口径逐字段一致。"""
        url = "/api/financial-reports/balance-sheet"
        invoice = client.get(url, params={"date": "2026-06-30", "reconcile": "true",
                                          "source_mode": "invoice"})
        both = client.get(url, params={"date": "2026-06-30", "reconcile": "true",
                                       "source_mode": "both"})
        assert invoice.status_code == 200, invoice.text
        assert both.status_code == 200, both.text
        assert both.json()["_reconciliation"] == invoice.json()["_reconciliation"]
        for row in both.json()["_reconciliation"]["fields"]:
            assert isinstance(row["engine_value"], float), \
                f"{row['key']} 的 engine_value 漏进了嵌套形态"

    def test_invalid_source_mode_is_rejected(self, client):
        """非法取数口径不能静默按 invoice 口径出数；合法值提示走统一文案。"""
        resp = client.get("/api/financial-reports/balance-sheet",
                          params={"date": "2026-06-30", "source_mode": "garbage"})
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        message = error["message"]
        for value in ("invoice", "ledger", "both"):
            assert value in message, message
        assert "[" not in message and "{" not in message, "合法值不应吐 Python 集合字面量"

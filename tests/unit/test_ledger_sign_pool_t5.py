"""T5 符号池两面一致性：Python 函数、SQL 片段、带号视图三者共用同一条定号规则。

判据 G-49 管「别处不再写第二份」，本文件管「这一份的两个面口径相同」：
按科目类型词汇表逐一对拍 Python 判定与 SQL 产出的符号，
并用一份故意改写过的 CASE 证明对拍真会翻红。
"""
from datetime import date
from decimal import Decimal

import sqlite3
import pytest
from sqlalchemy import text

from account_codes import CHART_OF_ACCOUNTS
import domain.ledger_sign as ledger_sign
from domain.ledger_sign import (
    CREDIT_NORMAL_TYPES, DEBIT_NORMAL_TYPES, SIGNED_AMOUNT_CASE_SQL,
    account_is_debit, signed_amount_case_sql, signed_aml_amount,
)
from migrations import signed_ledger_view
from migrations.signed_ledger_view import VIEW_NAME, SIGNED_BALANCE_SQL, ensure_view
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import ensure_default_account

DEBIT_LINE = Decimal("7")
CREDIT_LINE = Decimal("2")
EDGE_TYPES = [None, "", "ass", "Asset", "ASSET_CONTRA"]


def _case_value(connection, account_type, fragment, debit=DEBIT_LINE, credit=Decimal("0")):
    """把一段定号 CASE 当成真 SQL 跑一遍，返回 SQLite 给出的带号金额。"""
    probe = ("SELECT " + fragment + " FROM ("
             "SELECT :account_type AS account_type, :debit AS debit_l2, :credit AS credit_l2)")
    return Decimal(str(connection.execute(
        text(probe),
        {"account_type": account_type,
         "debit": None if debit is None else str(debit),
         "credit": None if credit is None else str(credit)},
    ).scalar()))


def _parity_divergences(connection, fragment, account_types):
    """逐类型比对 SQL 片段与 Python 判定，返回分叉清单 [(类型, SQL 值, Python 值)]。"""
    diverged = []
    for account_type in account_types:
        sql_value = _case_value(connection, account_type, fragment)
        py_value = signed_aml_amount(DEBIT_LINE, Decimal("0"), account_type)
        if sql_value != py_value:
            diverged.append((account_type, sql_value, py_value))
    return diverged


def _type_to_code():
    """科目类型词汇表按账套清单派生，每型取一个真实科目，不手抄类型名。"""
    picked = {}
    for code, _name, account_type in CHART_OF_ACCOUNTS:
        picked.setdefault(account_type, code)
    return picked


@pytest.fixture
def typed_accounts(db):
    """每种科目类型挂两行分录（借 7 / 贷 2），返回 {类型: 科目号}。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name="符号池对拍", move_type="manual",
                       date_l1=date(2026, 1, 31), state="posted")
    db.add(move)
    db.flush()

    picked = _type_to_code()
    for _account_type, code in picked.items():
        account = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger.id,
            LedgerAccount.code == code,
        ).one()
        db.add_all([
            AccountMoveLine(move_id=move.id, ledger_account_id=account.id,
                            debit_l2=DEBIT_LINE, credit_l2=Decimal("0")),
            AccountMoveLine(move_id=move.id, ledger_account_id=account.id,
                            debit_l2=Decimal("0"), credit_l2=CREDIT_LINE),
        ])
    db.flush()
    return picked


def test_view_signed_amount_equals_pool_for_every_account_type(db, typed_accounts):
    """视图按行产出的符号与 signed_aml_amount 逐行相等，合计也相等。"""
    connection = db.connection()
    for account_type, code in typed_accounts.items():
        rows = connection.execute(
            text(f"SELECT debit_l2, credit_l2, signed_amount FROM {VIEW_NAME} "
                 "WHERE account_code = :code ORDER BY debit_l2 DESC"),
            {"code": code},
        ).fetchall()
        assert len(rows) == 2, f"{account_type} 没取到两行分录"

        expected = [signed_aml_amount(Decimal(str(r[0])), Decimal(str(r[1])), account_type)
                    for r in rows]
        actual = [Decimal(str(r[2])) for r in rows]
        assert actual == expected, (
            f"{account_type} 视图与符号池逐行不一致：{actual} != {expected}")

        view_total = Decimal(str(connection.execute(
            text(f"SELECT COALESCE(SUM(signed_amount), 0) FROM {VIEW_NAME} "
                 "WHERE account_code = :code"),
            {"code": code},
        ).scalar()))
        assert view_total == sum(expected, Decimal("0"))


def test_expense_side_flip_turns_view_parity_red(db, typed_accounts, monkeypatch):
    """反证（视图面）：把唯一表里 expense 挪回贷方为正，视图对拍必须立刻红出 expense。

    视图 DDL 由冻结常量建成，Python 判定读活表——表翻回去的瞬间两者分叉，
    正是「只改一边」要看得见红的那个现场。
    """
    monkeypatch.setattr(ledger_sign, "DEBIT_NORMAL_TYPES",
                        ledger_sign.DEBIT_NORMAL_TYPES - {"expense"})
    expense_code = _type_to_code()["expense"]
    rows = db.connection().execute(
        text(f"SELECT debit_l2, credit_l2, signed_amount FROM {VIEW_NAME} "
             "WHERE account_code = :code ORDER BY debit_l2 DESC"),
        {"code": expense_code},
    ).fetchall()
    assert rows, "expense 科目没取到分录行，反证会空跑"
    expected = [signed_aml_amount(Decimal(str(r[0])), Decimal(str(r[1])), "expense")
                for r in rows]
    actual = [Decimal(str(r[2])) for r in rows]
    assert actual != expected, "expense side 翻回去后视图对拍仍绿，反证失效"


@pytest.mark.parametrize("types, label", [
    pytest.param("vocabulary", "账套清单里每种科目类型",
                 id="vocabulary"),
    pytest.param("edge", "空类型/NULL/大小写分叉/表外类型",
                 id="edge_shapes"),
])
def test_pool_fragment_matches_python(db, types, label):
    """SQL 符号池片段与 Python 判定必须同号——真实词汇与边界形状都要对齐。

    边界形状（空类型、NULL、大小写分叉、不在声明表里的类型）进不了真行
    （account_type 列 NOT NULL 且账套用词全小写），只能在表达式层对齐：
    `in` 集合判定大小写敏感（SQLite 文本比较 BINARY 排序，列未声明 COLLATE），
    SQL 侧 IN 白名单与 Python 的 `in frozenset` 才不会一个认 'Asset' 一个不认。
    """
    account_types = (sorted(_type_to_code()) if types == "vocabulary"
                     else EDGE_TYPES)
    diverged = _parity_divergences(
        db.connection(), SIGNED_AMOUNT_CASE_SQL, account_types)
    assert diverged == [], f"{label}两面口径分叉：{diverged}"


def test_null_side_keeps_the_existing_aggregate_semantics(db):
    """借贷一侧为 NULL 时，符号池片段按 0 参与定号（表达式层）。

    原 docstring 说「视图按 0 参与定号，与 coalesce(sum(...),0) 既有口径一致」，
    但这条只把 CASE 片段拼成 SELECT 求值，**没有查视图、没有 SUM、没有 coalesce**。
    视图一致性由 test_view_ddl_embeds_sign_pool 覆盖，聚合由
    test_view_row_and_total_match_python_pool 覆盖。这条钉的只是表达式层。
    """
    connection = db.connection()
    for account_type, expected in [("liability", 5), ("asset", -5)]:
        value = _case_value(connection, account_type, SIGNED_AMOUNT_CASE_SQL,
                            debit=None, credit=Decimal("5"))
        assert value == Decimal(str(expected)), f"{account_type} NULL 口径漂了：{value}"


def test_installed_view_is_built_from_the_pool_fragment(db):
    """视图定义里就是符号池那段 CASE，不是视图侧另抄一份。"""
    installed = db.connection().execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME},
    ).scalar()
    assert installed is not None, "带号视图没建进库，判据与对拍都会空跑"
    assert " ".join(SIGNED_AMOUNT_CASE_SQL.split()) in " ".join(installed.split()), (
        "视图的 signed_amount 不再是符号池片段——改一处会只修一边")


def test_python_side_sign_table_is_frozen():
    """钉住 #258 拍板的唯一声明表：借方为正含 expense，备抵归贷方。

    表在 domain/ledger_sign 唯一声明，账套词汇表里的每个类型必须恰落在
    借/贷两个集合之一——新增科目类型漏声明时这条先红，不许落进「表外默认」。
    """
    assert DEBIT_NORMAL_TYPES == {"asset", "asset_receivable", "asset_prepaid", "expense"}
    assert CREDIT_NORMAL_TYPES == {"liability", "liability_payable", "liability_advance",
                                   "equity", "income", "asset_contra"}
    vocabulary = set(_type_to_code())
    assert vocabulary <= DEBIT_NORMAL_TYPES | CREDIT_NORMAL_TYPES, (
        f"账套出现未声明方向的类型：{sorted(vocabulary - DEBIT_NORMAL_TYPES - CREDIT_NORMAL_TYPES)}")
    assert not DEBIT_NORMAL_TYPES & CREDIT_NORMAL_TYPES
    assert {t for t in vocabulary if account_is_debit(t)} == {
        "asset", "asset_receivable", "asset_prepaid", "expense"}


def test_divergent_case_fragment_is_caught_by_the_parity_check(db):
    """反证：把唯一表里 expense 的 side 改回贷方为正、按改动后的表重建 SQL 面，
    对拍必须报出 expense——对拍用例红得出来，才证明它咬得住 expense 归借方。

    费用归借方是 #258 拍板口径，把它翻回去就是回退口径；这条保证翻回去的
    第一现场不是静默绿灯。
    """
    flipped = signed_amount_case_sql(DEBIT_NORMAL_TYPES - {"expense"})
    diverged = _parity_divergences(db.connection(), flipped, sorted(_type_to_code()))
    assert [t for t, _sql, _py in diverged] == ["expense"], (
        f"对拍没抓住 SQL 面的口径漂移：{diverged}")


def test_table_edit_without_sql_rebuild_is_caught(db, monkeypatch):
    """反证：只改 Python 表、SQL 面还停在冻结常量时，对拍必须报 expense。

    SIGNED_AMOUNT_CASE_SQL 在 import 时按当时的表生成；表改了而 SQL 面不跟
    （不重建视图/不重启进程），两面就漂移——这条证明该漂移形状在对拍射程内。
    """
    monkeypatch.setattr(ledger_sign, "DEBIT_NORMAL_TYPES",
                        ledger_sign.DEBIT_NORMAL_TYPES - {"expense"})
    diverged = _parity_divergences(db.connection(), SIGNED_AMOUNT_CASE_SQL,
                                   sorted(_type_to_code()))
    assert [t for t, _sql, _py in diverged] == ["expense"], (
        f"表改了 SQL 面没跟，对拍却没报：{diverged}")


def test_222104_audit_balance_is_fed_by_the_view(db):
    """消费点钉住：222104 体检的余额真由视图的 signed_amount 供给，不是 Python 侧再算一遍。

    三段取证：值等于 credit−debit；等于视图聚合；把视图摘掉后体检直接报错——
    只有第三段能证明「视图被消费」，否则「两面同源」只是声明。
    """
    from migrations.tax_222104 import LEGACY_CODE, audit_222104

    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    legacy = LedgerAccount(ledger_id=ledger.id, code=LEGACY_CODE, name="旧附加税汇总",
                           account_type="liability", is_leaf=True, is_active=True)
    cash = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == "1001").one()
    db.add(legacy)
    db.flush()
    move = AccountMove(ledger_id=ledger.id, name="旧附加税归集", move_type="manual",
                       date_l1=date(2026, 1, 31), state="posted")
    db.add(move)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=move.id, ledger_account_id=legacy.id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("12.00")),
        AccountMoveLine(move_id=move.id, ledger_account_id=cash.id,
                        debit_l2=Decimal("12.00"), credit_l2=Decimal("0")),
    ])
    db.commit()

    result = audit_222104(db, ledger.id)
    assert result["balance"] == Decimal("12.00"), "负债类带号余额应等于贷方净额"
    assert result["credit"] - result["debit"] == result["balance"]
    assert result["balance"] == Decimal(str(db.connection().execute(
        text(SIGNED_BALANCE_SQL), {"ledger_account_id": legacy.id}).scalar()))

    connection = db.connection()
    connection.execute(text("DROP VIEW " + VIEW_NAME))
    try:
        # 钉 SQLAlchemy 的 OperationalError，不用裸 Exception：
        # 否则把无关异常（AttributeError / TypeError）也当成「视图被消费」的证据
        from sqlalchemy.exc import OperationalError
        with pytest.raises(OperationalError, match="no such table"):
            audit_222104(db, ledger.id)
    finally:
        # 视图是本票的生产防线对象，测试里摘掉必须在同一用例内装回，不留给后续用例
        ensure_view(connection)
    assert audit_222104(db, ledger.id)["balance"] == Decimal("12.00")


def test_ensure_view_rebuilds_a_stale_definition(db):
    """老库里躺着旧定义时 ensure_view 要按当前定义重建；重建后幂等。"""
    connection = db.connection()
    connection.execute(text("DROP VIEW IF EXISTS " + VIEW_NAME))
    connection.execute(text(
        "CREATE VIEW " + VIEW_NAME + " AS SELECT aml.id AS aml_id, 0 AS signed_amount "
        "FROM account_move_lines aml"))
    stale = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME}).scalar()
    assert "substr(account_type" not in stale, "预置的旧定义没生效，这段对拍会空跑"

    ensure_view(connection)
    installed = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME}).scalar()
    assert " ".join(SIGNED_AMOUNT_CASE_SQL.split()) in " ".join(installed.split())

    ensure_view(connection)
    again = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME}).scalar()
    assert again == installed, "定义已一致时重建漂了"


def test_create_all_recreates_a_missing_view_on_existing_tables(db, typed_accounts):
    """表全在、视图没了 → 再跑一次 create_all 必须把视图补回来（老库启动的命脉）。

    MetaData 级 after_create 在 checkfirst 跳过建表时照样触发，所以已建成的库
    缺视图也能自动补上；注册钩子一旦被重构掉，真实库会静默缺视图，直到迁移脚本
    才爆——这条就是钉住那个后果。断言分两段：视图回来 + SUM(signed_amount) 可查。
    """
    from database import Base

    connection = db.connection()
    code = next(iter(typed_accounts.values()))
    expected = connection.execute(
        text(f"SELECT COALESCE(SUM(signed_amount), 0) FROM {VIEW_NAME} "
             "WHERE account_code = :code"),
        {"code": code},
    ).scalar()

    connection.execute(text("DROP VIEW " + VIEW_NAME))
    assert connection.execute(
        text("SELECT COUNT(*) FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME}).scalar() == 0, "视图没摘掉，这段对拍会空跑"

    Base.metadata.create_all(bind=db.get_bind())

    rebuilt = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = :name"),
        {"name": VIEW_NAME}).scalar()
    assert rebuilt is not None, "表已存在的库上 create_all 没补建视图，老库会静默缺视图"
    assert " ".join(SIGNED_AMOUNT_CASE_SQL.split()) in " ".join(rebuilt.split())
    assert connection.execute(
        text(f"SELECT COALESCE(SUM(signed_amount), 0) FROM {VIEW_NAME} "
             "WHERE account_code = :code"),
        {"code": code},
    ).scalar() == expected


def test_checkfirst_recognises_the_current_definition_only():
    """checkfirst 的三种现状分别判：无视图 / 旧定义 / 仅换行差异的当前定义。

    不需要 db fixture：三条断言都是纯字符串比较（`_is_current` 只看定义文本），
    多余的 fixture 会拖慢并制造「依赖 DB」的错觉。

    这一支管住的是「非维护模式下 create_all 不执行 DDL」那条真实约束：
    一致时不动 DDL，视图才不会撞引擎的 DDL 红线（阶段3 曾因此 6 条 setup ERROR）。
    """
    assert signed_ledger_view._is_current(None) is False
    assert signed_ledger_view._is_current(
        "CREATE VIEW v_account_move_lines_signed AS SELECT 1 AS signed_amount") is False
    assert signed_ledger_view._is_current(
        signed_ledger_view._CREATE_VIEW_SQL.replace("  ", " \n ")) is True
    assert signed_ledger_view._is_current(
        " ".join(signed_ledger_view._CREATE_VIEW_SQL.split())) is True

"""SQL_SOURCE 公式类型（T6 第一段）——把「第二条独立 SQL 直查」声明进现有 DSL。

原报告阶段 4b 末条 + §8.1 硬约束 2/5：双取数路径是对账机制，收编只统一表达形式；
公式池只存具名函数引用，不存可执行字符串。

reconcile.py 的 SQL 直查改走本类型属第二段，等 T5 的 SQL 定号视图合并后进行；
这里的接口不依赖 T5 成果（查询函数自带 SQL/ORM，引擎只负责调用与上下文注入）。
"""
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func

from crud.finance._snapshot import LedgerSnapshot
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from reports.dsl import (
    DualSource, Field, LEDGER_COMPOSITE, Part, SqlContext, SQL_SOURCE,
)
from reports.engine import ReportEngine
from tests.factories import ensure_default_account

CUTOFF = datetime(2025, 6, 30)


@pytest.fixture
def posted_ledger(db):
    """共享 db fixture 上铺账套与一条已过账凭证：222103 贷方 1300。"""
    account = ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == account.code).one()
    vat = db.query(LedgerAccount).filter_by(ledger_id=ledger.id, code="222103").one()
    cash = db.query(LedgerAccount).filter_by(ledger_id=ledger.id, code="1001").one()
    move = AccountMove(ledger_id=ledger.id, move_type="entry",
                       date_l1=datetime(2025, 6, 15).date(), source_type="sale",
                       source_id=1, name="SALE-001", state="posted")
    db.add(move)
    db.flush()
    db.add_all([
        AccountMoveLine(move_id=move.id, ledger_account_id=cash.id,
                        debit_l2=Decimal("11300"), credit_l2=Decimal("0")),
        AccountMoveLine(move_id=move.id, ledger_account_id=vat.id,
                        debit_l2=Decimal("0"), credit_l2=Decimal("1300")),
    ])
    db.commit()
    return db


def _snapshot(db):
    return LedgerSnapshot(db, account_id=1, bs_cutoff=CUTOFF,
                          period_start=datetime(2025, 6, 1), period_end=CUTOFF)


def query_vat_credit_sql(ctx: SqlContext) -> Decimal:
    """具名直查：222103 在截止日前的贷方合计（空集由 coalesce 显式表达为 0）。"""
    return Decimal(str(ctx.session.query(
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0)
    ).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id
    ).filter(
        LedgerAccount.code == "222103",
        AccountMove.date_l1 <= ctx.bs_cutoff,
    ).scalar()))


def query_returns_nothing_sql(ctx: SqlContext):
    """无行场景：不给 coalesce，空集聚合返回 NULL。"""
    return ctx.session.query(func.sum(AccountMoveLine.credit_l2)).filter(
        AccountMoveLine.id < 0).scalar()


def test_sql_source_executes_named_function(posted_ledger):
    """声明成公式类型后，引擎执行结果与直接调用同一函数逐分相等。"""
    db = posted_ledger
    fields = [Field("vat_credit", "应交增值税-小规模", visible=True, source=SQL_SOURCE(
        query_vat_credit_sql, label="vat_credit_sql"))]
    result = ReportEngine().execute(fields, _snapshot(db))
    direct = query_vat_credit_sql(SqlContext(
        session=db, account_id=1, period_start=datetime(2025, 6, 1),
        period_end=CUTOFF, bs_cutoff=CUTOFF, opening_at=None))
    assert result["vat_credit"] == pytest.approx(float(direct))
    assert result["vat_credit"] == 1300.0


def test_sql_source_gets_snapshot_context(posted_ledger):
    """上下文由 snapshot 注入：账本、期间、截止日成对传给查询函数。"""
    db = posted_ledger
    seen = {}

    def capture(ctx: SqlContext) -> Decimal:
        seen.update(account_id=ctx.account_id, bs_cutoff=ctx.bs_cutoff,
                    period_start=ctx.period_start, period_end=ctx.period_end,
                    session_is_db=(ctx.session is db))
        return Decimal("1")

    ReportEngine().execute(
        [Field("x", None, visible=True, source=SQL_SOURCE(capture, label="capture"))],
        _snapshot(db))
    assert seen == {"account_id": 1, "bs_cutoff": CUTOFF,
                    "period_start": datetime(2025, 6, 1), "period_end": CUTOFF,
                    "session_is_db": True}


def test_sql_source_rejects_executable_string():
    """硬约束 5：公式池不存可执行字符串，声明层直接拒收。"""
    with pytest.raises(TypeError) as exc:
        SQL_SOURCE("SELECT 1", label="injected")
    assert "具名查询函数" in str(exc.value)


def test_sql_source_missing_value_raises_not_zero(posted_ledger):
    """直查没取到值 → TRUTH_SOURCE_FIELD_MISSING，不折成 0 冒充平衡。"""
    db = posted_ledger
    fields = [Field("empty", None, visible=True, source=SQL_SOURCE(
        query_returns_nothing_sql, label="empty_sql"))]
    with pytest.raises(BusinessError) as exc:
        ReportEngine().execute(fields, _snapshot(db))
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


def test_sql_source_serves_as_dual_source_secondary(posted_ledger):
    """对账接口就位：primary 走总账折叠，secondary 走 SQL 直查，两条路径互不复用。"""
    db = posted_ledger
    fields = [Field(
        "vat", "应交增值税", visible=True,
        source=DualSource(
            primary=LEDGER_COMPOSITE(parts=[Part(codes=["222103"], side="credit", sign=1)]),
            secondary=SQL_SOURCE(query_vat_credit_sql, label="vat_sql")))]
    ledger_value = ReportEngine().execute(fields, _snapshot(db), source_mode="invoice")
    sql_value = ReportEngine().execute(fields, _snapshot(db), source_mode="ledger")
    assert ledger_value["vat"] == 1300.0
    assert sql_value["vat"] == 1300.0

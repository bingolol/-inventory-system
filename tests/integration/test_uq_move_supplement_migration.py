"""uq_move_supplement_purchase 迁移演练（#331）：先扫后迁、冲突阻断、约束生效、可回滚。

在独立临时 SQLite 上走迁移函数本身（不走应用启动），覆盖四种存量状态：
- 旧形状库（缺列缺索引）：apply 建列建索引
- 新库（create_all 已带列与索引）：apply 幂等 already_applied
- 正常存量：约束生效，同引用双写 IntegrityError；rollback 摘索引保数据
- 冲突存量：同单双补账凭证（已回填与未回填两种形状）阻断 apply 与回填
"""
import json
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateColumn

from database import Base
from migrations.uq_move_supplement_purchase import (
    INDEX_NAME, apply, apply_backfill, audit_backfill, check, rollback,
)
from migrations.unique_constraints_common import ConstraintConflict
from models import AuditLog, Invoice
from models_finance import AccountMove, AccountMoveLine

# 旧形状 account_moves：purchase_order_ref 与本迁移索引都不存在（迁移前的真实库形状）
_LEGACY_MOVES_SQL = """
CREATE TABLE account_moves (
    id INTEGER PRIMARY KEY,
    ledger_id INTEGER,
    journal_id INTEGER,
    name VARCHAR(30),
    move_type VARCHAR(20) NOT NULL,
    date_l1 DATE NOT NULL,
    state VARCHAR(10),
    ref VARCHAR(200),
    source_type VARCHAR(30),
    source_id INTEGER,
    amount_total_l2 NUMERIC(14, 2),
    amount_untaxed_l2 NUMERIC(14, 2),
    amount_tax_l2 NUMERIC(14, 2),
    operator_id INTEGER,
    posted_at DATETIME,
    reversed_entry_id INTEGER,
    is_reversal BOOLEAN,
    created_at DATETIME,
    updated_at DATETIME
)
"""


def _engine(tmp_path, *, legacy_moves: bool, current_voucher_fields=False):
    engine = create_engine(f"sqlite:///{tmp_path / 'uq_move_verify.db'}")
    if legacy_moves:
        with engine.begin() as conn:
            conn.execute(text(_LEGACY_MOVES_SQL))
            # The genuinely old shape remains the empty-column migration probe.
            # Cases that later seed current ORM records or install the current
            # immutable trigger also need the two unrelated, nullable voucher
            # columns those real interfaces use. They are not this migration's
            # target column or index and never supply invented history values.
            if current_voucher_fields:
                for field in ("tax_declaration_id", "account_period_id"):
                    column = AccountMove.__table__.c[field]
                    assert column.nullable
                    declaration = CreateColumn(column).compile(dialect=engine.dialect)
                    conn.exec_driver_sql(f"ALTER TABLE account_moves ADD COLUMN {declaration}")
        assert "purchase_order_ref" not in {c["name"] for c in inspect(engine).get_columns("account_moves")}
        assert INDEX_NAME not in _index_names(engine)
    else:
        # 新库形状：ORM 全列与部分唯一索引都随 create_all 建出
        Base.metadata.create_all(bind=engine, tables=[AccountMove.__table__])
    # The actual ORM audit listener is registered process-wide by integration
    # startup. Keep its genuine physical target table; do not detach or bypass it.
    Base.metadata.create_all(bind=engine, tables=[Invoice.__table__, AuditLog.__table__])
    return engine


def _session(engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def _invoice(session, po_id):
    invoice = Invoice(
        account_id=1,
        invoice_no=f"MOVE-UQ-{uuid.uuid4().hex[:10].upper()}",
        direction="in", invoice_type="special",
        amount_without_tax_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("0.00"),
        amount_with_tax_l1=Decimal("100.00"),
        counterparty_name="迁移演练",
        issue_date_l1=datetime(2026, 6, 15),
        is_red_invoice=False, certification_status_l3="n_a",
        change_type_l1="normal", review_status_l1="not_required",
        related_order_type="purchase_order", related_order_id=po_id,
    )
    session.add(invoice)
    session.flush()
    audit = session.query(AuditLog).filter_by(
        account_id=invoice.account_id, entity_type=Invoice.__tablename__,
        entity_id=invoice.id, action="create",
    ).one()
    facts = json.loads(audit.after_data)
    assert audit.before_data is None and audit.changed_fields is None
    assert audit.operator is None  # offline synthetic migration sample, not a fabricated user action
    assert facts["id"] == invoice.id and facts["account_id"] == invoice.account_id == 1
    assert facts["invoice_no"] == invoice.invoice_no
    assert facts["related_order_type"] == "purchase_order" and facts["related_order_id"] == po_id
    assert Decimal(str(facts["amount_without_tax_l1"])) == invoice.amount_without_tax_l1
    assert Decimal(str(facts["tax_amount_l1"])) == invoice.tax_amount_l1
    assert Decimal(str(facts["amount_with_tax_l1"])) == invoice.amount_with_tax_l1
    return invoice


def _move(session, *, source_id, po_ref=None, is_reversal=False):
    move = AccountMove(
        ledger_id=1, name=f"MOVE-{uuid.uuid4().hex[:6]}",
        move_type="purchase_invoice_supplement",
        date_l1=date(2026, 6, 15), state="posted",
        source_type="purchase_invoice_supplement", source_id=source_id,
        purchase_order_ref=po_ref, is_reversal=is_reversal,
    )
    session.add(move)
    session.flush()
    return move


def _index_names(engine, table="account_moves"):
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def _physical_rows(engine):
    """Compare every physical row in this isolated migration sample, audit included."""
    with engine.connect() as conn:
        return {
            table: tuple(dict(row._mapping) for row in conn.exec_driver_sql(
                f'SELECT * FROM "{table}" ORDER BY id'))
            for table in inspect(conn).get_table_names()
        }


def _only_ref_changed(before, identity, reference):
    matching = [row for row in before["account_moves"] if row["id"] == identity]
    assert len(matching) == 1 and matching[0]["purchase_order_ref"] is None
    return {**before, "account_moves": tuple(
        {**row, "purchase_order_ref": reference} if row["id"] == identity else row
        for row in before["account_moves"])}


def test_legacy_library_gets_column_and_index(tmp_path):
    """旧形状库：apply 建列建索引，check 从 needs_migration 变为满足。"""
    engine = _engine(tmp_path, legacy_moves=True)
    before = check(engine)
    assert before["table_exists"] is True
    assert before["has_column"] is False
    assert before["needs_migration"] is True
    assert before["blocked"] is False

    dry = apply(engine, dry_run=True)
    assert dry["result"] == "dry_run"
    assert any("ADD COLUMN purchase_order_ref" in s for s in dry["plan"])
    assert any(INDEX_NAME in s for s in dry["plan"])

    outcome = apply(engine, dry_run=False)
    assert outcome["result"] == "applied"
    after = check(engine)
    assert after["has_column"] is True
    assert after["has_index"] is True
    assert after["needs_migration"] is False
    assert INDEX_NAME in _index_names(engine)
    engine.dispose()


def test_fresh_library_apply_is_idempotent(tmp_path):
    """新库（create_all 已带列与索引）：apply 幂等 already_applied。"""
    engine = _engine(tmp_path, legacy_moves=False)
    outcome = apply(engine, dry_run=False)
    assert outcome["result"] == "already_applied"
    assert check(engine)["needs_migration"] is False
    engine.dispose()


def test_index_blocks_duplicate_ref_after_apply(tmp_path):
    """apply 后约束生效：同 (source_type, purchase_order_ref) 第二行 IntegrityError。"""
    engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
    apply(engine, dry_run=False)
    session = _session(engine)
    invoice = _invoice(session, po_id=501)
    second_invoice = _invoice(session, po_id=501)
    second_invoice_id = second_invoice.id
    _move(session, source_id=invoice.id, po_ref=501)
    session.commit()
    before = _physical_rows(engine)

    with pytest.raises(IntegrityError) as exc:
        _move(session, source_id=second_invoice_id, po_ref=501)
    assert "UNIQUE constraint failed" in str(exc.value)
    assert "account_moves.source_type, account_moves.purchase_order_ref" in str(exc.value)
    session.rollback()
    assert _physical_rows(engine) == before
    session.close()
    engine.dispose()


def test_rollback_drops_index_keeps_column_and_data(tmp_path):
    """rollback 摘索引、保留列与已回填数据；重复 rollback 幂等；再 apply 恢复约束。"""
    engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
    apply(engine, dry_run=False)
    session = _session(engine)
    invoice = _invoice(session, po_id=502)
    move = _move(session, source_id=invoice.id, po_ref=502)
    session.commit()
    assert INDEX_NAME in _index_names(engine)
    before = _physical_rows(engine)

    rolled = rollback(engine, dry_run=False)
    assert rolled["result"] == "rolled_back"
    assert INDEX_NAME not in _index_names(engine)
    after = check(engine)
    assert after["has_column"] is True
    assert after["needs_migration"] is True
    assert _physical_rows(engine) == before
    session.expire_all()
    assert session.query(AccountMove).filter(
        AccountMove.id == move.id, AccountMove.purchase_order_ref == 502).count() == 1
    session.rollback()

    again = rollback(engine, dry_run=False)
    assert again["result"] == "already_rolled_back"
    assert _physical_rows(engine) == before

    reapplied = apply(engine, dry_run=False)
    assert reapplied["result"] == "applied"
    assert INDEX_NAME in _index_names(engine)
    assert _physical_rows(engine) == before
    session.close()
    engine.dispose()


def test_backfilled_duplicate_blocks_apply(tmp_path):
    """已回填的存量冲突（同单双凭证同引用列）：apply 阻断报告，不改写数据。"""
    engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
    apply(engine, dry_run=False)
    rollback(engine, dry_run=False)  # 摘索引，造冲突存量
    session = _session(engine)
    inv_a = _invoice(session, po_id=503)
    inv_b = _invoice(session, po_id=503)  # 同单两张补票，双凭证各有对应发票
    _move(session, source_id=inv_a.id, po_ref=503)
    _move(session, source_id=inv_b.id, po_ref=503)
    session.commit()
    before = _physical_rows(engine)

    state = check(engine)
    assert state["blocked"] is True
    assert state["blockers"][0]["type"] == "duplicate_purchase_supplement"
    with pytest.raises(ConstraintConflict) as exc:
        apply(engine, dry_run=False)
    assert "duplicate_purchase_supplement" in str(exc.value)
    assert _physical_rows(engine) == before and INDEX_NAME not in _index_names(engine)
    session.close()
    engine.dispose()


def test_unbackfilled_duplicate_detected_by_derivation(tmp_path):
    """未回填形状（引用列 NULL）：check 经发票关联推导发现冲突，回填阻断；
    清掉冲突后 apply_backfill 落引用、apply 恢复约束。"""
    engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
    apply(engine, dry_run=False)
    rollback(engine, dry_run=False)
    session = _session(engine)
    inv_a = _invoice(session, po_id=504)
    inv_b = _invoice(session, po_id=504)
    inv_a_id, inv_b_id = inv_a.id, inv_b.id
    move_a = _move(session, source_id=inv_a_id)  # 引用列 NULL，靠推导识别
    move_b = _move(session, source_id=inv_b_id)
    move_a_id, move_b_id = move_a.id, move_b.id
    session.commit()
    before = _physical_rows(engine)

    state = check(engine)
    assert state["blocked"] is True
    groups = state["blockers"][0]["groups"]
    assert groups[0]["purchase_order_ref"] == 504
    assert groups[0]["count"] == 2

    audit = audit_backfill(engine)
    assert len(audit["rows"]) == 2
    assert audit["conflicts"]
    with pytest.raises(ConstraintConflict):
        apply_backfill(engine)
    assert _physical_rows(engine) == before
    with pytest.raises(ConstraintConflict):
        apply(engine, dry_run=False)
    assert _physical_rows(engine) == before and INDEX_NAME not in _index_names(engine)

    # 人工核对后清掉一张（演练：删一张凭证行），回填即可执行
    with engine.begin() as conn:
        conn.execute(text(
            "DELETE FROM account_moves WHERE source_id = :sid AND is_reversal = 0"),
            {"sid": inv_b_id})
    expected_remaining = {**before, "account_moves": tuple(
        row for row in before["account_moves"] if row["id"] != move_b_id)}
    assert _physical_rows(engine) == expected_remaining
    backfilled = apply_backfill(engine)
    assert backfilled == 1
    session.expire_all()
    remaining = session.query(AccountMove).filter(
        AccountMove.source_id == inv_a_id).one()
    assert remaining.purchase_order_ref == 504
    session.rollback()
    expected_backfilled = _only_ref_changed(expected_remaining, move_a_id, 504)
    assert _physical_rows(engine) == expected_backfilled

    reapplied = apply(engine, dry_run=False)
    assert reapplied["result"] == "applied"
    assert _physical_rows(engine) == expected_backfilled
    session.close()
    engine.dispose()


def test_backfill_leaves_unrelated_moves_null(tmp_path):
    """冲红凭证与未关联采购单的补账凭证不在回填射程：保持 NULL 不被改写。"""
    engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
    apply(engine, dry_run=False)
    rollback(engine, dry_run=False)
    session = _session(engine)
    inv = _invoice(session, po_id=505)
    reversal = _move(session, source_id=inv.id, is_reversal=True)
    unlinked = _move(session, source_id=inv.id + 5)  # 发票没关联采购单
    session.commit()
    before = _physical_rows(engine)

    backfilled = apply_backfill(engine)
    assert backfilled == 0
    session.expire_all()
    assert session.query(AccountMove).filter(
        AccountMove.id == reversal.id, AccountMove.purchase_order_ref.is_(None)).count() == 1
    assert session.query(AccountMove).filter(
        AccountMove.id == unlinked.id, AccountMove.purchase_order_ref.is_(None)).count() == 1
    session.rollback()
    assert _physical_rows(engine) == before
    session.close()
    engine.dispose()


class TestImmutableTriggerRefWhitelist:
    """trg_immutable_account_moves 的 WHEN 白名单（#331 回填通道）：成对正反用例。

    触发器从「全量拦 UPDATE」细化为「拦账务事实字段变化」：purchase_order_ref
    的 NULL→非 NULL（存量回填方向）放行；已写入的引用被锁定（改动/清空仍拦），
    事实字段任何变化仍拦——不变量测试钉的声明集合齐平不受影响。
    """

    @pytest.fixture()
    def guarded(self, tmp_path):
        from migrations.immutable_triggers import _immutable_update_triggers
        engine = _engine(tmp_path, legacy_moves=True, current_voucher_fields=True)
        apply(engine, dry_run=False)
        rollback(engine, dry_run=False)  # 摘唯一索引，隔离触发器行为本身
        # 只装 account_moves 触发器本体（SQL 取自声明源，不手抄 WHEN 副本）；
        # 全量 run_triggers 需要 stock_moves 等全套真相源表，本类用不到
        AccountMoveLine.__table__.create(bind=engine)
        declared = dict(_immutable_update_triggers())
        with engine.begin() as conn:
            conn.execute(text(declared["trg_immutable_account_moves"]))
        session = _session(engine)
        invoice = _invoice(session, po_id=601)
        move = _move(session, source_id=invoice.id)
        session.commit()
        yield engine, session, move
        session.close()
        engine.dispose()

    def test_backfill_direction_update_passes(self, guarded):
        """回填方向（NULL→非 NULL）放行：回填脚本通道畅通。"""
        engine, session, move = guarded
        identity = move.id
        before = _physical_rows(engine)
        session.execute(text(
            "UPDATE account_moves SET purchase_order_ref = 601 WHERE id = :mid"),
            {"mid": identity})
        row = session.execute(text(
            "SELECT purchase_order_ref FROM account_moves WHERE id = :mid"),
            {"mid": identity}).fetchone()
        assert row == (601,)
        session.commit()
        assert _physical_rows(engine) == _only_ref_changed(before, identity, 601)

    def test_fact_field_update_still_rejected(self, guarded):
        """真违规仍红：改凭证金额被触发器拦（WHEN 收紧没有放宽事实字段防线）。"""
        engine, session, move = guarded
        before = _physical_rows(engine)
        with pytest.raises(IntegrityError) as exc:
            session.execute(text(
                "UPDATE account_moves SET amount_total_l2 = 999 WHERE id = :mid"),
                {"mid": move.id})
        assert "禁止 UPDATE" in str(exc.value)
        session.rollback()
        assert _physical_rows(engine) == before

    def test_source_rewrite_still_rejected(self, guarded):
        """真违规仍红：改凭证来源指向被拦。"""
        engine, session, move = guarded
        before = _physical_rows(engine)
        with pytest.raises(IntegrityError) as exc:
            session.execute(text(
                "UPDATE account_moves SET source_id = source_id + 1 WHERE id = :mid"),
                {"mid": move.id})
        assert "禁止 UPDATE" in str(exc.value)
        session.rollback()
        assert _physical_rows(engine) == before

    def test_written_ref_locked_against_change_and_clear(self, guarded):
        """已写入的引用被锁定：改值与清空都被拦（补齐通道不是篡改通道）。"""
        engine, session, move = guarded
        session.execute(text(
            "UPDATE account_moves SET purchase_order_ref = 601 WHERE id = :mid"),
            {"mid": move.id})
        session.commit()
        before = _physical_rows(engine)
        with pytest.raises(IntegrityError):
            session.execute(text(
                "UPDATE account_moves SET purchase_order_ref = 602 WHERE id = :mid"),
                {"mid": move.id})
        session.rollback()
        assert _physical_rows(engine) == before
        with pytest.raises(IntegrityError):
            session.execute(text(
                "UPDATE account_moves SET purchase_order_ref = NULL WHERE id = :mid"),
                {"mid": move.id})
        session.rollback()
        assert _physical_rows(engine) == before

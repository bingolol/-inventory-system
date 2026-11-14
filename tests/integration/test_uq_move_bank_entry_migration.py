"""uq_account_moves_bank_entry_active 迁移演练：先扫后迁、冲突阻断、约束生效、可回滚。

recognize 与 CreateBankEntry 的利息/手续费凭证按流水唯一（「一流水一凭证」DB 层兜底）：
- 旧形状库（缺索引）：apply 建索引
- 新库（create_all 已带索引）：apply 幂等 already_applied
- 冲突存量：同流水双正向凭证阻断 apply
- 约束生效：同 (source_type='bank_entry', source_id) 第二行 IntegrityError；
  冲红凭证 is_reversal=1 不受约束（同键可与原凭证共存，红冲双冲可用）
"""
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from migrations.uq_move_bank_entry_active import INDEX_NAME, apply, check, rollback
from migrations.unique_constraints_common import ConstraintConflict
from models_finance import AccountMove


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'uq_bank_entry_verify.db'}")
    # 新库形状：ORM 全列与部分唯一索引都随 create_all 建出
    from database import Base
    Base.metadata.create_all(bind=engine, tables=[AccountMove.__table__])
    return engine


def _drop_index(engine):
    """摘掉 create_all 带出的索引，模拟迁移前的旧形状库。"""
    with engine.begin() as conn:
        conn.execute(text(f"DROP INDEX IF EXISTS {INDEX_NAME}"))


def _session(engine):
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def _move(session, *, source_id, is_reversal=False):
    move = AccountMove(
        ledger_id=1, name=f"MOVE-{uuid.uuid4().hex[:6]}",
        move_type="bank_fee_entry",
        date_l1=date(2026, 7, 1), state="posted",
        source_type="bank_entry", source_id=source_id,
        is_reversal=is_reversal,
    )
    session.add(move)
    session.flush()
    return move


def _index_names(engine, table="account_moves"):
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def test_legacy_library_gets_index(tmp_path):
    """旧形状库：check 报缺索引，apply 建索引。"""
    engine = _engine(tmp_path)
    _drop_index(engine)
    before = check(engine)
    assert before["table_exists"] is True
    assert before["has_index"] is False
    assert before["needs_migration"] is True
    assert before["blocked"] is False

    outcome = apply(engine, dry_run=False)
    assert outcome["result"] == "applied"
    after = check(engine)
    assert after["has_index"] is True
    assert after["needs_migration"] is False
    assert INDEX_NAME in _index_names(engine)
    engine.dispose()


def test_fresh_create_all_library_apply_is_idempotent(tmp_path):
    """新库（create_all 已带索引）：apply 幂等 already_applied。"""
    engine = _engine(tmp_path)
    outcome = apply(engine, dry_run=False)
    assert outcome["result"] == "already_applied"
    assert check(engine)["needs_migration"] is False
    engine.dispose()


def test_index_blocks_duplicate_flow_journal_after_apply(tmp_path):
    """apply 后约束生效：同 (bank_entry, source_id) 第二行 IntegrityError。"""
    engine = _engine(tmp_path)
    apply(engine, dry_run=False)
    session = _session(engine)
    _move(session, source_id=501)
    session.commit()

    with pytest.raises(IntegrityError) as exc:
        _move(session, source_id=501)
    assert "UNIQUE constraint failed" in str(exc.value)
    session.rollback()
    session.close()
    engine.dispose()


def test_reversal_move_with_same_key_is_allowed(tmp_path):
    """冲红凭证 is_reversal=1 与原凭证同键共存——唯一索引 where 必须放行（红冲双冲）。"""
    engine = _engine(tmp_path)
    apply(engine, dry_run=False)
    session = _session(engine)
    original = _move(session, source_id=502)
    reversal = _move(session, source_id=502, is_reversal=True)
    session.commit()
    assert original.is_reversal is False and reversal.is_reversal is True
    assert session.query(AccountMove).filter(
        AccountMove.source_type == "bank_entry",
        AccountMove.source_id == 502,
    ).count() == 2
    session.close()
    engine.dispose()


def test_other_source_type_keyspace_not_constrained(tmp_path):
    """对账引擎的 'bank_fee_entry'+调节项id 是另一个键空间，不受本索引约束。"""
    engine = _engine(tmp_path)
    apply(engine, dry_run=False)
    session = _session(engine)
    reconcile_a = AccountMove(
        ledger_id=1, name=f"MOVE-{uuid.uuid4().hex[:6]}",
        move_type="bank_fee_entry", date_l1=date(2026, 7, 1), state="posted",
        source_type="bank_fee_entry", source_id=7,
        is_reversal=False,
    )
    reconcile_b = AccountMove(
        ledger_id=1, name=f"MOVE-{uuid.uuid4().hex[:6]}",
        move_type="bank_fee_entry", date_l1=date(2026, 7, 1), state="posted",
        source_type="bank_fee_entry", source_id=7,
        is_reversal=False,
    )
    session.add(reconcile_a)
    session.add(reconcile_b)
    session.commit()
    persisted = session.query(AccountMove).filter(
        AccountMove.source_type == "bank_fee_entry",
        AccountMove.source_id == 7,
        AccountMove.is_reversal == False,
    ).all()
    assert sorted(m.id for m in persisted) == sorted([reconcile_a.id, reconcile_b.id]), \
        "对账键空间的两张凭证都应正常持久化，不被本索引拦截"
    assert INDEX_NAME in _index_names(engine), "约束存在，只是不覆盖 'bank_fee_entry' 键空间"
    session.close()
    engine.dispose()


def test_rollback_drops_index_keeps_data(tmp_path):
    """rollback 摘索引、保留数据；重复 rollback 幂等；再 apply 恢复约束。"""
    engine = _engine(tmp_path)
    apply(engine, dry_run=False)
    session = _session(engine)
    move = _move(session, source_id=503)
    session.commit()
    assert INDEX_NAME in _index_names(engine)

    rolled = rollback(engine, dry_run=False)
    assert rolled["result"] == "rolled_back"
    assert INDEX_NAME not in _index_names(engine)
    assert check(engine)["needs_migration"] is True
    session.expire_all()
    assert session.query(AccountMove).filter(
        AccountMove.id == move.id, AccountMove.source_id == 503).count() == 1

    again = rollback(engine, dry_run=False)
    assert again["result"] == "already_rolled_back"

    reapplied = apply(engine, dry_run=False)
    assert reapplied["result"] == "applied"
    assert INDEX_NAME in _index_names(engine)
    session.close()
    engine.dispose()


def test_existing_duplicate_blocks_apply(tmp_path):
    """冲突存量（同流水双正向凭证）：apply 阻断报告，不改写数据。"""
    engine = _engine(tmp_path)
    apply(engine, dry_run=False)
    rollback(engine, dry_run=False)  # 摘索引，造冲突存量
    session = _session(engine)
    _move(session, source_id=504)
    _move(session, source_id=504)
    session.commit()

    state = check(engine)
    assert state["blocked"] is True
    assert state["blockers"][0]["type"] == "duplicate_bank_entry_journal"
    with pytest.raises(ConstraintConflict) as exc:
        apply(engine, dry_run=False)
    assert "duplicate_bank_entry_journal" in str(exc.value)
    session.close()
    engine.dispose()

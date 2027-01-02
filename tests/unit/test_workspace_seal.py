"""隔离合成库，不使用实际恢复文件或运行历史可执行文件。"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from database import _make_engine, _request_write_perm

from backend.workspace_seal import (
    WorkspaceSealError, acquire_runtime_authority, bind_sqlite_writer, cancel_uninstalled_activation,
    finalize_offline_activation, prepare_offline_activation, seal_offline_copy,
)


def _initial(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, ledger_uid TEXT NOT NULL);
            CREATE TABLE expenses (id INTEGER PRIMARY KEY, account_id INTEGER, amount INTEGER);
            CREATE TABLE pending_command_confirms (token TEXT PRIMARY KEY);
            CREATE TRIGGER preexisting_expense_guard BEFORE UPDATE ON expenses WHEN NEW.amount < 0
              BEGIN SELECT RAISE(ABORT, 'protected accounting invariant'); END;
            INSERT INTO accounts VALUES (1, 'same-synthetic-ledger-uid');
            INSERT INTO expenses VALUES (10, 1, 58);
        """)


def _old_connection_denied(path: Path) -> None:
    with closing(sqlite3.connect(path)) as con:
        for sql in ("INSERT INTO expenses VALUES (500, 1, 99)",
                    "UPDATE expenses SET amount=0 WHERE id=10",
                    "DELETE FROM accounts WHERE id=1",
                    "INSERT INTO pending_command_confirms VALUES ('synthetic-no-op')"):
            with pytest.raises(sqlite3.OperationalError, match="no such function"):
                con.execute(sql)
        assert con.execute("SELECT amount FROM expenses").fetchall() == [(58,)]
        assert con.execute("SELECT ledger_uid FROM accounts").fetchall() == [("same-synthetic-ledger-uid",)]
        con.commit()


def _activated(root: Path):
    stage = root / "explicit-first-stage.sqlite3"
    _initial(stage)
    plan = prepare_offline_activation(root, expected_current_epoch=None, source_epoch=None, initialize=True)
    with pytest.raises(WorkspaceSealError, match="恢复未完成"):
        with acquire_runtime_authority(root):
            pytest.fail("待切换时不应打开服务")
    seal_offline_copy(root, stage, plan)
    path = root / "inventory.db"
    os.replace(stage, path)
    finalize_offline_activation(root, plan)
    return path, plan


def test_legacy_ordinary_connection_is_read_only_and_verified_new_writer_preserves_guard(tmp_path):
    db, plan = _activated(tmp_path)
    _old_connection_denied(db)

    with acquire_runtime_authority(tmp_path) as authority:
        assert authority.epoch == plan.epoch
        with closing(sqlite3.connect(db)) as con:
            bind_sqlite_writer(con, str(db), authority)
            with pytest.raises(sqlite3.IntegrityError, match="protected accounting invariant"):
                con.execute("UPDATE expenses SET amount=-1 WHERE id=10")
            con.rollback()
            con.execute("INSERT INTO expenses VALUES (11, 1, 36)")
            con.rollback()
            assert con.execute("SELECT amount FROM expenses").fetchall() == [(58,)]
            con.execute("INSERT INTO expenses VALUES (12, 1, 101)")
            con.commit()
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT amount FROM expenses ORDER BY id").fetchall() == [(58,), (101,)]


def test_live_runtime_prevents_restore_and_rollback_same_ledger_requires_new_epoch(tmp_path):
    db, original = _activated(tmp_path)
    stage = tmp_path / "offline-snapshot.sqlite3"
    stale = sqlite3.connect(db)
    try:
        with acquire_runtime_authority(tmp_path) as authority:
            with pytest.raises(WorkspaceSealError, match="仍在使用"):
                prepare_offline_activation(tmp_path, expected_current_epoch=original.epoch, source_epoch=original.epoch)
            bind_sqlite_writer(stale, str(db), authority)
            with closing(sqlite3.connect(stage)) as backup:
                stale.backup(backup)
        with pytest.raises(sqlite3.IntegrityError, match="workspace epoch not verified"):
            stale.execute("UPDATE expenses SET amount=59 WHERE id=10")
    finally:
        stale.close()
    plan = prepare_offline_activation(tmp_path, expected_current_epoch=original.epoch, source_epoch=original.epoch)
    assert plan.epoch != original.epoch
    with pytest.raises(WorkspaceSealError, match="不是已核对"):
        finalize_offline_activation(tmp_path, plan)
    with pytest.raises(WorkspaceSealError, match="恢复未完成"):
        with acquire_runtime_authority(tmp_path):
            pytest.fail("未安装新批次时不能解除待切换")
    seal_offline_copy(tmp_path, stage, plan)
    os.replace(stage, db)
    with pytest.raises(WorkspaceSealError, match="可能已安装"):
        cancel_uninstalled_activation(tmp_path, plan)
    finalize_offline_activation(tmp_path, plan)
    _old_connection_denied(db)
    with acquire_runtime_authority(tmp_path) as authority:
        assert authority.epoch == plan.epoch
        with closing(sqlite3.connect(db)) as con:
            bind_sqlite_writer(con, str(db), authority)
            assert con.execute("SELECT ledger_uid FROM accounts").fetchone() == ("same-synthetic-ledger-uid",)
            con.execute("UPDATE expenses SET amount=60 WHERE id=10")
            con.commit()
            assert con.execute("SELECT amount FROM expenses").fetchone() == (60,)


def test_absent_sidecar_and_verification_failure_never_initialized_implicitly(tmp_path):
    with pytest.raises(WorkspaceSealError):
        with acquire_runtime_authority(tmp_path):
            pytest.fail("没有工作区封印时不能加载")
    assert list(tmp_path.iterdir()) == []
    db, plan = _activated(tmp_path)
    wrong = tmp_path / "known-legacy-schema.sqlite3"
    _initial(wrong)
    assert plan.epoch
    os.replace(wrong, db)
    with pytest.raises(WorkspaceSealError, match="账务库恢复批次缺失"):
        with acquire_runtime_authority(tmp_path):
            pytest.fail("不相符的业务库不得自动补封印")


def test_explicit_cancel_before_install_keeps_the_original_batch(tmp_path):
    _, original = _activated(tmp_path)
    plan = prepare_offline_activation(tmp_path, expected_current_epoch=original.epoch, source_epoch=original.epoch)
    cancel_uninstalled_activation(tmp_path, plan)
    with acquire_runtime_authority(tmp_path) as authority:
        assert authority.epoch == original.epoch


def test_existing_engine_factory_registers_only_its_selected_runtime_authority(tmp_path):
    db, _ = _activated(tmp_path)
    with acquire_runtime_authority(tmp_path) as authority:
        valid = _make_engine(f"sqlite:///{db}", runtime_authority=authority)
        unbound = _make_engine(f"sqlite:///{db}")
        permission = _request_write_perm.set(True)
        try:
            with unbound.connect() as connection:
                assert connection.execute(text("SELECT amount FROM expenses")).scalar_one() == 58
                with pytest.raises(IntegrityError, match="workspace epoch not verified"):
                    connection.execute(text("UPDATE expenses SET amount=601 WHERE id=10"))
                connection.rollback()
            with valid.begin() as connection:
                connection.execute(text("UPDATE expenses SET amount=62 WHERE id=10"))
            with unbound.connect() as connection:
                assert connection.execute(text("SELECT amount FROM expenses")).scalar_one() == 62
        finally:
            _request_write_perm.reset(permission)
            valid.dispose()
            unbound.dispose()


def test_seal_preserves_quoted_table_identifiers_and_rejects_incomplete_manifest(tmp_path):
    stage = tmp_path / "quoted-table-stage.sqlite3"
    _initial(stage)
    with closing(sqlite3.connect(stage)) as con:
        # SQLite identifiers can contain a quote, spaces and punctuation; this
        # is a literal synthetic name, not an externally supplied SQL string.
        con.execute('CREATE TABLE "synthetic ""quoted""; item" (id INTEGER PRIMARY KEY, amount INTEGER)')
        con.execute('INSERT INTO "synthetic ""quoted""; item" VALUES (1, 23)')
        con.commit()
    plan = prepare_offline_activation(tmp_path, expected_current_epoch=None, source_epoch=None, initialize=True)
    seal_offline_copy(tmp_path, stage, plan)
    db = tmp_path / "inventory.db"
    os.replace(stage, db)
    finalize_offline_activation(tmp_path, plan)
    with closing(sqlite3.connect(db)) as con:
        # Match the persisted, old-format trigger definition byte-for-byte.
        # A new quoting library must not invalidate valid prior installations.
        legacy_sql = (
            'CREATE TRIGGER "workspace_epoch_update_synthetic ""quoted""; item" '
            'BEFORE UPDATE ON "synthetic ""quoted""; item" '
            'WHEN NOT EXISTS (SELECT 1 FROM inventory_workspace_epoch WHERE id=1 '
            'AND epoch=inventory_verified_workspace_epoch()) '
            "BEGIN SELECT RAISE(ABORT, 'workspace epoch not verified'); END"
        )
        assert con.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            ('workspace_epoch_update_synthetic "quoted"; item',)).fetchone() == (legacy_sql,)
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            con.execute('UPDATE "synthetic ""quoted""; item" SET amount=99 WHERE id=1')
        assert con.execute('SELECT amount FROM "synthetic ""quoted""; item"').fetchall() == [(23,)]
    with acquire_runtime_authority(tmp_path) as authority:
        with closing(sqlite3.connect(db)) as con:
            bind_sqlite_writer(con, str(db), authority)
            con.execute('UPDATE "synthetic ""quoted""; item" SET amount=? WHERE id=?', (24, 1))
            con.commit()
            assert con.execute('SELECT amount FROM "synthetic ""quoted""; item"').fetchall() == [(24,)]
            assert con.execute("SELECT amount FROM expenses WHERE id=10").fetchone() == (58,)
            with pytest.raises(sqlite3.Error, match="sealed|no such function"):
                con.execute("UPDATE inventory_workspace_epoch SET epoch=? WHERE id=1", ("f" * 32,))
            con.rollback()
            assert con.execute("SELECT epoch FROM inventory_workspace_epoch WHERE id=1").fetchone() == (plan.epoch,)
    # A deliberately damaged isolated synthetic copy cannot be accepted as a
    # complete sealed workspace. Never rebuild a missing on-disk guard at read.
    with closing(sqlite3.connect(db)) as con:
        con.execute('DROP TRIGGER "workspace_epoch_update_synthetic ""quoted""; item"')
        con.commit()
    with pytest.raises(WorkspaceSealError, match="写封印不完整"):
        with acquire_runtime_authority(tmp_path):
            pytest.fail("缺失动态表写封印时不得启动")

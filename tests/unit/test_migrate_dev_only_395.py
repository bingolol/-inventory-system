"""迁移只在开发环境生效：开发模式自动补结构，上线模式只读比对。

正反成对：同一份构造出结构漂移的库，开发模式补齐，上线模式报错且一个字节都不改。
上线产物里没有 migrations 包，所以上线分支不许 import 它——`run_schema_migrations`
被换成探针后仍不触发，才算真的没走迁移。
"""
import pytest
from sqlalchemy import inspect, text

import database
import workspace
from database import SchemaMismatchError
from test_support.db_builder import make_temp_file_db

ALL_MODEL_MODULES = ("models", "models_finance", "models_bank", "models_knowledge")
DRIFT_COLUMN = ("stock_moves", "cause_source_type")
DRIFT_TABLE = "bank_transaction_classifications"


@pytest.fixture
def drifted_engine():
    """建全表后摘掉一列一表，模拟「库落后于代码」。"""
    engine, _session, cleanup = make_temp_file_db("mig395_", models_modules=ALL_MODEL_MODULES)
    with engine.connect() as conn:
        conn.execute(text(f"ALTER TABLE {DRIFT_COLUMN[0]} DROP COLUMN {DRIFT_COLUMN[1]}"))
        conn.execute(text(f"DROP TABLE {DRIFT_TABLE}"))
        conn.commit()
    yield engine
    cleanup()


@pytest.fixture
def pristine_engine():
    engine, _session, cleanup = make_temp_file_db("mig395ok_", models_modules=ALL_MODEL_MODULES)
    from migrations.immutable_triggers import run as install_guards
    from migrations.ledger_identity import run as install_ledger_identity
    from migrations.pending_confirms import run as install_pending_confirmations
    install_ledger_identity(engine)
    install_pending_confirmations(engine)
    install_guards(engine)
    yield engine
    cleanup()


def _columns(engine, table):
    return {col["name"] for col in inspect(engine).get_columns(table)}


def _tables(engine):
    return set(inspect(engine).get_table_names())


def _use_engine(monkeypatch, engine):
    monkeypatch.setattr(database, "_engine", engine)


class TestDevModeStillMigrates:
    def test_missing_column_is_added_back(self, drifted_engine, monkeypatch, capsys):
        _use_engine(monkeypatch, drifted_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: False)

        database.init_db()

        assert DRIFT_COLUMN[1] in _columns(drifted_engine, DRIFT_COLUMN[0])
        assert f"[AutoMigrate] {DRIFT_COLUMN[0]}: added column {DRIFT_COLUMN[1]}" in capsys.readouterr().out

    def test_missing_table_is_created_back(self, drifted_engine, monkeypatch):
        _use_engine(monkeypatch, drifted_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: False)

        database.init_db()

        assert DRIFT_TABLE in _tables(drifted_engine)


class TestReleaseModeNeverMigrates:
    def test_structure_is_left_untouched_and_error_names_the_gaps(self, drifted_engine, monkeypatch):
        _use_engine(monkeypatch, drifted_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: True)

        with pytest.raises(SchemaMismatchError) as excinfo:
            database.init_db()

        message = str(excinfo.value)
        assert f"缺列 {DRIFT_COLUMN[0]}.{DRIFT_COLUMN[1]}" in message
        assert f"缺表 {DRIFT_TABLE}" in message
        assert DRIFT_COLUMN[1] not in _columns(drifted_engine, DRIFT_COLUMN[0])
        assert DRIFT_TABLE not in _tables(drifted_engine)

    def test_migration_entry_is_never_called(self, drifted_engine, monkeypatch):
        called = []
        monkeypatch.setattr(database, "run_schema_migrations", lambda engine: called.append(engine))
        _use_engine(monkeypatch, drifted_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: True)

        with pytest.raises(SchemaMismatchError):
            database.init_db()

        assert called == []

    def test_release_requires_document_guards(self, monkeypatch):
        engine, _, cleanup = make_temp_file_db("missing_guards_", models_modules=ALL_MODEL_MODULES)
        try:
            _use_engine(monkeypatch, engine)
            monkeypatch.setattr(workspace, "is_frozen", lambda: True)
            with pytest.raises(SchemaMismatchError, match="trg_posted_sale_orders_update") as excinfo:
                database.init_db()
            assert "trg_immutable_stock_moves" in str(excinfo.value)
            assert "trg_check_account_move_lines_INSERT" in str(excinfo.value)
            with engine.connect() as conn:
                assert not conn.execute(text(
                    "SELECT 1 FROM sqlite_master WHERE name='trg_posted_sale_orders_update'"
                )).first()
        finally:
            cleanup()

    @pytest.mark.parametrize("stale", [False, True])
    def test_release_detects_one_missing_or_stale_stock_guard(self, monkeypatch, stale):
        from posted_document_guards import declared_triggers

        engine, _, cleanup = make_temp_file_db("stock_guard_", models_modules=ALL_MODEL_MODULES)
        name = "trg_immutable_stock_moves"
        try:
            with engine.begin() as conn:
                for key, sql in declared_triggers():
                    if key == name:
                        if not stale:
                            continue
                        sql = sql.replace("BEFORE UPDATE ON", "BEFORE UPDATE OF quantity_l1 ON")
                    conn.exec_driver_sql(sql)
                before = dict(conn.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger'").all())
            assert (name in before) == stale
            _use_engine(monkeypatch, engine)
            monkeypatch.setattr(workspace, "is_frozen", lambda: True)
            with pytest.raises(SchemaMismatchError, match=name) as excinfo:
                database.init_db()
            assert str(excinfo.value).count("单据写保护缺失或过期") == 1
            with engine.connect() as conn:
                assert dict(conn.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger'").all()) == before
        finally:
            cleanup()

    def test_matching_schema_passes_without_touching_structure(self, pristine_engine, monkeypatch):
        _use_engine(monkeypatch, pristine_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: True)
        before = _tables(pristine_engine)

        database.init_db()

        assert _tables(pristine_engine) == before

    def test_missing_view_is_reported(self, pristine_engine, monkeypatch):
        with pristine_engine.connect() as conn:
            conn.execute(text(f"DROP VIEW {database.signed_ledger_view.VIEW_NAME}"))
            conn.commit()
        _use_engine(monkeypatch, pristine_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: True)

        with pytest.raises(SchemaMismatchError) as excinfo:
            database.init_db()

        assert f"缺视图 {database.signed_ledger_view.VIEW_NAME}" in str(excinfo.value)

    def test_stale_view_definition_is_reported(self, pristine_engine, monkeypatch):
        """视图还在但定义过期（升级改过定号 SQL）必须报红，不能只看名字存在。"""
        with pristine_engine.connect() as conn:
            conn.execute(text(f"DROP VIEW {database.signed_ledger_view.VIEW_NAME}"))
            conn.execute(text(
                f"CREATE VIEW {database.signed_ledger_view.VIEW_NAME} AS SELECT 1 AS aml_id"))
            conn.commit()
        _use_engine(monkeypatch, pristine_engine)
        monkeypatch.setattr(workspace, "is_frozen", lambda: True)

        with pytest.raises(SchemaMismatchError) as excinfo:
            database.init_db()

        message = str(excinfo.value)
        assert f"视图 {database.signed_ledger_view.VIEW_NAME} 定义与代码不一致" in message, message


class TestVerificationIsReadOnly:
    def test_passes_on_guarded_engine_without_maintenance_mode(self, pristine_engine, monkeypatch):
        """上线引擎挂着 DDL/DML 拦截；比对必须只靠读语句过守卫，不能靠维护窗口放行。"""
        guarded = database._make_engine(str(pristine_engine.url))
        try:
            with pytest.raises(Exception):
                guarded.connect().execute(text("CREATE TABLE probe_guard (id INTEGER)"))
            database.verify_schema_matches_models(guarded)
        finally:
            guarded.dispose()

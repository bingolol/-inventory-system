"""账本存储防线不变量 — 触发器层（不可变 UPDATE/DELETE + 行级约束）

防线由 migrations/immutable_triggers.py 建：分录行与真相源表禁改禁删，
分录行借贷互斥与非负、库存非负、单边金额为正由存储层强制，不留给应用代码。
用例直接对 temp file DB 执行 migration 后用原生 SQL 试写，断言 RAISE(ABORT)。
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from migrations.immutable_triggers import (
    _immutable_delete_triggers, _immutable_update_triggers, _row_constraint_triggers,
)
from migrations.immutable_triggers import run as run_immutable_triggers
from posted_document_guards import posted_document_triggers


@pytest.fixture(scope="function")
def guarded_session(db):
    run_immutable_triggers(db.bind)
    # 预置不可变表的行：BEFORE UPDATE/DELETE 触发器只对真实存在的行触发
    seed = [
        "INSERT INTO account_moves (id, ledger_id, move_type, date_l1) "
        "VALUES (1, 1, 'manual', '2026-01-01')",
        "INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
        "VALUES (1, 1, 1, 100.0, 0)",
        "INSERT INTO stock_moves (id, account_id, product_id, quantity_l1, unit_cost_l2, "
        "total_cost_l2, source_type, source_id) VALUES (1, 1, 1, 1, 1, 1, 'purchase_order', 1)",
        "INSERT INTO fixed_asset_depreciations (id, asset_id, account_id, period, amount_l2) "
        "VALUES (1, 1, 1, '2026-01', 1)",
        "INSERT INTO bank_transactions (id, account_id, bank_account_id, transaction_type, "
        "amount_l1, balance_after_l4, transaction_date_l1, flow_category_l2, is_reversed) "
        "VALUES (1, 1, 1, 'inflow', 1, 1, '2026-01-01', 'operating', 0)",
        "INSERT INTO intangible_asset_amortizations (id, asset_id, account_id, period, amount_l2) "
        "VALUES (1, 1, 1, '2026-01', 1)",
    ]
    for sql in seed:
        db.execute(text(sql))
    db.commit()
    return db


class TestMoveLineImmutable:
    @pytest.mark.parametrize(
        "sql,expected_fragment",
        [
            ("UPDATE account_move_lines SET debit_l2=1 WHERE id=1", "禁止 UPDATE"),
            ("UPDATE account_move_lines SET partner_id=99 WHERE id=1", "禁止 UPDATE"),
            ("UPDATE account_move_lines SET move_id=77 WHERE id=1", "禁止 UPDATE"),
            ("DELETE FROM account_move_lines WHERE id=1", "禁止 DELETE"),
        ],
        ids=["update_debit", "update_partner_field", "update_move_assignment", "delete_line"],
    )
    def test_immutable_write_rejected(self, guarded_session, sql, expected_fragment):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(sql))
        guarded_session.rollback()
        assert expected_fragment in str(excinfo.value)

    def test_update_reconciliation_state_passes(self, guarded_session):
        """核销状态推进（reconciled、amount_residual_l2）是生产核销流程的合法 UPDATE"""
        guarded_session.execute(text(
            "UPDATE account_move_lines SET reconciled=1, amount_residual_l2=0 WHERE id=1"
        ))
        row = guarded_session.execute(
            text("SELECT reconciled, amount_residual_l2 FROM account_move_lines WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (1, 0)

    def test_update_facts_via_orm_offset_passes_only_state_columns(self, guarded_session):
        """WHERE 不命中账务事实字段时触发器不拦（与生产 ORM 局部赋值形态一致）"""
        guarded_session.execute(text(
            "UPDATE account_move_lines SET amount_residual_l2=100 WHERE id=1"
        ))
        guarded_session.execute(text(
            "UPDATE account_move_lines SET amount_residual_l2=amount_residual_l2-10 WHERE id=1"
        ))
        row = guarded_session.execute(
            text("SELECT amount_residual_l2 FROM account_move_lines WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (90.0,)

    def test_delete_truth_source_tables_rejected(self, guarded_session):
        """5 张真相源表整行 DELETE 全部被拒（历史完整性保护）"""
        rejected = []
        for table in ("stock_moves", "account_moves", "fixed_asset_depreciations",
                      "bank_transactions", "intangible_asset_amortizations"):
            with pytest.raises(IntegrityError) as excinfo:
                guarded_session.execute(text(f"DELETE FROM {table} WHERE id=1"))
            guarded_session.rollback()
            assert "禁止 DELETE" in str(excinfo.value)
            rejected.append(table)
        assert len(rejected) == 5


class TestMoveLineRowConstraints:
    @pytest.mark.parametrize(
        "sql,expected_fragment",
        [
            ("INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
             "VALUES (2, 1, 1, 100.0, 50.0)", "借贷互斥"),
            ("INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
             "VALUES (2, 1, 1, -1.0, 0)", "非负"),
            ("INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
             "VALUES (2, 1, 1, 0, -1.0)", "非负"),
        ],
        ids=["both_sides_nonzero", "negative_debit", "negative_credit"],
    )
    def test_row_constraint_rejected(self, guarded_session, sql, expected_fragment):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(sql))
        guarded_session.rollback()
        assert expected_fragment in str(excinfo.value)

    @pytest.mark.parametrize(
        "write_sql,select_sql,expected_row",
        [
            ("INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
             "VALUES (2, 1, 1, 100.0, 0)",
             "SELECT debit_l2, credit_l2 FROM account_move_lines WHERE id=2", (100.0, 0)),
            # NULL 不归行级约束管（必填报错在应用层），触发器放行
            ("INSERT INTO account_move_lines (id, move_id, ledger_account_id) VALUES (2, 1, 1)",
             "SELECT debit_l2, credit_l2 FROM account_move_lines WHERE id=2", (None, None)),
        ],
        ids=["single_side", "null_amounts"],
    )
    def test_row_constraint_insert_passes(self, guarded_session, write_sql, select_sql, expected_row):
        guarded_session.execute(text(write_sql))
        row = guarded_session.execute(text(select_sql)).fetchone()
        guarded_session.rollback()
        assert row == expected_row


class TestInventoryRowConstraints:
    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO inventory (id, account_id, product_id, quantity_l4, average_cost_l4) "
            "VALUES (1, 1, 1, -5, 0)",
            "INSERT INTO inventory (id, account_id, product_id, quantity_l4, average_cost_l4) "
            "VALUES (1, 1, 1, 5, -0.5)",
        ],
        ids=["negative_quantity", "negative_average_cost"],
    )
    def test_insert_negative_rejected(self, guarded_session, sql):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(sql))
        guarded_session.rollback()
        assert "非负" in str(excinfo.value)

    def test_update_negative_quantity_rejected(self, guarded_session):
        guarded_session.execute(text(
            "INSERT INTO inventory (id, account_id, product_id, quantity_l4, average_cost_l4) "
            "VALUES (1, 1, 1, 5, 0.5)"
        ))
        guarded_session.commit()
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "UPDATE inventory SET quantity_l4=-1 WHERE id=1"
            ))
        guarded_session.rollback()
        assert "非负" in str(excinfo.value)


class TestSingleSideAmountNonZero:
    def test_insert_zero_payment_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO payments (id, account_id, payment_type, source_type, source_id, "
                "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
                "VALUES (1, 1, 'expense', 'expense', 1, 0, 0, 'company', '2026-01-01')"
            ))
        guarded_session.rollback()
        assert "不得为 0" in str(excinfo.value)

    @pytest.mark.parametrize(
        "write_sql,select_sql,expected_row",
        [
            ("INSERT INTO payments (id, account_id, payment_type, source_type, source_id, "
             "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
             "VALUES (1, 1, 'expense', 'expense', 1, 10.0, 0, 'company', '2026-01-01')",
             "SELECT amount_l1 FROM payments WHERE id=1", (10.0,)),
            # 红冲付款写负金额行（reversal_ops.py），是合法业务方向
            ("INSERT INTO payments (id, account_id, payment_type, source_type, source_id, "
             "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
             "VALUES (1, 1, 'expense', 'expense', 1, -10.0, 0, 'company', '2026-01-01')",
             "SELECT amount_l1 FROM payments WHERE id=1", (-10.0,)),
            ("INSERT INTO receipts (id, account_id, receipt_type, source_type, source_id, "
             "amount_l1, receipt_method, receipt_date_l1) "
             "VALUES (1, 1, 'sale', 'sale_order', 1, 5.0, 'company', '2026-01-01')",
             "SELECT amount_l1 FROM receipts WHERE id=1", (5.0,)),
            # 红冲收款写负金额行（reversal_ops.py），是合法业务方向
            ("INSERT INTO receipts (id, account_id, receipt_type, source_type, source_id, "
             "amount_l1, receipt_method, receipt_date_l1) "
             "VALUES (1, 1, 'sale', 'sale_order', 1, -5.0, 'company', '2026-01-01')",
             "SELECT amount_l1 FROM receipts WHERE id=1", (-5.0,)),
        ],
        ids=["payment_positive", "payment_negative_reversal",
             "receipt_positive", "receipt_negative_reversal"],
    )
    def test_amount_insert_passes(self, guarded_session, write_sql, select_sql, expected_row):
        guarded_session.execute(text(write_sql))
        row = guarded_session.execute(text(select_sql)).fetchone()
        guarded_session.rollback()
        assert row == expected_row


class TestGuardCompleteness:
    """防线安装完整性：安装后的触发器名集必须与 migration 声明的集合齐平。

    钉的是「声明了什么就必须装上什么」——声明变更（增删触发器）而安装没跟上时这里红。
    它不负责拦「测试或脚本里把触发器摘掉」：安装是幂等的 DROP+CREATE，重装会把集合补回，
    所以摘防线不会让本用例变红。摘防线的静态拦截由 G-51 判据负责（射程 tests/ 与 scripts/，
    要求摘除在同一函数内配对恢复）。期望集取自声明（各个 builder），不写数量字面量。
    """

    def _installed_names(self, db):
        return {row[0] for row in db.execute(
            text("SELECT name FROM sqlite_master WHERE type='trigger'")).fetchall()}

    def test_installed_trigger_set_matches_declaration(self, db):
        run_immutable_triggers(db.bind)
        declared = {name for name, _ in (
            _immutable_update_triggers() + _immutable_delete_triggers() + _row_constraint_triggers()
            + list(posted_document_triggers()))}
        assert declared == self._installed_names(db)

    def test_declaration_is_not_empty(self, db):
        """三个防线族各自有成员，防止声明表被清空后本类断言退化成空集对空集。"""
        assert len(_immutable_update_triggers()) > 0
        assert len(_immutable_delete_triggers()) > 0
        assert len(_row_constraint_triggers()) > 0
        assert list(posted_document_triggers())

    @pytest.mark.parametrize("dropped", [
        pytest.param("trg_immutable_stock_moves", id="摘 UPDATE 族成员"),
        pytest.param("trg_immutable_delete_account_moves", id="摘 DELETE 族成员"),
    ])
    def test_dropping_one_guard_breaks_the_set_then_reinstall_restores(self, db, dropped):
        """摘掉任一条防线 → 集合与声明表不等；重装 → 恢复。

        两族各摘一条：只摘 UPDATE 族时，DELETE 族的比对逻辑坏了也看不出来。
        摘是为了断言集合会变；装回来才让后面的用例不在这份无防线的库上跑（G-51）。
        """
        run_immutable_triggers(db.bind)
        declared = {name for name, _ in (
            _immutable_update_triggers() + _immutable_delete_triggers()
            + _row_constraint_triggers() + list(posted_document_triggers()))}

        db.execute(text(f"DROP TRIGGER IF EXISTS {dropped}"))
        after_drop = self._installed_names(db)
        assert dropped not in after_drop, after_drop
        assert declared != after_drop, "摘掉防线后集合仍与声明表相等，判据无效"

        run_immutable_triggers(db.bind)
        assert declared == self._installed_names(db), "重装后未恢复声明表"


@pytest.mark.parametrize("table", [
    "stock_moves", "account_moves", "account_move_lines", "bank_transactions",
    "fixed_asset_depreciations", "intangible_asset_amortizations",
])
def test_original_ids_and_replacement_are_blocked_even_on_default_connection(guarded_session, table):
    import sqlite3
    from contextlib import closing

    # 独立连接使用 SQLite 缺省配置，模拟其他工具打开同一份临时库。
    with closing(sqlite3.connect(guarded_session.bind.url.database)) as conn:
        original = conn.execute(f"SELECT * FROM {table} WHERE id=1").fetchall()
        assert len(original) == 1
        with pytest.raises(sqlite3.IntegrityError, match="禁止"):
            conn.execute(f"UPDATE {table} SET id=901 WHERE id=1")
        with pytest.raises(sqlite3.IntegrityError, match="禁止"):
            conn.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table} WHERE id=1")
        assert conn.execute(f"SELECT * FROM {table} WHERE id=1").fetchall() == original


def test_posted_move_cannot_gain_balanced_partner_lines(guarded_session):
    db = guarded_session
    db.execute(text("INSERT INTO account_moves (id, ledger_id, move_type, date_l1, state, amount_total_l2) "
                    "VALUES (2, 1, 'manual', '2026-01-01', 'draft', 202)"))
    add = ("INSERT INTO account_move_lines (move_id, ledger_account_id, debit_l2, credit_l2, partner_id) "
           "VALUES ")
    db.execute(text(add + "(2, 1, 202, 0, 10), (2, 2, 0, 202, NULL)"))
    db.execute(text("UPDATE account_moves SET state='posted' WHERE id=2"))
    db.commit()
    with pytest.raises(IntegrityError, match="禁止"):
        db.execute(text(add + "(2, 1, 0, 202, 10), (2, 1, 202, 0, 20)"))
    db.rollback()
    assert db.execute(text("SELECT partner_id, debit_l2, credit_l2 FROM account_move_lines "
                           "WHERE move_id=2 ORDER BY id")).all() == [(10, 202, 0), (None, 0, 202)]
    with pytest.raises(IntegrityError, match="禁止"):
        db.execute(text("UPDATE account_moves SET state='draft' WHERE id=2"))


def test_bank_replace_cannot_overwrite_active_reference_or_request_id(guarded_session):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(guarded_session.bind.url.database)) as conn:
        insert = ("INTO bank_transactions(account_id, bank_account_id, transaction_type, amount_l1, "
                  "balance_after_l4, transaction_date_l1, flow_category_l2, is_reversed, "
                  "reference_no, client_request_id_l1) VALUES "
                  "(1, 1, 'inflow', ?, 300, '2026-01-01', 'operating', 0, ?, ?)")
        conn.execute("INSERT " + insert, (202, "ref", "req"))
        for ref, req in [("ref", "other"), ("other", "req")]:
            with pytest.raises(sqlite3.IntegrityError, match="禁止"):
                conn.execute("INSERT OR REPLACE " + insert, (303, ref, req))
        assert conn.execute("SELECT amount_l1 FROM bank_transactions WHERE reference_no='ref'").fetchall() == [(202,)]
        conn.execute("UPDATE bank_transactions SET is_reversed=1 WHERE reference_no='ref'")
        conn.execute("INSERT " + insert, (404, "ref", "new"))
        assert conn.execute("SELECT amount_l1, is_reversed FROM bank_transactions "
                            "WHERE reference_no='ref' ORDER BY id").fetchall() == [(202, 1), (404, 0)]

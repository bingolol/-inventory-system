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
        "amount_l1, balance_after_l4, transaction_date_l1, flow_category_l2) "
        "VALUES (1, 1, 1, 'inflow', 1, 1, '2026-01-01', 'operating')",
        "INSERT INTO intangible_asset_amortizations (id, asset_id, account_id, period, amount_l2) "
        "VALUES (1, 1, 1, '2026-01', 1)",
    ]
    for sql in seed:
        db.execute(text(sql))
    db.commit()
    return db


class TestMoveLineImmutable:
    def test_update_move_line_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "UPDATE account_move_lines SET debit_l2=1 WHERE id=1"
            ))
        guarded_session.rollback()
        assert "禁止 UPDATE" in str(excinfo.value)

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

    def test_update_partner_field_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "UPDATE account_move_lines SET partner_id=99 WHERE id=1"
            ))
        guarded_session.rollback()
        assert "禁止 UPDATE" in str(excinfo.value)

    def test_update_move_assignment_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "UPDATE account_move_lines SET move_id=77 WHERE id=1"
            ))
        guarded_session.rollback()
        assert "禁止 UPDATE" in str(excinfo.value)

    def test_delete_move_line_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text("DELETE FROM account_move_lines WHERE id=1"))
        guarded_session.rollback()
        assert "禁止 DELETE" in str(excinfo.value)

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
    def test_insert_both_sides_nonzero_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
                "VALUES (2, 1, 1, 100.0, 50.0)"
            ))
        guarded_session.rollback()
        assert "借贷互斥" in str(excinfo.value)

    def test_insert_negative_debit_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
                "VALUES (2, 1, 1, -1.0, 0)"
            ))
        guarded_session.rollback()
        assert "非负" in str(excinfo.value)

    def test_insert_negative_credit_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
                "VALUES (2, 1, 1, 0, -1.0)"
            ))
        guarded_session.rollback()
        assert "非负" in str(excinfo.value)

    def test_insert_single_side_passes(self, guarded_session):
        guarded_session.execute(text(
            "INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2) "
            "VALUES (2, 1, 1, 100.0, 0)"
        ))
        row = guarded_session.execute(
            text("SELECT debit_l2, credit_l2 FROM account_move_lines WHERE id=2")
        ).fetchone()
        guarded_session.rollback()
        assert row == (100.0, 0)

    def test_insert_null_amounts_pass(self, guarded_session):
        """NULL 不归行级约束管（必填报错在应用层），触发器放行"""
        guarded_session.execute(text(
            "INSERT INTO account_move_lines (id, move_id, ledger_account_id) VALUES (2, 1, 1)"
        ))
        row = guarded_session.execute(
            text("SELECT debit_l2, credit_l2 FROM account_move_lines WHERE id=2")
        ).fetchone()
        guarded_session.rollback()
        assert row == (None, None)


class TestInventoryRowConstraints:
    def test_insert_negative_quantity_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO inventory (id, account_id, product_id, quantity_l4, average_cost_l4) "
                "VALUES (1, 1, 1, -5, 0)"
            ))
        guarded_session.rollback()
        assert "非负" in str(excinfo.value)

    def test_insert_negative_average_cost_rejected(self, guarded_session):
        with pytest.raises(IntegrityError) as excinfo:
            guarded_session.execute(text(
                "INSERT INTO inventory (id, account_id, product_id, quantity_l4, average_cost_l4) "
                "VALUES (1, 1, 1, 5, -0.5)"
            ))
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

    def test_insert_negative_payment_passes_for_reversal(self, guarded_session):
        """红冲付款写负金额行（reversal_ops.py），是合法业务方向"""
        guarded_session.execute(text(
            "INSERT INTO payments (id, account_id, payment_type, source_type, source_id, "
            "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
            "VALUES (1, 1, 'expense', 'expense', 1, -10.0, 0, 'company', '2026-01-01')"
        ))
        row = guarded_session.execute(
            text("SELECT amount_l1 FROM payments WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (-10.0,)

    def test_insert_positive_payment_passes(self, guarded_session):
        guarded_session.execute(text(
            "INSERT INTO payments (id, account_id, payment_type, source_type, source_id, "
            "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
            "VALUES (1, 1, 'expense', 'expense', 1, 10.0, 0, 'company', '2026-01-01')"
        ))
        row = guarded_session.execute(
            text("SELECT amount_l1 FROM payments WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (10.0,)

    def test_insert_negative_receipt_passes_for_reversal(self, guarded_session):
        """红冲收款写负金额行（reversal_ops.py），是合法业务方向"""
        guarded_session.execute(text(
            "INSERT INTO receipts (id, account_id, receipt_type, source_type, source_id, "
            "amount_l1, receipt_method, receipt_date_l1) "
            "VALUES (1, 1, 'sale', 'sale_order', 1, -5.0, 'company', '2026-01-01')"
        ))
        row = guarded_session.execute(
            text("SELECT amount_l1 FROM receipts WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (-5.0,)

    def test_insert_positive_receipt_passes(self, guarded_session):
        guarded_session.execute(text(
            "INSERT INTO receipts (id, account_id, receipt_type, source_type, source_id, "
            "amount_l1, receipt_method, receipt_date_l1) "
            "VALUES (1, 1, 'sale', 'sale_order', 1, 5.0, 'company', '2026-01-01')"
        ))
        row = guarded_session.execute(
            text("SELECT amount_l1 FROM receipts WHERE id=1")
        ).fetchone()
        guarded_session.rollback()
        assert row == (5.0,)


class TestGuardCompleteness:
    """防线安装完整性：安装后的触发器名集必须与 migration 声明的集合齐平。

    钉的是「声明了什么就必须装上什么」——声明变更（增删触发器）而安装没跟上时这里红。
    它不负责拦「测试或脚本里把触发器摘掉」：安装是幂等的 DROP+CREATE，重装会把集合补回，
    所以摘防线不会让本用例变红。摘防线的静态拦截由 G-51 判据负责（射程 tests/ 与 scripts/，
    要求摘除在同一函数内配对恢复）。期望集取自声明（三个 builder），不写数量字面量。
    """

    def _installed_names(self, db):
        return {row[0] for row in db.execute(
            text("SELECT name FROM sqlite_master WHERE type='trigger'")).fetchall()}

    def test_installed_trigger_set_matches_declaration(self, db):
        run_immutable_triggers(db.bind)
        declared = {name for name, _ in (
            _immutable_update_triggers() + _immutable_delete_triggers() + _row_constraint_triggers())}
        assert declared == self._installed_names(db)

    def test_declaration_is_not_empty(self, db):
        """三个防线族各自有成员，防止声明表被清空后本类断言退化成空集对空集。"""
        assert len(_immutable_update_triggers()) > 0
        assert len(_immutable_delete_triggers()) > 0
        assert len(_row_constraint_triggers()) > 0

    def test_dropping_one_guard_breaks_the_set(self, db):
        run_immutable_triggers(db.bind)
        declared = {name for name, _ in (
            _immutable_update_triggers() + _immutable_delete_triggers() + _row_constraint_triggers())}
        db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_stock_moves"))
        after_drop = self._installed_names(db)
        assert "trg_immutable_stock_moves" not in after_drop
        assert declared != after_drop
        # 摘是为了断言集合会变；装回来才让后面的用例不在这份无防线的库上跑（G-51）
        run_immutable_triggers(db.bind)
        assert declared == self._installed_names(db)

    def test_reinstall_restores_the_declared_set(self, db):
        run_immutable_triggers(db.bind)
        declared = {name for name, _ in (
            _immutable_update_triggers() + _immutable_delete_triggers() + _row_constraint_triggers())}
        db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_delete_account_moves"))
        assert declared != self._installed_names(db)
        run_immutable_triggers(db.bind)
        assert declared == self._installed_names(db)

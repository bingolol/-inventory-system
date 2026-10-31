"""6711 旧账审计与迁移计划：只读审计、dry-run、确认后才允许 apply。"""
import sqlite3

import pytest

from migrations.late_fee_6711 import apply_plan, audit_6711, build_plan, rollback_sql


def _db(tmp_path, *, include_blocker=False, include_candidate=True):
    path = tmp_path / "inventory.db"
    con = sqlite3.connect(path)
    con.executescript("""
        create table ledgers (id integer primary key, code text, name text);
        create table ledger_accounts (id integer primary key, ledger_id integer, code text, name text, is_active integer);
        create table account_moves (id integer primary key, name text, date_l1 text, source_model text,
                                    source_id integer, is_reversal integer default 0, reversed_entry_id integer);
        create table account_move_lines (id integer primary key, move_id integer, ledger_account_id integer,
                                         debit_l2 numeric, credit_l2 numeric);
        create table personal_advances (id integer primary key, account_id integer, advance_no text,
                                        advancer_name text, amount_l1 numeric, advance_date_l1 text,
                                        debit_account_code text, description text,
                                        settled_entity_type text, is_reversed integer default 0);
        insert into ledgers values (1, 'qiaoyou', '巧游');
        insert into ledger_accounts values (1, 1, '6711', '资产处置损失', 1);
    """)
    con.execute("insert into personal_advances values (24, 1, 'PA-2026-0024', '陈洪亮', 3.98, "
                "'2026-06-26 00:00:00', '6711', 'Q1所得税滞纳金', 'tax_late_fee', 0)")
    con.execute("insert into account_moves values (1, 'GEN-2026-0026', '2026-06-26', 'personal_advance', 24, 0, null)")
    con.execute("insert into account_move_lines values (1, 1, 1, 3.98, 0)")
    if include_candidate:
        con.execute("insert into personal_advances values (25, 1, 'PA-2026-0025', '陈洪亮', 0.01, "
                    "'2026-06-26 00:00:00', '6711', '滞纳金待确认', null, 0)")
        con.execute("insert into account_moves values (2, 'GEN-2026-0027', '2026-06-26', 'personal_advance', 25, 0, null)")
        con.execute("insert into account_move_lines values (2, 2, 1, 0.01, 0)")
    if include_blocker:
        con.execute("insert into account_moves values (3, 'MANUAL-1', '2026-06-26', null, null, 0, null)")
        con.execute("insert into account_move_lines values (3, 3, 1, 5, 0)")
    con.execute("insert into account_moves values (4, 'CLOSE-06', '2026-06-30', 'period_close', 0, 0, null)")
    con.execute("insert into account_move_lines values (4, 4, 1, 0, 3.98)")
    con.commit()
    con.close()
    return path


def test_audit_classifies_and_blocks_non_late_fee(tmp_path):
    result = audit_6711(_db(tmp_path, include_blocker=True))
    summary = result["summary"]
    assert summary["blocker"] == 1
    assert summary["candidate"] == 1
    assert summary["classified"] == 1
    assert summary["closing"] == 1
    plan = build_plan(result)
    assert plan["ready"] is False
    assert plan["blockers"]
    with pytest.raises(ValueError):
        apply_plan(result["db_path"], plan)


def test_plan_renames_account_even_when_ledger_has_no_6711_movements(tmp_path):
    path = _db(tmp_path, include_candidate=False)
    con = sqlite3.connect(path)
    con.execute("insert into ledgers values (2, 'draft', '草稿')")
    con.execute("insert into ledger_accounts values (2, 2, '6711', '资产处置损失', 1)")
    con.commit()
    con.close()

    result = audit_6711(path)
    plan = build_plan(result)
    assert plan["ready"] is True
    assert [item["ledger_id"] for item in plan["rename_accounts"]] == [1, 2]

    applied = apply_plan(path, plan)
    assert applied["renamed_accounts"] == 2
    con = sqlite3.connect(path)
    names = [row[0] for row in con.execute(
        "select name from ledger_accounts where code = '6711' order by ledger_id")]
    con.close()
    assert names == ["营业外支出—税收滞纳金", "营业外支出—税收滞纳金"]


def test_dry_run_plan_requires_candidate_confirmation_then_applies_only_metadata(tmp_path):
    path = _db(tmp_path)
    result = audit_6711(path)
    assert result["summary"]["blocker"] == 0
    plan = build_plan(result)
    assert plan["ready"] is False
    assert plan["pending_confirmation"][0]["advance_id"] == 25

    confirmed = build_plan(result, [25])
    assert confirmed["ready"] is True
    assert confirmed["balance_changes"] is False
    assert confirmed["voucher_changes"] is False

    before = sqlite3.connect(path)
    before_lines = before.execute("select count(*) from account_move_lines").fetchone()[0]
    before.close()

    applied = apply_plan(path, confirmed)
    assert applied["renamed_accounts"] == 1
    assert applied["backfilled_advances"] == 1

    con = sqlite3.connect(path)
    assert con.execute("select name from ledger_accounts where code='6711'").fetchone()[0] == "营业外支出—税收滞纳金"
    assert con.execute("select settled_entity_type from personal_advances where id=25").fetchone()[0] == "tax_late_fee"
    assert con.execute("select count(*) from account_move_lines").fetchone()[0] == before_lines
    con.close()

    sql = "\n".join(rollback_sql(confirmed))
    assert "资产处置损失" in sql
    assert "settled_entity_type = NULL" in sql

"""#337 红票级联凭证来源迁移：只读审计、dry-run 计划、逐行确认后 apply。

存量分叉三态取证：
- reclassify：source_id 是红票主键（历史红票级联写法 sale_return + 红票 id）；
- retained：source_id 是退货操作的合成时间戳键，不指向单据表，保持 sale_return；
- blocker：source_id 指向蓝票，语义不清，禁止迁移。
"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from migrations.immutable_triggers import _immutable_update_triggers
from migrations.red_voucher_source_ref import (
    apply_plan, audit_voucher_source, build_plan, rollback_sql,
)

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate_337_red_voucher_source.py"


def _db(tmp_path, *, include_retained=True, include_blocker=False):
    """临时库：account_moves + invoices 最小表，装 account_moves 不可变触发器
    （真实库由 init_db 安装，迁移要在带防线状态下验证摘除/重建）。"""
    path = tmp_path / "inventory.db"
    con = sqlite3.connect(path)
    con.executescript("""
        create table account_moves (id integer primary key, ledger_id integer,
                                    journal_id integer, name text, move_type text,
                                    date_l1 text, state text, ref text,
                                    source_type text, source_id integer,
                                    purchase_order_ref integer,
                                    amount_total_l2 numeric default 0,
                                    amount_untaxed_l2 numeric default 0,
                                    amount_tax_l2 numeric default 0,
                                    operator_id integer, posted_at text,
                                    reversed_entry_id integer,
                                    is_reversal integer default 0);
        create table invoices (id integer primary key, invoice_no text,
                               direction text, is_red_invoice integer);
    """)
    con.execute("insert into invoices values (11, 'RED-001', 'out', 1)")
    con.execute("insert into invoices values (12, 'BLUE-001', 'out', 0)")
    move_columns = ("id, ledger_id, name, move_type, date_l1, state, "
                    "source_type, source_id, is_reversal")
    # 红票级联存量：sale_return + 红票 id（历史写法）
    con.execute(f"insert into account_moves ({move_columns}) values "
                "(101, 1, 'RED-V-001', 'sale_return', '2026-06-20', 'posted', 'sale_return', 11, 0)")
    if include_retained:
        # 退货操作合成键（毫秒时间戳），不在发票表
        con.execute(f"insert into account_moves ({move_columns}) values "
                    "(102, 1, 'RET-V-001', 'sale_return', '2026-06-18', 'posted', 'sale_return', 1750000000000, 0)")
    if include_blocker:
        # source_id 指向蓝票：语义不清
        con.execute(f"insert into account_moves ({move_columns}) values "
                    "(103, 1, 'BLOCK-V-001', 'sale_return', '2026-06-19', 'posted', 'sale_return', 12, 0)")
    con.commit()
    for trg_name, trg_sql in _immutable_update_triggers():
        if trg_name == "trg_immutable_account_moves":
            con.execute(trg_sql)
    con.commit()
    con.close()
    return path


def _source_type(path, move_id):
    con = sqlite3.connect(path)
    try:
        return con.execute(
            "select source_type, source_id from account_moves where id = ?",
            (move_id,)).fetchone()
    finally:
        con.close()


def _run_script(args, path):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def test_trigger_blocks_source_type_update_before_migration(tmp_path):
    """迁移前置事实：不可变触发器拦 account_moves.source_type 的 UPDATE。"""
    path = _db(tmp_path, include_retained=False, include_blocker=False)
    con = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("update account_moves set source_type='invoice' where id=101")
    con.rollback()
    con.close()
    assert _source_type(path, 101) == ("sale_return", 11)


def test_audit_classifies_reclassify_retained_blocker(tmp_path):
    path = _db(tmp_path, include_retained=True, include_blocker=True)
    audit = audit_voucher_source(path)
    assert audit["summary"] == {
        "sale_return_moves": 3, "reclassify": 1, "retained": 1,
        "blocker": 1, "clean": False,
    }
    assert audit["reclassify"][0]["move_id"] == 101
    assert audit["reclassify"][0]["invoice_no"] == "RED-001"
    assert audit["retained"][0]["move_id"] == 102
    assert audit["blocker"][0]["move_id"] == 103

    plan = build_plan(audit)
    assert plan["ready"] is False
    assert plan["pending_confirmation"]
    with pytest.raises(ValueError):
        apply_plan(path, plan)
    assert _source_type(path, 101) == ("sale_return", 11)


def test_apply_requires_per_move_confirmation(tmp_path):
    """逐行确认关口：缺任一候选的确认即拒写。"""
    path = _db(tmp_path, include_retained=True, include_blocker=False)
    audit = audit_voucher_source(path)
    plan = build_plan(audit, confirmed_move_ids=[])
    assert plan["ready"] is False
    with pytest.raises(ValueError):
        apply_plan(path, plan)
    assert _source_type(path, 101) == ("sale_return", 11)


def test_apply_reclassifies_and_restores_trigger(tmp_path):
    """全确认后迁移生效；触发器原样重建，真违规仍被拦（防线成对验证）。"""
    path = _db(tmp_path, include_retained=True, include_blocker=False)
    audit = audit_voucher_source(path)
    plan = build_plan(audit, confirmed_move_ids=[101])
    assert plan["ready"] is True

    result = apply_plan(path, plan)
    assert result == {"reclassified_moves": 1}
    assert _source_type(path, 101) == ("invoice", 11)
    # 退货操作合成键凭证保持 sale_return
    assert _source_type(path, 102) == ("sale_return", 1750000000000)

    con = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("update account_moves set source_type='x' where id=101")
    con.rollback()
    con.close()

    assert any("UPDATE account_moves SET source_type = 'sale_return'" in s
               for s in rollback_sql(plan))


def test_script_dry_run_reports_plan_without_writing(tmp_path):
    path = _db(tmp_path, include_retained=True, include_blocker=False)
    proc = _run_script([], path)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "dry-run"
    assert payload["audit_summary"]["reclassify"] == 1
    assert payload["plan"]["ready"] is False
    assert _source_type(path, 101) == ("sale_return", 11)


def test_script_apply_without_confirmation_refuses(tmp_path):
    """--apply 无逐行确认：exit 3 拒写，库保持原状。"""
    path = _db(tmp_path, include_retained=True, include_blocker=False)
    proc = _run_script(["--apply"], path)
    assert proc.returncode == 3, (proc.returncode, proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["result"] == "needs_confirmation"
    assert [item["move_id"] for item in payload["pending_confirmation"]] == [101]
    assert _source_type(path, 101) == ("sale_return", 11)


def test_script_apply_with_full_confirmation_writes(tmp_path):
    path = _db(tmp_path, include_retained=True, include_blocker=False)
    proc = _run_script(
        ["--apply", "--confirm-move-id", "101",
         "--backup-dir", str(tmp_path / "bak")], path)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["result"] == {"reclassified_moves": 1}
    assert Path(payload["backup"]).exists()
    assert _source_type(path, 101) == ("invoice", 11)


def test_script_blocks_on_ambiguous_source(tmp_path):
    """source_id 指向蓝票的凭证：exit 2 阻断，不做任何写入。"""
    path = _db(tmp_path, include_retained=False, include_blocker=True)
    proc = _run_script(["--apply", "--confirm-move-id", "103"], path)
    assert proc.returncode == 2, (proc.returncode, proc.stdout)
    payload = json.loads(proc.stdout)
    assert payload["result"] == "blocked"
    assert _source_type(path, 103) == ("sale_return", 12)

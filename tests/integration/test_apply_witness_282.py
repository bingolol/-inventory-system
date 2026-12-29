"""#282：迁移/回填脚本的逐行确认关口，行为级钉死（subprocess 跑脚本本体）。

test_apply_witness_253.py / test_apply_witness_orm_253.py 已经钉过静态判据
（参数存在、关口在备份之前、只有 diff 行要确认），但那是文本级判据——
migrate_222104.py 就是靠 `--urban` 命中「操作者显式给金额」豁免漏了逐行确认。
本文件把两条脚本的关口钉到行为级（临时副本库 + 真实子进程）：

1. 不带确认直接 --apply：exit 2 拒写，库不动，不产生备份文件；
2. 确认的 id 不在计划内（单行场景的「部分确认」）：exit 2 拒写；
3. 全部确认：exit 0 真写入，备份才出现；
4. 正对照：不带 --apply 的审计/plan 模式不需要确认。

只跑临时副本库（每用例独立 OwnedTestWorkspace 形态的工作区），不碰
backend/inventory.db；真实库层面的迁移由主会话按 docs 走正式流程。
"""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_222104 = ROOT / "scripts" / "migrate_222104.py"
SCRIPT_VAT = ROOT / "scripts" / "backfill_vat_output_tax.py"
BACKEND = ROOT / "backend"

# 负债科目贷方 300 → 222104 带号余额 300；apply 需 --urban 300 才满足「拆分合计=余额」。
SEED_222104 = """
INSERT INTO ledgers (id, name, type, code) VALUES (1, '测试账本', 'company', 'test-282');
INSERT INTO ledger_accounts (id, ledger_id, code, name, account_type, is_leaf, is_active)
  VALUES (10, 1, '222104', '旧附加税', 'liability', 1, 1);
INSERT INTO ledger_accounts (id, ledger_id, code, name, account_type, is_leaf, is_active)
  VALUES (11, 1, '222110', '城建税', 'liability', 1, 1);
INSERT INTO account_moves (id, ledger_id, name, move_type, date_l1, state, source_type,
  source_id, amount_total_l2)
  VALUES (100, 1, 'seed', 'manual', '2026-01-01', 'draft', 'test_282_seed', 1, 300);
INSERT INTO account_move_lines (id, move_id, ledger_account_id, debit_l2, credit_l2)
  VALUES (200, 100, 10, 0, 300);
UPDATE account_moves SET state='posted' WHERE id=100;
"""

# 申报快照旧口径 100，属期内销项发票票面税额 120 → plan 判 diff（proposed=120）。
SEED_VAT = """
INSERT INTO accounts (id, name, type, code, taxpayer_type_l3, urban_tax_rate_tier_l3)
  VALUES (1, '测试账套', 'company', 'test-282', 'small_scale', 'city');
INSERT INTO vat_declarations (id, account_id, period, taxpayer_type, output_tax_l1,
  period_start, period_end, verification_status)
  VALUES (1, 1, '2026-01', 'small_scale', 100.00, '2026-01-01', '2026-01-31', 'pending');
INSERT INTO invoices (id, account_id, invoice_no, direction, invoice_type,
  amount_without_tax_l1, tax_amount_l1, amount_with_tax_l1, counterparty_name,
  seller_name, buyer_name, issue_date_l1, certification_status_l3, is_red_invoice,
  change_type_l1, review_status_l1)
  VALUES (1, 1, 'X001', 'out', 'ordinary', 600.00, 120.00, 720.00, '测试客户',
  '销方', '购方', '2026-01-15', 'n_a', 0, 'normal', 'not_required');
"""


@pytest.fixture()
def ws_env(tmp_path):
    """每用例独立测试工作区：INVENTORY_TEST_MODE 四件套 + 所有权标记。"""
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    run_id = uuid.uuid4().hex
    (root / ".inventory-test-workspace.json").write_text(
        json.dumps({"run_id": run_id, "root": str(root)}), encoding="utf-8")
    env = dict(os.environ)
    env.update({"INVENTORY_WORKSPACE": str(root),
                "INVENTORY_TEST_MODE": "1",
                "INVENTORY_TEST_RUN_ID": run_id,
                "PYTHONIOENCODING": "utf-8"})
    return root, env


def _bootstrap(root: Path, env: dict, seed_sql: str) -> None:
    """独立子进程里 init_db 建全表 + 裸 SQL 播种（ORM 写被守卫拦，夹具走 SQL）。"""
    script = (
        "import sys, sqlite3\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "import database\n"
        "database.init_db()\n"
        "con = sqlite3.connect(database.DB_PATH)\n"
        f"con.executescript({seed_sql!r})\n"
        "con.commit()\n"
        "con.close()\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", script], env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)
    assert done.returncode == 0, f"夹具播种失败：\n{done.stdout}\n{done.stderr}"


@contextlib.contextmanager
def _db(root: Path):
    con = sqlite3.connect(root / "inventory.db")
    try:
        yield con
    finally:
        con.close()


def _json_tail(text: str) -> dict:
    """取输出里的 JSON 主体：backfill --apply 会先打 init_db 的触发器日志再打 JSON。"""
    return json.loads(text[text.index("{"):])


def _run(env: dict, script, *args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), *args], env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)


class Test迁移脚本逐行确认关口:
    """migrate_222104.py：--confirm-account-id 逐行确认（#282 补的关口）。"""

    def test_不带确认直接apply被拒写(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_222104)
        result = _run(env, SCRIPT_222104, "--ledger-id", "1", "--apply")
        assert result.returncode == 2, result.stdout + result.stderr
        body = _json_tail(result.stderr)
        assert body["pending_ids"] == [10], body
        assert body["unconfirmed_ids"] == [10], body
        # 库必须没被改动：科目未停用、凭证数不变、且关口在备份之前（无备份文件）
        with _db(root) as con:
            active = con.execute(
                "SELECT is_active FROM ledger_accounts WHERE id=10").fetchone()[0]
            n_moves = con.execute("SELECT COUNT(*) FROM account_moves").fetchone()[0]
        assert active == 1, active
        assert n_moves == 1, n_moves
        assert not list(root.glob("inventory.db.bak.*")), "拒写时不得产生备份文件"

    def test_确认的id不在计划内仍被拒(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_222104)
        result = _run(env, SCRIPT_222104, "--ledger-id", "1", "--apply",
                      "--confirm-account-id", "999")
        assert result.returncode == 2, result.stdout + result.stderr
        body = _json_tail(result.stderr)
        assert body["unconfirmed_ids"] == [10], body
        with _db(root) as con:
            active = con.execute(
                "SELECT is_active FROM ledger_accounts WHERE id=10").fetchone()[0]
        assert active == 1, active
        assert not list(root.glob("inventory.db.bak.*")), "拒写时不得产生备份文件"

    def test_全确认才写入(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_222104)
        result = _run(env, SCRIPT_222104, "--ledger-id", "1", "--apply",
                      "--confirm-account-id", "10", "--urban", "300")
        assert result.returncode == 0, result.stdout + result.stderr
        body = json.loads(result.stdout)
        assert body["result"]["status"] == "migrated", body
        assert body["backup"], body
        with _db(root) as con:
            active = con.execute(
                "SELECT is_active FROM ledger_accounts WHERE id=10").fetchone()[0]
            lines = con.execute(
                "SELECT ledger_account_id, debit_l2, credit_l2 FROM account_move_lines "
                "WHERE move_id=(SELECT id FROM account_moves "
                "WHERE source_type='tax_222104_migration') ORDER BY id").fetchall()
        assert active == 0, active
        assert len(lines) == 2, lines  # 借 222104 / 贷 222110
        assert [10, 11] == [row[0] for row in lines], lines

    def test_dry_run不需要确认(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_222104)
        result = _run(env, SCRIPT_222104, "--ledger-id", "1")
        assert result.returncode == 0, result.stdout + result.stderr
        body = json.loads(result.stdout)
        assert body["mode"] == "audit", body
        assert body["audit"]["balance"] == "300.00", body


class Test回填脚本逐行确认关口:
    """backfill_vat_output_tax.py：--confirm-row 逐行确认（P1 关口的行为级钉死）。"""

    def test_不带确认直接apply被拒写(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_VAT)
        result = _run(env, SCRIPT_VAT, "--apply")
        assert result.returncode == 2, result.stdout + result.stderr
        body = _json_tail(result.stderr)
        assert body["pending_ids"] == [1], body
        assert body["unconfirmed_ids"] == [1], body
        with _db(root) as con:
            value, semantics = con.execute(
                "SELECT output_tax_l1, output_tax_semantics FROM vat_declarations "
                "WHERE id=1").fetchone()
        assert str(value) == "100", value  # 金额列没被改
        assert semantics is None, semantics
        assert not list(root.glob("inventory.db.bak.*")), "拒写时不得产生备份文件"

    def test_确认的id不在计划内仍被拒(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_VAT)
        result = _run(env, SCRIPT_VAT, "--apply", "--confirm-row", "999")
        assert result.returncode == 2, result.stdout + result.stderr
        body = _json_tail(result.stderr)
        assert body["unconfirmed_ids"] == [1], body
        with _db(root) as con:
            value = con.execute(
                "SELECT output_tax_l1 FROM vat_declarations WHERE id=1").fetchone()[0]
        assert str(value) == "100", value

    def test_全确认才写入(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_VAT)
        result = _run(env, SCRIPT_VAT, "--apply", "--confirm-row", "1")
        assert result.returncode == 0, result.stdout + result.stderr
        body = json.loads(result.stdout)
        assert body["result"]["changed"] == 1, body
        assert body["backup"], body
        with _db(root) as con:
            value, semantics = con.execute(
                "SELECT output_tax_l1, output_tax_semantics FROM vat_declarations "
                "WHERE id=1").fetchone()
        assert str(value) == "120", value
        assert semantics == "invoice_tax_total", semantics

    def test_check模式不需要确认(self, ws_env):
        root, env = ws_env
        _bootstrap(root, env, SEED_VAT)
        result = _run(env, SCRIPT_VAT)
        assert result.returncode == 0, result.stdout + result.stderr
        body = json.loads(result.stdout)
        assert body["mode"] == "check", body
        assert body["summary"].get("diff") == 1, body
        assert body["items"][0]["proposed"] == "120.00", body

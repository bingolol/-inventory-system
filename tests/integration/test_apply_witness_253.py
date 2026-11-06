"""#253：会改金额/税负的写库脚本必须带人证关口——逐行确认，不接受整表一键确认。

口径（bigboss 2026-11-05 拍板）：人证关口只加在**会改金额**的写库脚本上，
不给全部写库脚本加统一关口（全量加是每次都多一步，收益不匹配）。

本文件只跑临时副本库，不碰 backend/inventory.db。
"""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'audit_asset_category.py'


def _build_fixture(tmp_path: Path) -> Path:
    """造一个含脏资产类别的临时库（只建必要表）。"""
    db = tmp_path / 'fixture.db'
    con = sqlite3.connect(db)
    try:
        con.execute(
            'CREATE TABLE fixed_assets (id INTEGER PRIMARY KEY, account_id INTEGER, '
            'category TEXT, updated_at TEXT)')
        con.execute('CREATE TABLE intangible_assets (id INTEGER PRIMARY KEY, '
                    'account_id INTEGER, category TEXT, updated_at TEXT)')
        # 列与脚本 insert 一致：account_id / operation / entity_type / entity_id /
        # detail / operator / created_at
        con.execute('CREATE TABLE operation_logs (id INTEGER PRIMARY KEY, '
                    'account_id INTEGER, operation TEXT, entity_type TEXT, entity_id INTEGER, '
                    'detail TEXT, operator TEXT, created_at TEXT)')
        con.execute("INSERT INTO fixed_assets (id, account_id, category, updated_at) "
                    "VALUES (1, 1, '机器', '2026-01-01')")
        con.execute("INSERT INTO fixed_assets (id, account_id, category, updated_at) "
                    "VALUES (2, 1, '机器', '2026-01-01')")
        con.commit()
    finally:
        con.close()
    return db


def _run(db: Path, *extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), '--db', str(db), '--rename', '机器=机器设备', *extra],
        capture_output=True, text=True, encoding='utf-8', errors='replace')


class Test逐行确认关口:
    def test_不带确认直接apply被拒写(self, tmp_path):
        db = _build_fixture(tmp_path)
        result = _run(db, '--apply')
        assert result.returncode == 2, result.stdout + result.stderr
        assert '未逐行确认' in result.stderr, result.stderr
        # 库必须没被改动
        con = sqlite3.connect(db)
        try:
            cats = [r[0] for r in con.execute('SELECT category FROM fixed_assets ORDER BY id')]
        finally:
            con.close()
        assert cats == ['机器', '机器'], cats

    def test_只确认部分行仍被拒(self, tmp_path):
        db = _build_fixture(tmp_path)
        result = _run(db, '--apply', '--confirm-row', '1')
        assert result.returncode == 2, result.stdout + result.stderr
        body = json.loads(result.stderr)
        assert body['pending_row_ids'] == [2], body

    def test_全部确认才写入(self, tmp_path):
        db = _build_fixture(tmp_path)
        result = _run(db, '--apply', '--confirm-row', '1', '--confirm-row', '2')
        assert result.returncode == 1, result.stdout + result.stderr
        con = sqlite3.connect(db)
        try:
            cats = [r[0] for r in con.execute('SELECT category FROM fixed_assets ORDER BY id')]
            logs = con.execute('SELECT COUNT(*) FROM operation_logs').fetchone()[0]
        finally:
            con.close()
        assert cats == ['机器设备', '机器设备'], cats
        assert logs == 2, logs


class Test正对照:
    def test_故意少确认一行必须红(self, tmp_path):
        """反证：把第二行的确认去掉，即使第一行确认了也必须拒写。"""
        db = _build_fixture(tmp_path)
        result = _run(db, '--apply', '--confirm-row', '1')
        assert result.returncode == 2, '少确认一行却没被拦住'

    def test_dry_run不需要确认(self, tmp_path):
        db = _build_fixture(tmp_path)
        result = _run(db)
        assert result.returncode == 1, result.stdout + result.stderr
        plan = json.loads(result.stdout)['rename_plan']
        assert len(plan) == 2, plan
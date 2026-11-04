"""#199 扫描脚本：只读、必须显式指路、结果可核

脚本给总指挥在 master 上对真实账本跑一次，用来决定兼容分支删不删，
所以它自己绝不能写库，也不能猜默认库位置。
"""
import hashlib
import importlib.util
import sqlite3
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scan_legacy_password_format.py"


@pytest.fixture(scope="module")
def scanner():
    spec = importlib.util.spec_from_file_location("scan_legacy_199", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ledger(path: Path, rows):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, "
                     "password_hash TEXT, password_salt TEXT, account_id INTEGER)")
        conn.executemany("INSERT INTO users (username, password_hash, password_salt, account_id)"
                         " VALUES (?, ?, ?, ?)", rows)
        conn.commit()


@pytest.fixture
def ledger_db(tmp_path):
    db = tmp_path / "inventory.db"
    _ledger(db, [
        ("legacy-a", "hash-a", None, 1),
        ("legacy-b", "hash-b", None, 1),
        ("modern-c", "hash-c", "salt-c", 1),
    ])
    return db


class TestScanResult:

    def test_counts_legacy_and_total(self, scanner, ledger_db):
        report = scanner.scan(ledger_db)

        assert report["total_users"] == 3
        assert [row["username"] for row in report["legacy_users"]] == ["legacy-a", "legacy-b"]

    def test_scan_does_not_modify_db(self, scanner, ledger_db):
        before = hashlib.sha256(ledger_db.read_bytes()).hexdigest()

        scanner.scan(ledger_db)

        assert hashlib.sha256(ledger_db.read_bytes()).hexdigest() == before


class TestNoGuessedDefaults:

    def test_requires_explicit_target(self, scanner):
        with pytest.raises(SystemExit) as exc:
            scanner.resolve_db_path(None, None)
        assert "--workspace" in str(exc.value)

    def test_workspace_resolves_inventory_db(self, scanner, tmp_path):
        assert scanner.resolve_db_path(str(tmp_path), None) == tmp_path / "inventory.db"

    def test_missing_file_reported(self, scanner, tmp_path):
        with pytest.raises(SystemExit) as exc:
            scanner.scan(tmp_path / "nope.db")
        assert "不存在" in str(exc.value)

    def test_non_ledger_db_rejected(self, scanner, tmp_path):
        other = tmp_path / "inventory.db"
        with sqlite3.connect(other) as conn:
            conn.execute("CREATE TABLE stuff (id INTEGER)")
        other.touch()

        with pytest.raises(SystemExit) as exc:
            scanner.scan(other)
        assert "users 表" in str(exc.value)

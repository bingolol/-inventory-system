"""--check 要把「表结构未迁移」和「数据库未初始化」说清楚。"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.exc import OperationalError

# backend/scripts 是正式包、仓库根 scripts 是运维脚本目录，同名包会互相遮蔽；
# 这里按文件路径加载，确保测的是根 scripts 里那份（正常用法仍是 python scripts/... 直接执行）。
_SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'seed_knowledge_rules.py'
_spec = importlib.util.spec_from_file_location('seed_knowledge_rules', _SCRIPT)
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


class _FakeSession:
    def close(self):
        pass


def test_check_reports_missing_table_as_unmigrated_structure(monkeypatch, capsys):
    monkeypatch.setattr(
        seed, 'load_default_catalog', lambda: SimpleNamespace(rules=[], gaps=[]))
    monkeypatch.setattr(seed, 'SessionLocal', lambda: _FakeSession())

    def missing_table(db, catalog):
        raise OperationalError(
            'SELECT 1', {}, Exception('no such table: knowledge_rules'))

    monkeypatch.setattr(seed, 'check_catalog', missing_table)
    monkeypatch.setattr(sys, 'argv', ['seed_knowledge_rules.py', '--check'])

    assert seed.main() == 1
    assert '结构未迁移' in capsys.readouterr().out

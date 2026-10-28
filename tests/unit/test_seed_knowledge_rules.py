"""--check 要把「表结构未迁移」和「数据库未初始化」说清楚。"""
import sys
from types import SimpleNamespace

from sqlalchemy.exc import OperationalError

import scripts.seed_knowledge_rules as seed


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

"""测试规范元测试：确保单元测试遵守 docs/规范/测试规范.md。

规则来源：
- 禁用 sys.path.insert（AP-1）
- 禁止复制通用 db/client fixture（AP-2）；专用 fixture 必须命名明确并登记白名单
- 每个测试必须有断言
- 禁止在测试体内 pytest.skip（AP-3）
- 禁止连接真实数据库（AP-10）
- 测试数据禁止使用当前时间（可重复性）
- 禁止硬编码账号 ID（Account.id == 1 / *.account_id == 1）
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

UNIT_DIR = Path(__file__).resolve().parent
REPO_ROOT = UNIT_DIR.parents[1]
FRONTEND_UNIT_DIR = REPO_ROOT / "frontend" / "tests" / "unit"

ALLOWED_LOCAL_FIXTURES = {
    "test_ai_gateway.py": {
        "gateway_client": "只包装 AIGatewayMiddleware 的专用 TestClient",
        "op_client": "带操作结果的 AIGatewayMiddleware 专用 TestClient",
    },
    "test_product_commands.py": {"command_db": "需要 SessionLocal、写令牌与默认账本种子"},
    "test_partner_commands.py": {"command_db": "需要 SessionLocal、写令牌与默认账本种子"},
    "test_security.py": {"secure_db": "需要 SecureSession + DDL 守卫"},
    "test_reports_api.py": {"api_test_db": "API 报表测试需要独立科目表与种子数据"},
    "test_reports_bs.py": {"bs_test_db": "BS 测试需要独立科目表与种子数据"},
    "test_reports_cf.py": {"cf_test_db": "CF 测试需要银行科目表与种子数据"},
    "test_reports_dual.py": {"both_db": "对照测试需要预置总账分录"},
    "test_reports_engine.py": {"is_test_db": "利润表引擎测试需要独立科目表与种子数据"},
    "test_report_statement_reads_405.py": {
        "statement_reads_test_db": "报表读取适配器需要独立科目表与固定期末账种子",
    },
    "test_knowledge_rules_36.py": {
        "knowledge_client": "只挂知识规则路由与 BusinessError 处理的最小 FastAPI 客户端",
    },
    "test_knowledge_rules_37.py": {
        "knowledge_client": "只挂知识规则路由与 BusinessError 处理的最小 FastAPI 客户端",
    },
    "test_snapshot_trace.py": {
        "fresh_db": "快照追溯需要函数级隔离数据库",
        "seeded_db": "快照追溯需要预置账本、科目与分录",
    },
    # #350：取数适配器的用例要自己布置账本事实（凭证行、红蓝票、费用单、银行流水），
    # 每个用例的科目范围与来源都不同，共享 db 的固定种子表达不了。
    "test_snapshot_trace_source_350.py": {
        "ledger_db": "取数适配器需要独立账本：直写凭证行、红蓝票与银行流水后逐方法断言",
    },
}

ALLOWED_TIME_CALLS = {
    "test_auth_middleware.py": "令牌过期测试必须推进真实时间",
}

ALLOWED_SESSIONLOCAL = {
    "test_product_commands.py": "command_db 需要 SessionLocal + 写令牌与默认账本种子",
    "test_partner_commands.py": "command_db 需要 SessionLocal + 写令牌与默认账本种子",
}

# 这些文件的专用 fixture 已在 ALLOWED_LOCAL_FIXTURES 登记，允许自建内存引擎。
ALLOWED_ENGINE_FILES = {
    "test_reports_api.py",
    "test_reports_bs.py",
    "test_reports_cf.py",
    "test_reports_dual.py",
    "test_reports_engine.py",
    "test_report_statement_reads_405.py",
    "test_snapshot_trace.py",
    "test_security.py",
    # 存量库表结构升级要自建 :memory: 引擎：共享 db fixture 按现役模型建表，模拟不出旧库
    "test_c1_cost_foundation.py",
    # #350：SnapshotTraceSource 的取数要「真实账本事实」——直写凭证行、按科目取数，
    # 共享 db 的种子形状（默认账本 + 固定科目集）表达不了多套科目范围与红蓝票覆盖，
    # 且这些用例要断言「取出来的原料与账本事实一致」，必须自己布置账本。
    "test_snapshot_trace_source_350.py",
}

ALLOWED_FRONTEND_FILES = {}


def _attr_chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _decorators(fn):
    names = set()
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Call):
            dec = dec.func
        names.add(_attr_chain(dec))
    return names


def _is_fixture(fn):
    return "pytest.fixture" in _decorators(fn)


def _is_skipped(fn):
    return bool(_decorators(fn) & {
        "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
        "unittest.skip", "unittest.skipIf", "unittest.skipUnless",
    })


def _has_assertion(fn):
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            if chain in {"pytest.raises", "pytest.warns", "pytest.fail", "self.fail"}:
                return True
            if chain.startswith("self.assert"):
                return True
    return False


def _is_account_id_eq_1(node):
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or not isinstance(node.ops[0], ast.Eq):
        return False
    left = node.left
    if not isinstance(left, ast.Attribute):
        return False
    value = node.comparators[0]
    if not isinstance(value, ast.Constant) or value.value != 1:
        return False
    if left.attr == "account_id":
        return True
    if left.attr != "id":
        return False
    owner = left.value
    return (isinstance(owner, ast.Name) and owner.id == "Account") or (
        isinstance(owner, ast.Attribute) and owner.attr == "Account"
    )


def _import_aliases(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in {"create_engine", "sessionmaker", "SessionLocal"}:
                    aliases[alias.asname or alias.name] = alias.name
    return aliases


def _fixture_creates_db(fn, aliases):
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            tail = _attr_chain(node.func).split(".")[-1]
            tail = aliases.get(tail, tail)
            if tail in {"create_engine", "sessionmaker", "SessionLocal"} or tail.endswith("create_engine"):
                return True
    return False


def scan_python_source(filename: str, source: str) -> list[str]:
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            tail = aliases.get(chain.split(".")[-1], chain.split(".")[-1])
            if chain == "sys.path.insert":
                problems.append(f"{filename}:{node.lineno} 禁止 sys.path.insert（AP-1）")
            elif chain == "pytest.skip":
                problems.append(f"{filename}:{node.lineno} 测试体内禁止 pytest.skip（AP-3）")
            elif chain in {"datetime.now", "datetime.utcnow", "date.today", "time.time", "time.time_ns"} and filename not in ALLOWED_TIME_CALLS:
                problems.append(f"{filename}:{node.lineno} 测试数据禁止使用当前时间（{chain}）")
            elif tail in {"create_engine", "sessionmaker"} and filename not in ALLOWED_ENGINE_FILES:
                problems.append(f"{filename}:{node.lineno} 单元测试禁止自行创建数据库引擎，使用共享 db fixture")
            elif tail == "SessionLocal" and filename not in ALLOWED_SESSIONLOCAL:
                problems.append(f"{filename}:{node.lineno} 单元测试禁止直接使用 SessionLocal（AP-10）")
            if tail == "filter_by":
                for kw in node.keywords:
                    if kw.arg in {"id", "account_id"} and isinstance(kw.value, ast.Constant) and kw.value.value == 1:
                        problems.append(f"{filename}:{node.lineno} 禁止用 filter_by({kw.arg}=1) 硬编码账号 ID")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if ("sqlite://" in value and ":memory:" not in value) or "postgres" in value.lower() or "mysql" in value.lower():
                problems.append(f"{filename}:{node.lineno} 单元测试禁止连接真实数据库（AP-10）")
        if isinstance(node, ast.Compare) and _is_account_id_eq_1(node):
            problems.append(f"{filename}:{node.lineno} 禁止硬编码账号 ID（Account.id == 1 / *.account_id == 1）")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_fixture(node):
                name = node.name
                allowed = ALLOWED_LOCAL_FIXTURES.get(filename, {})
                if name in {"db", "client"}:
                    problems.append(f"{filename}:{node.lineno} 禁止复制共享 {name} fixture（AP-2）")
                elif (name.endswith("_db") or name.endswith("_client") or _fixture_creates_db(node, aliases)) and name not in allowed:
                    problems.append(f"{filename}:{node.lineno} 专用 fixture {name} 未登记白名单")
            if node.name.startswith("test") and not _is_skipped(node) and not _has_assertion(node):
                problems.append(f"{filename}:{node.lineno} 测试没有显式断言：{node.name}")
    return problems


def scan_python_tree(directory: Path) -> list[str]:
    problems = []
    for path in sorted(directory.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        problems.extend(scan_python_source(path.name, path.read_text(encoding="utf-8")))
    return problems


def scan_frontend_source(filename: str, source: str) -> list[str]:
    """前端扫描扩展点；ticket #45 启用对真实目录的扫描。"""
    if filename in ALLOWED_FRONTEND_FILES:
        return []
    problems = []
    if re.search(r"\.only\(", source):
        problems.append(f"{filename}: 禁止 .only")
    if re.search(r"\bsetTimeout\(", source):
        problems.append(f"{filename}: 禁止裸 setTimeout，改用 flushPromises/vi.waitFor")
    if re.search(r"\.skip\(", source):
        problems.append(f"{filename}: 禁止 .skip")
    return problems


def test_backend_unit_tests_follow_spec():
    problems = scan_python_tree(UNIT_DIR)
    assert not problems, "测试规范违规：\n" + "\n".join(problems)


def test_scanner_catches_injected_violations():
    bad = '''
import sys
from datetime import datetime
from database import SessionLocal
import pytest

sys.path.insert(0, "backend")

@pytest.fixture
def db():
    yield None

def test_no_assert(db):
    datetime.now()
    Account.id == 1
    "sqlite:///real.db"
    SessionLocal()
    pytest.skip("later")
'''
    problems = scan_python_source("test_sample.py", bad)
    joined = "\n".join(problems)
    for expected in (
        "sys.path.insert",
        "共享 db fixture",
        "没有显式断言",
        "当前时间",
        "Account.id == 1",
        "真实数据库",
        "SessionLocal",
        "pytest.skip",
    ):
        assert expected in joined, f"未捕获 {expected}：\n{joined}"


@pytest.mark.parametrize(
    "source,expected_fragment",
    [
        # fixture 里建引擎：必须先登记白名单
        ('''
import pytest
from sqlalchemy import create_engine

@pytest.fixture
def ledger():
    engine = create_engine("sqlite:///:memory:")
    yield engine

def test_ok(ledger):
    assert ledger is not None
''', "未登记白名单"),
        # 测试体内建引擎
        ('''
from sqlalchemy import create_engine as ce

def test_bad():
    engine = ce("sqlite:///:memory:")
    assert engine is not None
''', "禁止自行创建数据库引擎"),
        # 硬编码 id 过滤
        ('''
def test_bad(db):
    assert db.query(Account).filter_by(id=1).one() is not None
''', "filter_by(id=1)"),
    ],
    ids=["fixture建引擎", "体内建引擎", "硬编码id过滤"],
)
def test_g52_shape_is_flagged(source, expected_fragment):
    problems = scan_python_source("test_other.py", source)
    assert any(expected_fragment in p for p in problems)


def test_scanner_accepts_clean_source():
    good = '''
import pytest
from datetime import datetime

FIXED = datetime(2026, 1, 15)

@pytest.fixture
def ledger():
    return object()

def test_records_value(db, ledger):
    assert db is not None
    assert FIXED.year == 2026
'''
    assert scan_python_source("test_clean.py", good) == []


def test_specialized_fixtures_are_allowlisted():
    source = '''
import pytest

@pytest.fixture
def secure_db():
    yield None

def test_ok(secure_db):
    assert secure_db is None
'''
    assert scan_python_source("test_security.py", source) == []
    assert any("未登记白名单" in p for p in scan_python_source("test_other.py", source))


def test_time_calls_allowlisted_for_auth():
    source = '''
from datetime import datetime

def test_expired():
    assert datetime.now() is not None
'''
    assert scan_python_source("test_auth_middleware.py", source) == []
    assert any("当前时间" in p for p in scan_python_source("test_other.py", source))


def test_unit_conftest_uses_memory_db():
    source = (UNIT_DIR / "conftest.py").read_text(encoding="utf-8")
    assert "sqlite:///:memory:" in source
    assert "datetime.now(" not in source and "date.today(" not in source


def test_account_id_comparison_is_flagged():
    source = '''
def test_bad(db):
    assert db.query(Receipt).filter(Receipt.account_id == 1).all() == []
    assert db.query(Receipt).filter_by(account_id=1).all() == []
'''
    problems = scan_python_source("test_other.py", source)
    joined = "\n".join(problems)
    assert "account_id == 1" in joined
    assert "filter_by(account_id=1)" in joined


def test_frontend_scanner_catches_common_violations():
    source = "it.only('x', () => {}); setTimeout(() => {}, 0); it.skip('y', () => {})"
    problems = scan_frontend_source("Sample.test.js", source)
    assert len(problems) == 3


def test_frontend_unit_tests_follow_spec():
    problems = []
    for path in sorted(FRONTEND_UNIT_DIR.glob("*.test.js")):
        problems.extend(scan_frontend_source(path.name, path.read_text(encoding="utf-8")))
    assert not problems, "前端单元测试违规：\n" + "\n".join(problems)


def test_frontend_allowlist_can_exempt_file(monkeypatch):
    monkeypatch.setitem(ALLOWED_FRONTEND_FILES, "Legacy.test.js", "历史测试待迁移")
    assert scan_frontend_source("Legacy.test.js", "setTimeout(() => {}, 0)") == []

"""#243 同族：审计操作人在数据库层也不许有默认值。

代码路径的兜底（`kw.get('operator', 'user')` 之类）撤掉之后，列定义上再挂一个
`default="user"` 等于留了第二个来源：调用方不传，ORM 就补一个看起来真实的身份，
事后同样分不清「谁做的」和「没人填过」。这里三把锁一起钉：

1. 元数据级：全库任何名为 operator 的列都不许带 default；
2. 源码级：`backend/models*.py` 里 `operator = Column(...)` 出现 default 直接红，
   连还没进 metadata 的新表也拦得住；
3. 落库级：不给操作人就撞 NOT NULL，而不是悄悄补 'user'。

第 2 条自带反例：判据看不见违规写法就不算锁。
"""
import ast
import re
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

import models
import models_facts  # noqa: F401  业务事实表
import models_finance  # noqa: F401
import models_knowledge  # noqa: F401
import models_reporting  # noqa: F401  报表基准决定表
import models_tax_evidence  # noqa: F401
import models_todos  # noqa: F401
from database import Base

REPO_ROOT = Path(__file__).resolve().parents[2]
_MODELS_GLOB = re.compile(r"^models.*\.py$")


def _operator_columns_with_default(tree: ast.Module) -> list[int]:
    """`operator = Column(..., default=...)` 的行号；不给 default 的写法返回空。"""
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == "operator" for t in targets):
            continue
        if not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        func_name = getattr(func, "attr", None) or getattr(func, "id", None)
        if func_name not in ("Column", "mapped_column"):
            continue
        if any(kw.arg == "default" for kw in node.value.keywords):
            hits.append(node.lineno)
    return hits


def test_detector_sees_a_real_violation():
    """反例自检：判据必须认得出被点名的写法，否则第 2 条是空转的绿。"""
    tree = ast.parse(
        "operator = Column(String(20), nullable=False, default=\"user\")\n"
        "operator = mapped_column(String(50), default='system')\n"
        "operator = Column(String(50), nullable=False)\n"
    )
    assert _operator_columns_with_default(tree) == [1, 2]


def test_no_models_file_gives_the_operator_column_a_default():
    offenders = []
    for path in sorted((REPO_ROOT / "backend").glob("models*.py")):
        if not _MODELS_GLOB.match(path.name):
            continue
        hits = _operator_columns_with_default(ast.parse(path.read_text(encoding="utf-8")))
        offenders += [f"{path.name}:{line}" for line in hits]
    assert not offenders, (
        "这些操作人列还挂着默认值，调用方不传时会被补成一个看起来真实的操作人："
        + ", ".join(offenders))


def test_every_operator_column_in_metadata_has_no_default():
    """全库扫，一张表都不例外：操作人只能由调用方带入。"""
    offenders = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if column.name != "operator":
                continue
            if column.default is not None or column.server_default is not None:
                offenders.append(f"{table.name}.operator default={column.default}")
    assert not offenders, (
        "这些表的操作人列有默认值，等于在数据库层猜身份（#243）："
        + ", ".join(offenders))


def test_those_are_the_tables_we_checked():
    """正对照的底座：确认目标表真进了扫描范围，别用空集合假装通过。"""
    names = {t.name for t in Base.metadata.sorted_tables if any(
        c.name == "operator" for c in t.columns)}
    assert {"operation_logs", "audit_logs", "business_fact_records",
            "report_baseline_decisions"} <= names, names


def test_operation_log_without_operator_hits_not_null(db):
    """落库级：撤掉列默认后，缺操作人必须报错，而不是留下一行 'user'。"""
    db.add(models.OperationLog(account_id=1, operation="create", entity_type="product",
                               entity_id=1, detail="建商品"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_operation_log_with_operator_is_written_as_given(db):
    db.add(models.OperationLog(account_id=1, operation="create", entity_type="product",
                               entity_id=1, detail="建商品", operator="admin"))
    db.flush()
    assert db.query(models.OperationLog).one().operator == "admin"

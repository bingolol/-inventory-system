"""G-42 层级后缀属性访问护栏的票面用例与清单防呆。

SAMPLES 表（test_guard.py）已覆盖三段判据的合成好坏样例；这里补真实校验：
- 票面验收的必红/不红用例：真实文件在内存里变异（不落盘）后必须红；
- 排除清单防呆：宿主类型仍声明字段、宿主文件仍在读、名字仍未混进映射列——
  清单烂掉即红；
- 对照表唯一性：护栏只从 lineage.mapped_columns() 取数，不复制第二份列名集合；
- 边界形态显式不报红：getattr 字符串、跨关系链、self 访问、单条证据弱钉定。
"""
import ast
from pathlib import Path

from tests.guard import rules

REPO_ROOT = Path(__file__).resolve().parents[2]
BANK_RECONCILE = "backend/routers/bank_reconcile.py"


def _detect(rel: str, source: str) -> list:
    return list(rules._detect_g42(rel, ast.parse(source)))


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _class_field_names(tree: ast.Module, cls_name: str) -> set[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            return {
                stmt.target.id
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
    raise AssertionError(f"宿主类型 {cls_name} 在模块里找不到")


def test_amount_l2_typo_on_bank_statement_line_is_flagged():
    """验收用例（必红）：amount_l1 改成 amount_l2——对账单详情 GET 500 的缺陷形状。"""
    source = _read(BANK_RECONCILE)
    anchor = "float(l.amount_l1)"
    assert source.count(anchor) == 1, "变异锚点消失，先确认 bank_reconcile 的读法再改用例"
    mutated = source.replace(anchor, "float(l.amount_l2)")
    hits = _detect(BANK_RECONCILE, mutated)
    assert any("amount_l2" in v.message for v in hits), (
        "BankStatementLine 语境下读 amount_l2 未报红：" + "\n".join(v.render() for v in hits)
    )


def test_unmutated_bank_reconcile_stays_clean():
    """验收用例（不红）：现役代码访问真实映射列。"""
    assert _detect(BANK_RECONCILE, _read(BANK_RECONCILE)) == []


def test_result_object_fields_and_real_production_files_stay_clean():
    """验收用例（不红）：误报样本——测算结果对象的同后缀字段不是列名笔误。"""
    for rel in (
        "backend/engine_tax.py",
        "backend/commands/tax_declaration_commands.py",
    ):
        assert _detect(rel, _read(rel)) == [], rel


def test_exempt_result_object_fields_are_not_mapped_columns():
    """排除条目的必要性防呆：名字一旦真成了映射列，条目就该删。"""
    column_models = rules._g42_column_models()
    for entry in rules._G42_RESULT_OBJECT_FIELDS:
        assert entry.name not in column_models, (
            f"{entry.name} 已是映射列，排除条目过期：{entry.rel} {entry.host}"
        )


def test_exempt_host_types_still_declare_the_fields():
    """宿主类型仍以该名字声明字段；宿主改名或字段删除即清单烂掉，必须红。"""
    for entry in rules._G42_RESULT_OBJECT_FIELDS:
        module_name, cls_name = entry.host.split(".")
        fields = _class_field_names(ast.parse(_read(f"backend/{module_name}.py")), cls_name)
        assert entry.name in fields, f"{entry.host} 不再声明 {entry.name}，排除条目失效"


def test_exempt_entries_are_still_read_in_host_files():
    """宿主文件仍在读这些字段；访问消失后条目就是死条目，必须删。"""
    for entry in rules._G42_RESULT_OBJECT_FIELDS:
        tree = ast.parse(_read(entry.rel))
        found = any(
            isinstance(node, ast.Attribute) and node.attr == entry.name
            for node in ast.walk(tree)
        )
        assert found, f"{entry.rel} 已不再访问 {entry.name}，排除条目过期"


def test_guard_table_matches_lineage_registry():
    """对照表唯一性：护栏列集合就是 lineage.mapped_columns() 的键集，没有第二份。"""
    lineage = rules._g42_lineage()
    expected = {model: frozenset(cols) for model, cols in lineage.mapped_columns().items()}
    assert rules._g42_orm_columns() == expected
    tiered = [name for names in expected.values() for name in names if rules._g42_tiered(name)]
    assert tiered, "映射对照表里没有任何层级后缀列，判据已失效"


def test_boundaries_getattr_relationship_chain_self_are_not_covered():
    """边界形态显式不报红：getattr 字符串、跨关系链、self 访问。"""
    assert _detect("backend/demo.py", 'value = getattr(obj, "amount_l2")\n') == []
    assert _detect("backend/demo.py", "qty = p.inventory.quantity_l4\n") == []
    self_access = (
        "class Service:\n"
        "    def load(self):\n"
        "        return self.amount_l2\n"
    )
    assert _detect("backend/demo.py", self_access) == []


def test_weak_single_evidence_and_plain_attributes_are_not_flagged():
    """单条列名证据不定性；不带层级后缀的属性访问不归本规则管。"""
    weak_pin = (
        "def handle(asset):\n"
        "    year = asset.year\n"
        "    start = asset.start_date_l1\n"
    )
    assert _detect("backend/demo.py", weak_pin) == []
    assert _detect("backend/demo.py", "value = obj.description\n") == []

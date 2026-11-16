"""血缘影响查询（draw_lineage.py --impact）的门禁（#220）

票面钉两件事：

1. 查询断言：深层派生字段与跨模块读取字段的写入者/读取者非空（注册表里
   有的）且与注册表一致；派生链下游只走 @derives 的 from_fields 声明。
   断言全部落在 compute_impact 的结构上，不断言输出文案。
2. 无声明字段必须显式报「影响链不完整」，并给出缺口清单结论档
   （已补声明 / 已退出接口 / 候选退役），不许安静返回空。

scripts/draw_lineage.py 不在包里，按文件路径加载（与 #208 门禁同一写法）。

运行：pytest tests/invariants/test_lineage_impact_220.py -v
"""
import importlib.util
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _load_draw_lineage():
    script = Path(__file__).resolve().parents[2] / "scripts" / "draw_lineage.py"
    spec = importlib.util.spec_from_file_location("draw_lineage_impact_220", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def dl():
    return _load_draw_lineage()


@pytest.fixture(scope="module")
def registry(dl):
    from lineage import REGISTRY, load_declarations

    failures = load_declarations()
    assert not failures, f"声明模块导入失败: {failures}"
    return REGISTRY


def _registry_writer_funcs(reg, path):
    """注册表写入者的函数名去重视图（同一函数对同一字段只有一条有意义）。"""
    return sorted({w.func_qualname for w in reg.writers_for(path)})


def _registry_reader_funcs(reg, path):
    return sorted({r.func_qualname for r in reg.readers_for(path)})


def _derives_closure(reg, path):
    """从注册表独立重算 @derives 闭包，用于核对查询结果的下游集合。"""
    seen, fields = set(), set()

    def walk(node):
        if node in seen:
            return
        seen.add(node)
        for w in reg.writes:
            if w.is_derived and w.from_fields and node in w.from_fields:
                fields.add(w.field.path)
                walk(w.field.path)

    walk(path)
    return fields


class Test深层派生字段查询:
    """票面例一：LedgerAccountBalance.balance_l4（L4，@derives 派生自 L2）。"""

    field = "LedgerAccountBalance.balance_l4"

    def test_写入者非空且与注册表一致(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        reg_writers = registry.writers_for(self.field)
        assert reg_writers, "注册表里 balance_l4 必须有 @derives 写入声明"
        assert [w["func"] for w in impact["writers"]] == _registry_writer_funcs(
            registry, self.field), "写入者清单与注册表不一致"
        assert impact["writers"][0]["is_derived"] is True
        assert impact["writers"][0]["from_fields"] == [
            "AccountMoveLine.debit_l2", "AccountMoveLine.credit_l2"]

    def test_读取者与注册表一致(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        assert [r["func"] for r in impact["readers"]] == _registry_reader_funcs(
            registry, self.field), "读取者清单与注册表不一致"

    def test_声明归属为已补声明(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        assert impact["declaration"]["status"] == "已补声明"
        assert impact["warning"] is None


class Test深层派生且有出口层读取:
    """写入者/读取者都非空的派生字段（出口层展示读取，SCOPES 放行）。"""

    field = "BankReconciliation.book_balance_l4"

    def test_写入者读取者非空且与注册表一致(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        assert registry.writers_for(self.field) and registry.readers_for(self.field), (
            "注册表里该字段必须有写入者与读取者，断言才不是恒真")
        assert [w["func"] for w in impact["writers"]] == _registry_writer_funcs(
            registry, self.field)
        assert [r["func"] for r in impact["readers"]] == _registry_reader_funcs(
            registry, self.field)
        assert all(r["export_scope"] for r in impact["readers"]), (
            "L4 派生字段的读取者必须全在出口层")


class Test跨模块读取字段查询:
    """票面例二：StockMove.unit_cost_l2（引擎写入，派生到 Inventory 缓存）。"""

    field = "StockMove.unit_cost_l2"

    def test_写入者读取者非空且与注册表一致(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        assert registry.writers_for(self.field) and registry.readers_for(self.field), (
            "注册表里该字段必须有写入者与读取者，断言才不是恒真")
        assert [w["func"] for w in impact["writers"]] == _registry_writer_funcs(
            registry, self.field), "写入者清单与注册表不一致"
        assert [r["func"] for r in impact["readers"]] == _registry_reader_funcs(
            registry, self.field), "读取者清单与注册表不一致"

    def test_派生下游与注册表derives声明一致(self, dl, registry):
        impact = dl.compute_impact(registry, self.field)
        assert impact["downstream"]["fields"] == sorted(
            _derives_closure(registry, self.field)), "下游集合与注册表派生闭包不一致"
        assert "Inventory.average_cost_l4" in impact["downstream"]["fields"], (
            "@derives(Inventory.average_cost_l4, from_fields=[StockMove.unit_cost_l2]) "
            "必须出现在下游")
        assert "Inventory.quantity_l4" not in impact["downstream"]["fields"], (
            "quantity_l4 派生自 quantity_l1，不是本字段的下游——同函数并列写入不得混入")
        edge_funcs = {e["func"] for e in impact["downstream"]["edges"]
                      if e["to"] == "Inventory.average_cost_l4"}
        assert edge_funcs == {
            w.func_qualname for w in registry.writers_for("Inventory.average_cost_l4")
            if w.is_derived and self.field in (w.from_fields or [])}, (
            "下游边的函数必须来自注册表里的派生声明")


class Test无声明字段显式报缺:
    """未被声明覆盖的字段要明确输出影响链不完整，不许安静返回空。"""

    @pytest.mark.parametrize("field, status, conclusion", [
        pytest.param("BadDebt.original_amount_l1", "候选退役", "退出-候选退役",
                     id="候选退役档"),
        pytest.param("Account.taxpayer_id_l1", "已退出接口", "退出-非真相源",
                     id="退出接口档"),
    ])
    def test_退役档给结论(self, dl, registry, field, status, conclusion):
        """两个退役档位都给出显式结论与缺口警告，只换字段与期望值。"""
        impact = dl.compute_impact(registry, field)
        assert impact["declaration"]["status"] == status, impact["declaration"]
        assert impact["declaration"]["conclusion"] == conclusion, impact["declaration"]
        # 缺口清单行必须带理由（两类档位共同要求）
        assert impact["declaration"]["reason"], "缺口清单行必须带理由"
        assert impact["warning"] == dl.NO_DECLARATION_WARNING

    def test_清单外字段报新缺口(self, dl, registry):
        """注册表里没有的字段 → 报「未声明且无结论」缺口，并标 in_mapping=False。

        原名字还写着「并给拼写线索」，但 compute_impact 的返回结构里
        没有拼写建议字段（查过 scripts/draw_lineage.py:415-423 的返回键），
        那半句承诺没有对应实现，已从名字里去掉。
        """
        impact = dl.compute_impact(registry, "StockMove.no_such_field_l2")
        assert impact["declaration"]["status"] == "未声明且无结论"
        assert impact["declaration"]["in_mapping"] is False
        assert impact["warning"] == dl.NO_DECLARATION_WARNING


class Test报表定义与测试引用:
    def test_报表读取方按模块归组并带引用行号(self, dl, registry):
        impact = dl.compute_impact(registry, "StockMove.total_cost_l2")
        reg_readers = _registry_reader_funcs(registry, "StockMove.total_cost_l2")
        assert "generate_balance_sheet" in reg_readers, (
            "注册表里 balance_sheet 必须读取该字段，断言才不是恒真")
        by_module = {r["module"]: r for r in impact["reports"]}
        assert "crud.finance.balance_sheet" in by_module
        sheet = by_module["crud.finance.balance_sheet"]
        assert sheet["functions"] == ["generate_balance_sheet"]
        assert sheet["report_name"], "报表名取模块 docstring，不得为空"
        assert sheet["field_refs"]["StockMove.total_cost_l2"], "模块内引用行号不得为空"

    def test_测试引用扫描返回文件与行号(self, dl):
        hits = dl.find_test_references("StockMove.unit_cost_l2")
        assert hits, "tests/ 里有引用该字段的测试，扫描不得为空"
        for hit in hits:
            assert hit["file"].startswith("tests/")
            assert hit["lines"] and all(isinstance(n, int) and n > 0 for n in hit["lines"])


class Test单一接入清单:
    def test_脚本不自带第二份模块清单(self, dl):
        """--trace 与 --impact 的声明加载只走 backend/lineage/loader.py；
        脚本源码里出现任何接入清单条目都意味着第二份清单出现了。"""
        source = Path(dl.__file__).read_text(encoding="utf-8")
        for module_name in ("engine_ledger", "commands.orders._order", "mcp_server.tools"):
            assert module_name not in source, (
                f"draw_lineage.py 里出现了 {module_name}——接入清单只能有一份"
                "（backend/lineage/loader.py）")

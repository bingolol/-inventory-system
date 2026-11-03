"""血缘声明的列引用形式与 import 期存在性校验（#204 T1）

现状动机：@writes/@reads/@derives 只接字符串路径，与真实 ORM 列之间没有校验。
实测把 `@writes("StockMove.unitc_cost_l2")` 与 `@reads("TotallyBogusModel.nope_l2")`
注入注册表后 validate_invariants() 返回 0 违规 —— 声明表可以凭空指向不存在的列。

本文件钉住 #204 落地的四条口径：
1. 列引用形式（`@writes(StockMove.unit_cost_l2)`）：层级取自字段名后缀，来源取自
   列元数据 source，不再手写；字符串形式本轮并存（收缩与删除在 #207）。
2. 两种写法都在装饰器求值（= 模块 import）时对照 SQLAlchemy 映射校验存在性。
3. 层级只剩一份真相：列上的 info["tier"] 副本已删除，注释 [L?-] 前缀与后缀
   不一致/缺失即报错。
4. 「谁接入了血缘」只有一张清单，由 lineage 自己加载全部声明（含 #204 实测漏报的
   9 个模块与 MCP 侧声明）。

运行：pytest tests/invariants/test_lineage_column_ref.py -v
"""
import ast
import importlib.util
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
REPO_ROOT = BACKEND_DIR.parent


@pytest.fixture
def clean_registry():
    """隔离注册表：用例往全局表里塞的记录不留给下一份用例。"""
    from lineage import REGISTRY

    saved_writes = list(REGISTRY.writes)
    saved_reads = list(REGISTRY.reads)
    yield REGISTRY
    REGISTRY._writes[:] = saved_writes
    REGISTRY._reads[:] = saved_reads


def _exec_source(tmp_path: Path, source: str, name: str):
    """把源码写成临时模块并 import，让装饰器在真实 import 路径上求值。"""
    path = tmp_path / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Test列引用形式:
    def test_列引用声明注册路径与层级与来源(self, clean_registry):
        """@writes(StockMove.unit_cost_l2) 不带 tier/source：路径由列反推，层级取后缀，来源取列元数据"""
        from lineage import writes
        from models import StockMove

        before = len(clean_registry.writes)

        @writes(StockMove.unit_cost_l2)
        def inbound(self):
            return None

        rec = clean_registry.writes[before]
        assert rec.field.path == "StockMove.unit_cost_l2"
        assert rec.tier == "L2", "层级应取自字段名后缀，不再手写"
        assert rec.source == "engine", "来源应取自列元数据 info['source']"

    def test_列引用声明不存在的字段_装饰即失败(self, clean_registry, tmp_path):
        """真实写法是 `@writes(StockMove.unitc_cost_l2)`：列名拼错在装饰器求值前就炸，
        错误同时点名模型与字段 —— 模块 import 失败，静默入表是 #204 前的行为。"""
        source = (
            "from lineage import writes\n"
            "from models import StockMove\n\n"
            "@writes(StockMove.unitc_cost_l2)\n"
            "def inbound():\n    return None\n"
        )
        with pytest.raises(AttributeError) as exc:
            _exec_source(tmp_path, source, "bogus_column_ref_decl")
        message = str(exc.value)
        assert "StockMove" in message and "unitc_cost_l2" in message

    def test_声明参数既不是列也不是字符串_报错说清两种写法(self, clean_registry):
        from lineage import LineageDeclarationError, writes

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(None)
            def inbound():
                return None
        message = str(exc.value)
        assert "列引用" in message and "Model.field" in message

    def test_列引用声明无层级后缀的列_装饰即失败(self, clean_registry):
        """后缀是层级唯一真相：没有 _l1~_l4 的列无法由列引用形式声明"""
        from lineage import LineageDeclarationError, writes
        from models import SaleOrder

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(SaleOrder.status)
            def mark(self):
                return None
        assert "SaleOrder.status" in str(exc.value)

    def test_字符串声明不存在的字段_import_即失败(self, tmp_path):
        """票面 AC1：错误字符串声明的模块导入失败，错误指明模型与字段"""
        from lineage import LineageDeclarationError

        source = (
            "from lineage import writes, TIER_L2\n\n"
            '@writes("StockMove.unitc_cost_l2", tier=TIER_L2, source="engine")\n'
            "def inbound():\n    return None\n"
        )
        with pytest.raises(LineageDeclarationError) as exc:
            _exec_source(tmp_path, source, "bogus_field_decl")
        assert "StockMove" in str(exc.value) and "unitc_cost_l2" in str(exc.value)

    def test_字符串声明不存在的模型_import_即失败(self, tmp_path):
        """票面 AC1：模型名不存在同样在 import 期失败（旧实测漏洞的另一半）"""
        from lineage import LineageDeclarationError

        source = (
            "from lineage import reads, TIER_L2\n\n"
            '@reads("TotallyBogusModel.nope_l2", tier=TIER_L2, source="engine")\n'
            "def show():\n    return None\n"
        )
        with pytest.raises(LineageDeclarationError) as exc:
            _exec_source(tmp_path, source, "bogus_model_decl")
        assert "TotallyBogusModel" in str(exc.value)

    def test_字符串声明的列注释缺层级前缀_import_即失败(self, tmp_path):
        """进入血缘的列必须有 [L?-...] 注释前缀：拿一个没前缀的真实列验证判据生效"""
        from lineage import LineageDeclarationError

        # BankStatement.opening_balance_l1 有 _l1 后缀但注释里没有任何层级前缀，
        # 且不在声明清单里 —— 声明它就必须在 import 期被拦下。
        source = (
            "from lineage import writes, TIER_L1\n\n"
            '@writes("BankStatement.opening_balance_l1", tier=TIER_L1, source="external")\n'
            "def seed():\n    return None\n"
        )
        with pytest.raises(LineageDeclarationError) as exc:
            _exec_source(tmp_path, source, "missing_prefix_decl")
        assert "BankStatement.opening_balance_l1" in str(exc.value)

    def test_模型图内的声明延后到第一次跑判据(self):
        """唯一允许「不在装饰那一刻报错」的窗口：声明模块本身在 models 的 import 链上

        实测 policy/entity_profile.py 由 models → policy/__init__ 拖进来，那一刻
        Account 还没定义，只能排队。排队条目必须由 flush 补做，否则这批声明永久免检。
        """
        from lineage import LineageDeclarationError, registry

        registry._PENDING.append(("StockMove.unitc_cost_l2", "@writes", False))
        registry._PENDING.append(("Inventory.quantityl4", "@reads", False))
        with pytest.raises(LineageDeclarationError) as exc:
            registry.flush_pending_validations()
        message = str(exc.value)
        assert "unitc_cost_l2" in message and "quantityl4" in message, (
            "中途抛会把队列剩下的条目丢掉，那些声明就永久免检了")
        assert not registry._PENDING, "报错后不能把坏声明留在队列里"

    def test_真实模型图里的延后条目已全部补做(self):
        """policy.entity_profile 那条 @reads 走的就是延后通道：flush 后队列必须空"""
        from lineage import load_declarations, registry

        load_declarations()
        assert registry._PENDING == [], "还有声明没做存在性校验"
        registry.flush_pending_validations()


class Test层级单一真相:
    def test_列元数据不再有层级副本(self):
        """info['tier'] 副本删除后不得回来：层级唯一真相是字段名后缀"""
        from models import Account  # noqa: F401  触发映射注册
        from database import Base

        carried = []
        for mapper in Base.registry.mappers:
            cls = mapper.class_
            for column in cls.__table__.columns:
                if "tier" in (column.info or {}):
                    carried.append(f"{cls.__name__}.{column.key}")
        assert not carried, f"列元数据里仍有层级副本: {carried}"

    def test_注释前缀与后缀一致的扫描判据已接进注册表校验(self):
        """TS07 存在于 validate_invariants() 的判据集合里，全仓注释冲突为 0"""
        from lineage import load_declarations, validate_invariants

        load_declarations()
        violations = validate_invariants()
        conflicting = [v for v in violations if v.code in ("TS06", "TS07")]
        assert not conflicting, "层级副本/注释前缀违规:\n" + "\n".join(
            f"[{v.code}] {v.message}" for v in conflicting
        )

    def test_9处矛盾列已按后缀定性为L1(self):
        """Invoice 3 列 + IncomeTaxDeclaration 6 列：info 写 L2、后缀写 L1，以后缀为准"""
        from models import Invoice
        from models_finance import IncomeTaxDeclaration

        assert Invoice.booked_date_l1.comment.startswith("[L1-")
        assert Invoice.review_status_l1.comment.startswith("[L1-")
        assert Invoice.review_reason_l1.comment.startswith("[L1-")
        for name in ("operating_revenue_l1", "operating_cost_l1", "tax_and_surcharge_l1",
                     "operating_expenses_l1", "actual_profit_l1", "tax_rate_l1"):
            column = IncomeTaxDeclaration.__table__.columns[name]
            assert "tier" not in (column.info or {}), f"{name} 仍带层级副本"


class Test声明清单合一:
    def _declaring_modules(self) -> set[str]:
        """AST 扫出所有真的写了血缘装饰器的模块（点号名），作为清单的对照基准。"""
        found = set()
        for path in sorted(list((REPO_ROOT / "backend").rglob("*.py"))
                           + list((REPO_ROOT / "mcp_server").rglob("*.py"))):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if any(part in rel for part in ("/migrations/", "/scripts/", "/ARCHIVE/")):
                continue
            if "lineage" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    for dec in node.decorator_list:
                        if isinstance(dec, ast.Call) and getattr(dec.func, "id", "") in (
                                "writes", "reads", "derives"):
                            found.add(path)
        names = set()
        for path in found:
            parts = list(path.relative_to(REPO_ROOT).parts)
            assert parts[0] in ("backend", "mcp_server"), f"意外位置: {path}"
            base = parts[1:]
            if base[-1] == "__init__.py":
                base = base[:-1]
            else:
                base[-1] = base[-1][:-3]
            name = ".".join(base)
            if parts[0] == "mcp_server":
                name = f"mcp_server.{name}"
            names.add(name)
        return names

    def test_清单与真实声明双向相等(self):
        """三处手写清单合一后不得再漂移：漏一个模块=它的声明对门禁不可见，多一个是死条目"""
        from lineage import declaration_module_names

        derived = self._declaring_modules()
        declared = declaration_module_names()
        assert declared - derived == set(), f"清单里的死条目（该模块没有血缘声明）: {sorted(declared - derived)}"
        assert derived - declared == set(), f"清单漏掉的声明模块: {sorted(derived - declared)}"

    def test_实测漏报的模块与MCP侧声明进入注册表(self):
        """#204 实测漏报：engine_income_tax 等模块 + mcp_server.tools 的两条 @reads"""
        from lineage import load_declarations

        # 只断言「加载后这些声明在表里可见」，不清空注册表：装饰器只在模块第一次
        # import 时求值，reset() 后重跑 import 是空操作，会让用例随执行顺序假红。
        load_declarations()
        from lineage import REGISTRY

        read_fields = {r.field.path for r in REGISTRY.reads}
        assert "Product.purchase_price_l3" in read_fields, "mcp_server.tools 的 @reads 未被加载"
        assert "Product.sale_price_l3" in read_fields, "mcp_server.tools 的 @reads 未被加载"
        assert "TaxpayerTypeHistory.taxpayer_type_l3" in read_fields, "engine_income_tax 的 @reads 未被加载"
        assert REGISTRY.writes, "加载后注册表为空，判据形同失效"

    def test_清单里没有不存在的模块(self):
        """清单写错名字会静默少加载：逐个确认可导入"""
        from lineage import load_declarations

        failures = load_declarations()
        assert not failures, f"声明模块导入失败: {failures}"


class Test死代码已清:
    def test_零调用的导出与函数属性已删除(self, clean_registry):
        # clean_registry 不是可选项：这里真的对 StockMove.unit_cost_l2 求值了一次
        # @writes，不还原的话同 worker 后面的 TS01/AS-09 会被这条测试自己判成双算法。
        import lineage
        from lineage import writes
        from models import StockMove

        for gone in ("build_lineage_graph", "get_writers_for", "get_readers_for"):
            assert not hasattr(lineage, gone), f"{gone} 仍被导出（实测零消费者）"

        @writes(StockMove.unit_cost_l2)
        def inbound():
            return None

        for attr in ("_lineage_writes", "_lineage_reads", "_lineage_derives"):
            assert not hasattr(inbound, attr), f"{attr} 仍挂在函数上（除赋值处全仓零引用）"

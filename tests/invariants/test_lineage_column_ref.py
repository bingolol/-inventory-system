"""血缘声明的列引用形式与 import 期存在性校验（#204 落地，#207 收缩到只剩一种写法）

现状动机：@writes/@reads/@derives 过去只接字符串路径，与真实 ORM 列之间没有校验。
实测把 `@writes("StockMove.unitc_cost_l2")` 与 `@reads("TotallyBogusModel.nope_l2")`
注入注册表后 validate_invariants() 返回 0 违规 —— 声明表可以凭空指向不存在的列。

本文件钉住的口径：
1. 声明只有列引用一种写法（`@writes(StockMove.unit_cost_l2)`）：层级取字段名后缀，
   来源取列元数据，参数里不手写 tier/source。旧字符串写法已在 #207 从接口删除，
   Test结构锁 扫全仓 AST 断言它不能回流。
2. 列引用在装饰器求值（= 模块 import）时对照 SQLAlchemy 映射校验存在性；删掉或改名
   一个已声明的列，门禁必须变红（Test反向自检）——@derives 的源字段同样受这条校验。
3. 层级只剩一份真相：列上的 info["tier"] 副本已删除，注释 [L?-] 前缀缺失或与后缀
   不一致即报错。
4. 「谁接入了血缘」只有一张清单，由 lineage 自己加载全部声明（含 #204 实测漏报的
   9 个模块与 MCP 侧声明）。

运行：pytest tests/invariants/test_lineage_column_ref.py -v
"""
import ast
import importlib.util
import os
import re
import subprocess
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


def _probe_column(comment):
    """合成一个不在真实映射里的 ProbeModel.amount_l2，用来演「缺前缀」与「前缀冲突」两种形状。

    #208 地基片把 175 个带后缀列的注释前缀全补齐了，现实里再没有一列能拿来演缺前缀；
    判据本身还得测，所以改成合成列 + 临时映射表，不再依赖「恰好有列没写注释」。
    """
    from sqlalchemy import Column as SAColumn, MetaData, Numeric, Table

    table = Table("ProbeModel", MetaData(),
                  SAColumn("amount_l2", Numeric(14, 2), comment=comment))
    return table.columns["amount_l2"]


@pytest.fixture
def probe_mapping(monkeypatch):
    """把合成列挂进映射表的「副本」上：只塞 ProbeModel 会把真实模型一起抹掉。

    用法：column = probe_mapping("[L2-计算] 核销金额")；不传注释即演缺前缀形状。
    """
    import lineage.registry as registry
    from lineage import mapped_columns

    def _install(comment):
        column = _probe_column(comment)
        monkeypatch.setattr(registry, "_mapped_columns",
                            {**mapped_columns(), "ProbeModel": {"amount_l2": column}})
        return column
    return _install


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

    def test_声明参数不是列引用_报错点名列引用写法(self, clean_registry):
        from lineage import LineageDeclarationError, writes

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(None)
            def inbound():
                return None
        message = str(exc.value)
        assert "列引用" in message and "NoneType" in message

    def test_列引用声明无层级后缀的列_装饰即失败(self, clean_registry):
        """后缀是层级唯一真相：没有 _l1~_l4 的列无法由列引用形式声明"""
        from lineage import LineageDeclarationError, writes
        from models import SaleOrder

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(SaleOrder.status)
            def mark(self):
                return None
        assert "SaleOrder.status" in str(exc.value)

    def test_字符串首参_import_即失败并给出列引用写法(self, tmp_path):
        """#207 收缩：旧字符串写法（带 tier/source）不再合法，装饰器求值当场拒绝

        错误必须是 LineageDeclarationError 并点名改用列引用：load_declarations()
        只把这一种异常原样抛给调用方，其他异常会退化成笼统的「模块导入失败」，
        改代码的人看不到该换成什么写法。
        """
        from lineage import LineageDeclarationError

        source = (
            "from lineage import writes\n\n"
            '@writes("StockMove.unit_cost_l2", tier="L2", source="engine")\n'
            "def inbound():\n    return None\n"
        )
        with pytest.raises(LineageDeclarationError) as exc:
            _exec_source(tmp_path, source, "string_form_decl")
        message = str(exc.value)
        assert "列引用" in message and "StockMove.unit_cost_l2" in message

    def test_字符串首参没带tier与source_同样拒绝(self, clean_registry):
        """只删掉 tier/source 的半旧写法也拦：首参是字符串就不是合法声明

        这里用「调用 + 手动应用」而不是 @ 写法：本文件的结构锁扫的是真装饰器节点，
        把旧写法写成 @ 会让守门用例自己变成它要拦的对象。
        """
        from lineage import LineageDeclarationError, writes

        with pytest.raises(LineageDeclarationError) as exc:
            writes("StockMove.unit_cost_l2")(lambda: None)
        assert "列引用" in str(exc.value)

    def test_derives_源字段不接受字符串(self, clean_registry):
        """@derives 的 from_fields 与首参同一套契约：列引用 + import 期存在性校验"""
        from lineage import LineageDeclarationError, derives
        from models import Inventory

        with pytest.raises(LineageDeclarationError) as exc:
            derives(Inventory.quantity_l4,
                    from_fields=["StockMove.quantity_l1"])(lambda: None)
        message = str(exc.value)
        assert "列引用" in message and "from_fields=[StockMove.quantity_l1]" in message, (
            "提示要直接给出可照抄的列引用形状，不能只说「改列引用」")

    def test_derives_源字段同样过注释前缀校验(self, clean_registry, probe_mapping):
        """@derives 的 from_fields 源字段走与首参同一套注释前缀校验。

        合成列有 _l2 后缀但注释没写层级前缀。作为源字段引用时它必须走和首参同一套
        校验，报我们的 LineageDeclarationError 而不是装饰器之外的 AttributeError。

        注意：这条覆盖的是**注释前缀校验**，不是存在性校验——传入的
        ProbeModel.amount_l2 是真实存在的映射列。存在性校验由本文件另一条覆盖。
        """
        from lineage import LineageDeclarationError, derives
        from models import Inventory

        column = probe_mapping(None)

        with pytest.raises(LineageDeclarationError) as exc:
            derives(Inventory.quantity_l4,
                    from_fields=[column])(lambda: None)
        message = str(exc.value)
        assert "ProbeModel.amount_l2" in message and "列注释" in message

    def test_derives_源字段带正确前缀时正常入表(self, clean_registry, probe_mapping):
        """正向对照：前缀补齐的列必须过得去——否则上一条红可能只是合成列走不通管道"""
        from lineage import derives
        from models import Inventory

        column = probe_mapping("[L2-计算] 核销金额")

        before_writes = len(clean_registry.writes)
        before_reads = len(clean_registry.reads)
        derives(Inventory.quantity_l4, from_fields=[column])(lambda: None)
        assert len(clean_registry.reads) == before_reads + 1, "源字段的读取记录没入表"
        assert len(clean_registry.writes) == before_writes + 1, "派生写入记录没入表"
        assert clean_registry.writes[before_writes].from_fields == ["ProbeModel.amount_l2"]

    def test_旧写法残留的tier与source参数_报迁移提示而非TypeError(self, clean_registry):
        from lineage import LineageDeclarationError, reads
        from models import Account

        with pytest.raises(LineageDeclarationError) as exc:
            reads(Account.taxpayer_type_l3, tier="L3", source="policy")(lambda: None)
        message = str(exc.value)
        assert "tier" in message and "source" in message
        assert "Account.taxpayer_type_l3" in message, (
            "首参要打成 模型.字段，报成 InstrumentedAttribute 对象地址等于没报")

    def test_列注释缺层级前缀的列_列引用声明即失败(self, clean_registry, probe_mapping):
        """进入血缘的列必须有 [L?-...] 注释前缀：没前缀的列在装饰器求值时就被拦下

        这里不能用真实列演：#208 地基片把 175 个带后缀列的前缀全补齐了，
        「恰好有一列没写注释」这个前提已经消失，判据改由合成列演。
        """
        from lineage import LineageDeclarationError, writes

        column = probe_mapping(None)   # 有 _l2 后缀，注释里没有任何层级前缀

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(column)
            def seed():
                return None
        message = str(exc.value)
        assert "ProbeModel.amount_l2" in message and "列注释" in message, message

    def test_前缀与后缀冲突的列_列引用声明即失败(self, clean_registry, probe_mapping):
        """后缀是层级唯一真相：注释写 [L1-…] 而列名是 _l2，声明当场被拒"""
        from lineage import LineageDeclarationError, writes

        column = probe_mapping("[L1-外部] 前缀与后缀不一致")

        with pytest.raises(LineageDeclarationError) as exc:
            @writes(column)
            def seed():
                return None
        message = str(exc.value)
        assert "冲突" in message and "ProbeModel.amount_l2" in message, message


DECLARATION_DECORATORS = ("writes", "reads", "derives")
#: 结构锁扫描范围：能写血缘声明的源码目录（不含 frontend/ 这类非 Python 产物）
_SCANNED_ROOTS = ("backend", "mcp_server", "scripts", "tests", "test_support", "alembic")
_SCANNED_SKIP = {"__pycache__", "node_modules", ".venv", "dist", "build"}


def _scanned_files():
    yield from sorted(
        path for root in _SCANNED_ROOTS for path in (REPO_ROOT / root).rglob("*.py")
        if not _SCANNED_SKIP & set(path.parts)
    )
    yield from sorted(REPO_ROOT.glob("*.py"))


def _decorator_leaf(node: ast.AST) -> str:
    """装饰器调用的最右名字：@writes / @lineage.writes 都归一到 "writes"。

    parts 是先收外层 attr 再收内层名，所以叶子在 parts[0] 而不是 parts[-1]：
    `@lineage.writes(...)` 走出来是 ['writes', 'lineage']，取 [-1] 会得到包名，
    点号写法从两个结构锁（字符串写法锁、清单双向相等）里一起漏掉。
    """
    parts = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return parts[0] if parts else ""


def _string_form_declarations(files=None) -> list[str]:
    """扫给定源码（默认全仓）里的「首参是字符串字面量」血缘声明，含 @derives from_fields。"""
    hits: list[str] = []
    for path in (_scanned_files() if files is None else files):
        source = path.read_text(encoding="utf-8")
        if not any(f"@{name}" in source for name in DECLARATION_DECORATORS):
            continue  # 绝大多数文件没有声明，跳过解析
        try:
            rel = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:  # 负样例传的是临时目录里的文件
            rel = path.name
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                name = _decorator_leaf(decorator.func)
                if name not in DECLARATION_DECORATORS:
                    continue
                if (decorator.args and isinstance(decorator.args[0], ast.Constant)
                        and isinstance(decorator.args[0].value, str)):
                    hits.append(f"{rel}:{node.lineno} @{name} 首参是字符串 "
                                f"{decorator.args[0].value!r}")
                for keyword in decorator.keywords:
                    if keyword.arg != "from_fields":
                        continue
                    container = keyword.value
                    elements = (container.elts if isinstance(container, (ast.List, ast.Tuple))
                                else [])
                    for element in elements:
                        if isinstance(element, ast.Constant) and isinstance(element.value, str):
                            hits.append(f"{rel}:{node.lineno} @{name} from_fields 里有字符串 "
                                        f"{element.value!r}")
    return hits


class Test结构锁:
    """#207 收缩的守门用例：旧字符串写法不得回流（#203 红线用例 3）

    装饰器求值已经把字符串首参判成 LineageDeclarationError，但那道防线只在「代码被
    导入」时生效；这条 AST 锁在门禁层扫全部源码，即使某段旧写法藏在没被任何用例碰到
    的模块里也会红。先例：tests/guard/test_guard.py 的护栏结构锁。
    """

    def test_全仓没有字符串首参的血缘声明(self):
        hits = _string_form_declarations()
        assert not hits, "血缘声明回退成字符串写法了:\n" + "\n".join(hits)

    def test_结构锁真的能拦住字符串写法(self, tmp_path):
        """负样例：没有这条，上面的断言在判据自身失效时也会绿（永真断言）"""
        probe = tmp_path / "lineage_probe_bad.py"
        probe.write_text(
            "from lineage import writes\n\n"
            '@writes("StockMove.unit_cost_l2", tier="L2", source="engine")\n'
            "def inbound():\n    return None\n",
            encoding="utf-8")
        hits = _string_form_declarations([probe])
        assert hits and "StockMove.unit_cost_l2" in hits[0], f"结构锁没抓到注入的旧写法: {hits}"

    def test_结构锁能拦住from_fields里的字符串(self, tmp_path):
        """@derives 的源字段同样只认列引用，首参合法也不能放走列表里的字符串"""
        probe = tmp_path / "lineage_probe_bad_derives.py"
        probe.write_text(
            "from lineage import derives\n\n"
            '@derives(Inventory.quantity_l4, from_fields=["StockMove.quantity_l1"])\n'
            "def recalc():\n    return None\n",
            encoding="utf-8")
        hits = _string_form_declarations([probe])
        assert hits and "from_fields" in hits[0], f"结构锁没抓到 from_fields 字符串: {hits}"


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


def _declaring_module_names(paths, root: Path) -> set[str]:
    """把「真写了血缘装饰器」的文件换算成 import 名（backend 平铺、MCP 带包前缀）。

    叶子名走 _decorator_leaf：`@lineage.writes(...)` 的 dec.func 是 Attribute，
    只看 .id 会让这个模块从 derived 里整批消失，双向相等两头都看不见它，
    清单漏登记还能保绿。
    """
    found = set()
    for path in sorted(paths):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and _decorator_leaf(dec.func) in (
                        "writes", "reads", "derives"):
                    found.add(path)
                    break
    names = set()
    for path in found:
        parts = list(path.relative_to(root).parts)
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


class Test声明清单合一:
    def _declaring_modules(self) -> set[str]:
        """AST 扫出所有真的写了血缘装饰器的模块（点号名），作为清单的对照基准。"""
        files = []
        for base in (REPO_ROOT / "backend", REPO_ROOT / "mcp_server"):
            for path in base.rglob("*.py"):
                rel = path.relative_to(REPO_ROOT).as_posix()
                if any(part in rel for part in ("/migrations/", "/scripts/", "/ARCHIVE/")):
                    continue
                if "lineage" in path.parts:
                    continue          # 清单与加载器自己不算声明模块
                files.append(path)
        return _declaring_module_names(files, REPO_ROOT)

    def test_清单与真实声明双向相等(self):
        """三处手写清单合一后不得再漂移：漏一个模块=它的声明对门禁不可见，多一个是死条目"""
        from lineage import declaration_module_names

        derived = self._declaring_modules()
        declared = declaration_module_names()
        assert declared - derived == set(), f"清单里的死条目（该模块没有血缘声明）: {sorted(declared - derived)}"
        assert derived - declared == set(), f"清单漏掉的声明模块: {sorted(derived - declared)}"

    def test_双向断言两个方向都在(self):
        """结构锁：只断言「清单里没有死条目」的用例，漏登记方向仍然能保绿。"""
        source = Path(__file__).read_text(encoding="utf-8")
        body = source.split("def test_清单与真实声明双向相等")[1].split("\n    def ")[0]
        assert "declared - derived" in body, "死条目方向没断言"
        assert "derived - declared" in body, "漏登记方向没断言"

    def test_AST扫描认得裸写与点号两种装饰器形式(self, tmp_path):
        """负样例：没有这条，_decorator_leaf 退回只看 .id 时上面两条仍会全绿"""
        backend = tmp_path / "backend"
        backend.mkdir()
        (backend / "bare_form.py").write_text(
            "from lineage import writes\nfrom models import StockMove\n\n"
            "@writes(StockMove.unit_cost_l2)\ndef inbound():\n    return None\n",
            encoding="utf-8")
        (backend / "dotted_form.py").write_text(
            "import lineage\nfrom models import StockMove\n\n"
            "@lineage.writes(StockMove.unit_cost_l2)\ndef inbound():\n    return None\n",
            encoding="utf-8")
        (backend / "no_decl.py").write_text("def helper():\n    return None\n", encoding="utf-8")

        names = _declaring_module_names(
            [backend / "bare_form.py", backend / "dotted_form.py", backend / "no_decl.py"],
            tmp_path)
        assert names == {"bare_form", "dotted_form"}, f"点号形式没被抓到: {sorted(names)}"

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

    def test_影响契约实际列声明进入统一注册表(self):
        """只登记模块名不算通过，真实观察器的每一条列引用必须由加载器注册。"""
        from lineage import REGISTRY, declaration_module_names, load_declarations

        expected = {
            ("commands.impact_journal", "observe_journal_posting", "LedgerAccountBalance.balance_l4"),
            ("commands.impact_journal", "observe_journal_posting", "LedgerAccountBalance.debit_total_l4"),
            ("commands.impact_journal", "observe_journal_posting", "LedgerAccountBalance.credit_total_l4"),
            ("commands.orders._invoice_impact", "_read_create", "PersonalAdvance.paid_amount_l4"),
            ("commands.reconciliation_observations", "read_actual_cache_observations", "Inventory.quantity_l4"),
            ("commands.reconciliation_observations", "read_actual_cache_observations", "Inventory.average_cost_l4"),
            ("commands.reconciliation_observations", "read_actual_cache_observations", "Inventory.total_value_l4"),
            ("commands.reconciliation_observations", "read_actual_cache_observations", "BankAccount.balance_l4"),
        }
        assert {module for module, _, _ in expected} <= declaration_module_names()
        assert not load_declarations()
        actual = {(r.func_module, r.func_qualname, r.field.path) for r in REGISTRY.reads}
        assert expected <= actual, expected - actual

    def test_清单里没有不存在的模块(self):
        """清单写错名字会静默少加载：逐个确认可导入"""
        from lineage import load_declarations

        failures = load_declarations()
        assert not failures, f"声明模块导入失败: {failures}"


def _stock_move_body_span(text: str) -> tuple[int, int]:
    """定位 `class StockMove(Base):` 的类体，改动只落在这一个类里。"""
    start = text.index("class StockMove(Base):")
    match = re.search(r"\n(class |def |@)", text[start + 10:])
    return start, start + 10 + (match.start() + 1 if match else len(text))


def _tamper_models(column: str, *, drop: bool) -> str:
    """把 models.py 里 StockMove 的某一列改名（或整行删掉），返回改后的源码。

    为什么动文件而不是动内存里的映射：同进程里 `delattr(StockMove, ...)` 被
    SQLAlchemy 直接拒绝（Can't un-map individual mapped attributes on a mapped class），
    而改文件恰好就是一次真实的改名/删列，声明侧看到的后果完全一致。
    """
    text = (BACKEND_DIR / "models.py").read_text(encoding="utf-8")
    start, end = _stock_move_body_span(text)
    body = text[start:end]
    if drop:
        new_body = "".join(line for line in body.splitlines(keepends=True)
                           if not line.strip().startswith(f"{column} = Column"))
    else:
        new_body = body.replace(column, f"{column}_renamed")
    assert new_body != body, f"StockMove 类体里没找到 {column}，注入没生效"
    return text[:start] + new_body + text[end:]


class Test反向自检:
    """删列或改名时门禁必须变红（#203 红线用例 4）

    列引用把「声明」和「真实列」绑在同一个属性上，所以改列的后果应当是声明模块导入
    失败 → 扫描器记一条 TS00 ERROR，而不是静默 0 违规。这条用例走真进程：覆盖层里放
    改过的 models.py，让它排在 sys.path 最前，再跑门禁的注册表扫描入口。
    """

    _SNIPPET = (
        "import sys\n"
        "sys.path.insert(0, OVERLAY)\n"
        "import models\n"
        "from models import StockMove\n"
        "print('declared:', hasattr(StockMove, 'unit_cost_l2'))\n"
        "import truth_source_scanner\n"
        "errors = [v for v in truth_source_scanner.scan_registry()\n"
        "          if v['severity'] == 'ERROR']\n"
        "print('ERRORS=' + str(len(errors)))\n"
        "for v in errors:\n"
        "    print(v['rule_id'] + '|' + v['message'][:200])\n"
    )

    def _run_gate(self, tmp_path: Path, models_source: str) -> str:
        (tmp_path / "models.py").write_text(models_source, encoding="utf-8")
        code = f"OVERLAY = {str(tmp_path)!r}\n" + self._SNIPPET
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(BACKEND_DIR),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        assert result.returncode == 0, f"门禁子进程非 0 退出：{result.stderr[-1500:]}"
        return result.stdout

    def test_不改任何东西时门禁必须是绿的(self, tmp_path):
        """控制组：没有这条，下面两条红可能只是覆盖层本身把门禁跑挂了"""
        stdout = self._run_gate(tmp_path, (BACKEND_DIR / "models.py").read_text(
            encoding="utf-8"))
        assert "declared: True" in stdout, stdout
        assert "ERRORS=0" in stdout, f"基线就有 ERROR 级违规：\n{stdout}"

    @pytest.mark.parametrize("drop", [False, True], ids=["改名", "删列"])
    def test_改坏已声明的列后门禁报TS00(self, tmp_path, drop):
        stdout = self._run_gate(tmp_path, _tamper_models("unit_cost_l2", drop=drop))
        assert "declared: False" in stdout, f"覆盖层没改掉这一列：\n{stdout}"
        assert "ERRORS=0" not in stdout, f"改坏 {('删', '改名')[drop]}后门禁仍为 0 违规：\n{stdout}"
        assert "TS00|声明模块导入失败" in stdout, f"门禁没把声明模块失效报成 TS00：\n{stdout}"
        assert "engine_inventory" in stdout and "unit_cost_l2" in stdout, (
            f"TS00 没点名受影响的声明模块与列，改的人无从下手：\n{stdout}")


class Test死代码已清:
    def test_零调用的导出与函数属性已删除(self, clean_registry):
        # clean_registry 不是可选项：这里真的对 StockMove.unit_cost_l2 求值了一次
        # @writes，不还原的话同 worker 后面的 TS01/AS-09 会被这条测试自己判成双算法。
        import lineage
        from lineage import writes
        from models import StockMove

        for gone in ("build_lineage_graph", "get_writers_for", "get_readers_for",
                     "flush_pending_validations"):
            assert not hasattr(lineage, gone), f"{gone} 仍被导出（实测零消费者）"

        @writes(StockMove.unit_cost_l2)
        def inbound():
            return None

        for attr in ("_lineage_writes", "_lineage_reads", "_lineage_derives"):
            assert not hasattr(inbound, attr), f"{attr} 仍挂在函数上（除赋值处全仓零引用）"

    def test_延后校验通道与手写层级参数已删除(self):
        """字符串写法删除后 _PENDING 不可能再被推入，通道整条撤掉（票面必读第 3 条）

        证据：只剩列引用时，首参必须来自一个已建好的映射类，mapped_columns() 里
        一定查得到它——实测把声明放到模拟的 models 执行栈上跑一遍，入队 0 条；
        同一位置换成字符串写法会入队 1 条（本轮开工取证脚本，结论已并进本用例）。
        require_suffix 这个开关也一并消失：列引用永远要求后缀，没有「不校验后缀」那档。
        """
        import inspect

        from lineage import registry

        for gone in ("_PENDING", "flush_pending_validations"):
            assert not hasattr(registry, gone), f"延后通道成员 {gone} 仍在"
        assert "require_suffix" not in inspect.signature(
            registry.validate_column).parameters, "validate_column 还能跳过后缀校验"

"""血缘判据：声明为 L1 外部输入的字段，其值不得由引擎从其他字段推导

背景：血缘追溯表把 `Invoice.booked_date_l1` 声明为 L1 外部输入（注释写「记账时点由录入
确定，不是引擎算出来的」），实现却从原票日期推导（`backend/commands/orders/_invoice.py`
的 `red_invoice.booked_date_l1 = posting_date`）。既有判据只看装饰器声明表与列元数据，
看不见函数体里这个值是从别的字段算出来的，声明与实现的冲突可以长期静默。

本文件钉住的口径：
1. 对每个 `@writes(模型.字段_l1)` 声明的函数，扫函数体里对该字段的写入点；写入值只要
   读到别的列（而不是命令入参 / 请求体 / 外部录入）即报出。
2. 识别四种推导形状：直接赋值其他列、`or` 兜底取另一列、条件分支取不同列、
   调用参数来自其他列。每种形状各有一条反证（推导→报出）与一条正对照（入参→不报）。
3. 严格模式：任何没在 DECLARED_EXCEPTIONS 里具名登记的
   L1 推导即红。放行集合只装**有文档声明的例外**（列注释 / 血缘表字段说明 / docs 写明
   取数来源与理由），逐条具名 + 分类 + 声明出处 + 跟进；放行条目若源码里不再命中
   （已修或口径变了）同样红——棘轮只降。

两条收窄（每条都配了「摘掉收窄必红」的反证）：
- 类级别列引用（`db.query(models.Invoice).filter(models.Invoice.id == x)`）是查询谓词，
  不是读某个实例的字段值，不算推导。
- 写入目标对象自己的同名字段（`invoice.change_date_l1 = ... invoice.change_date_l1 ...`）
  是 PATCH 沿用，不是「从其他字段推导」。

基对象类别靠三处信息定：参数注解、函数体内的绑定（查询结果 / 模型构造 / 仓内函数返回值）、
以及**调用点**——无注解参数看调用方在这个位置传的是入参容器还是模型实例。调用点分析
取代了原先「未知对象只认带层级后缀列名」的收窄：实测它把 `item.amount` 这类入参容器
误报挡住，同时让「账本行经推导式解包传进 L1 字段」的推导重新可见。

运行：pytest tests/invariants/test_l1_write_source_guard.py -v
"""
from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 真正写了血缘装饰器的只有这两个目录（scripts/ 与 tests/ 里出现的是文档字符串与源码样例）
SCAN_ROOTS = ("backend", "mcp_server")
SCAN_SKIP = frozenset({"__pycache__", "node_modules", ".venv", "dist", "build",
                       "ARCHIVE", "migrations"})

MODEL, INPUT, UNKNOWN = "model", "input", "unknown"

TIER_SUFFIXES = ("_l1", "_l2", "_l3", "_l4")
#: 落点形状：右值全是带 `_lN` 后缀的字段读取、且没有 `or` 换源（§2.9 允许，逐处仍要登记）。
SHAPE_TRUTH_SOURCE_READ = "truth_source_read"
#: 其它形状：读到非层级列、账本聚合、或带 `or` 换源（§2.9 禁止或另有条款管）。
SHAPE_OTHER = "other"
#: 放行集合里「直接取真相源字段」这一档的分类名。
CATEGORY_TRUTH_SOURCE_READ = "直接取真相源字段"


# ═══════════════════════════════════════════════════════════════
# 元数据：哪些名字是模型类、列、关系、仓内函数
# ═══════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class LineageMetadata:
    models: frozenset[str]
    columns: frozenset[str]
    relationships: frozenset[str]
    repo_functions: frozenset[str]


def _repo_function_names(repo: Path) -> frozenset[str]:
    names: set[str] = set()
    for _rel, text in _iter_sources(repo):
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
    return frozenset(names)


def _iter_sources(repo: Path):
    for root in SCAN_ROOTS:
        base = repo / root
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if SCAN_SKIP & set(path.parts):
                continue
            yield path.relative_to(repo).as_posix(), path.read_text(encoding="utf-8")


class _SourceIndex:
    """源码索引：函数定义与调用点各建一份，扫描与调用点分析共用同一次解析。

    调用点分析要回答「某个无注解参数在调用方传的是什么」：调用方传 `cmd.data.allocations`
    就是入参容器，传 `db.query(Model).first()` 就是模型实例。调用点按被调函数名归并，
    同名函数跨模块时按最保守一档合并（见 _CallSiteResolver.param_kind）。
    """

    def __init__(self, sources):
        self.sources = list(sources)
        self.function_names: set[str] = set()
        #: 函数名 → [(相对路径, 函数节点, 是否方法)]
        self.defs: dict[str, list[tuple[str, ast.AST, bool]]] = {}
        #: 函数名 → [(相对路径, 调用方函数节点或 None, 调用节点)]
        self.calls: dict[str, list[tuple[str, ast.AST | None, ast.Call]]] = {}
        self.module_trees: dict[str, ast.Module] = {}
        for rel, text in self.sources:
            tree = ast.parse(text, filename=rel)
            self.module_trees[rel] = tree
            self._walk(tree, rel, None)

    @staticmethod
    def _rebound(tree, name: str, *, except_node=None) -> bool:
        """A proven module binding cannot be shadowed or reassigned anywhere."""
        for node in ast.walk(tree):
            if node is except_node:
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == name:
                return True
            if isinstance(node, ast.arg) and node.arg == name:
                return True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                return True
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names):
                    return True
            if isinstance(node, ast.ExceptHandler) and node.name == name:
                return True
            if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name:
                return True
            if isinstance(node, ast.MatchMapping) and node.rest == name:
                return True
        return False

    def explicit_relative_alias(self, rel, name):
        """Resolve only a unique, unshadowed explicit relative module alias."""
        tree = self.module_trees.get(rel)
        if tree is None:
            return None
        imports = [(node, alias) for node in tree.body
                   if isinstance(node, ast.ImportFrom) and node.level and node.module
                   for alias in node.names if alias.asname == name]
        if len(imports) != 1:
            return None
        source, alias = imports[0]
        if (sum((item.asname or item.name.split(".")[0]) == name for item in source.names) != 1
                or self._rebound(tree, name, except_node=source)):
            return None
        directory = Path(rel).parent
        for _ in range(source.level - 1):
            directory = directory.parent
        target_rel = (directory / Path(*source.module.split("."))).with_suffix(".py").as_posix()
        target = self.module_trees.get(target_rel)
        if target is None:
            return None
        functions = [node for node in target.body if isinstance(node, ast.FunctionDef)
                     and node.name == alias.name]
        if (len(functions) != 1 or functions[0].decorator_list
                or self._rebound(target, alias.name, except_node=functions[0])):
            return None
        return functions[0]

    def _walk(self, node: ast.AST, rel: str, current: ast.AST | None):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_method = isinstance(node, ast.ClassDef)
                self.function_names.add(child.name)
                self.defs.setdefault(child.name, []).append((rel, child, is_method))
                self._walk(child, rel, child)
                continue
            if isinstance(child, ast.Call):
                callee = _leaf(_dotted(child.func))
                if callee:
                    self.calls.setdefault(callee, []).append((rel, current, child))
            self._walk(child, rel, current)


@pytest.fixture(scope="module")
def source_index() -> _SourceIndex:
    return _SourceIndex(_iter_sources(REPO_ROOT))


@pytest.fixture(scope="module")
def metadata(source_index: _SourceIndex) -> LineageMetadata:
    import sqlalchemy
    from database import Base
    from lineage import mapped_columns

    models: set[str] = set()
    columns: set[str] = set()
    relationships: set[str] = set()
    for name, cols in mapped_columns().items():
        models.add(name)
        columns.update(cols)
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        models.add(cls.__name__)
        columns.update(cls.__table__.columns.keys())
        relationships.update(rel.key for rel in sqlalchemy.inspect(cls).relationships)
    return LineageMetadata(
        models=frozenset(models),
        columns=frozenset(columns),
        relationships=frozenset(relationships),
        repo_functions=frozenset(source_index.function_names),
    )


# ═══════════════════════════════════════════════════════════════
# AST 工具
# ═══════════════════════════════════════════════════════════════
def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


def _leaf(dotted: str) -> str:
    return dotted.rpartition(".")[2]


def _root_name(node: ast.AST) -> str | None:
    current = node
    while isinstance(current, (ast.Attribute, ast.Subscript, ast.Call)):
        current = current.func if isinstance(current, ast.Call) else current.value
    return current.id if isinstance(current, ast.Name) else None


def _annotation_names(node: ast.AST) -> set[str]:
    """注解里出现的所有名字（解包 Optional[模型] / list[模型] 等下标写法）。"""
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
    return names


def _mentions_model_class(expr: ast.AST, models: frozenset[str]) -> bool:
    """表达式里是否出现模型类本身（`db.query(models.Invoice)`、`Model(...)`）。"""
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Name) and sub.id in models:
            return True
        if isinstance(sub, ast.Attribute) and _leaf(_dotted(sub.value)) in models:
            return True
    return False


def _decorator_leaf(node: ast.AST) -> str:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return parts[0] if parts else ""


def _declared_l1_writes(func: ast.AST) -> list[tuple[str, str]]:
    """函数上所有 `@writes(模型.字段_l1)` 声明 → [(模型名, 字段名)]。"""
    out: list[tuple[str, str]] = []
    for decorator in getattr(func, "decorator_list", []):
        if not isinstance(decorator, ast.Call) or _decorator_leaf(decorator.func) != "writes":
            continue
        if not decorator.args or not isinstance(decorator.args[0], ast.Attribute):
            continue
        target = decorator.args[0]
        field = target.attr
        if not field.endswith("_l1"):
            continue
        out.append((_leaf(_dotted(target.value)), field))
    return out


# ═══════════════════════════════════════════════════════════════
# 单函数分析：名字类别 + 污点传播
# ═══════════════════════════════════════════════════════════════
class _FunctionAnalyzer:
    """把函数体里的名字分成「模型实例 / 输入载体 / 判不出来」，并传播列读污点。

    污点签名是 (基对象源码, 列名)：写入点据此判断值是不是从别的字段来的，
    也能在写入点把「目标对象自己的同名字段」摘掉（PATCH 沿用不算推导）。
    """

    def __init__(self, func: ast.AST, meta: LineageMetadata, *, rel: str | None = None,
                 resolver: "_CallSiteResolver | None" = None):
        self.func = func
        self.meta = meta
        self.rel = rel
        self.resolver = resolver
        self.kinds: dict[str, str] = {}
        self.bindings: dict[str, list[ast.expr]] = {}
        self.taint: dict[str, set[tuple[str, str]]] = {}
        self.key_taint: dict[str, dict[str, set[tuple[str, str]]]] = {}
        self.tuple_alias_taint: dict[str, set[tuple[str, str]]] = {}
        self._classify_params()
        self._collect_bindings()
        self._classify_bindings()
        self._propagate_taint()

    # ---- 名字类别 ----
    def _classify_params(self):
        args = self.func.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None:
                names = _annotation_names(arg.annotation)
                self.kinds[arg.arg] = MODEL if names & self.meta.models else INPUT
            elif self.resolver is not None and self.rel is not None:
                self.kinds[arg.arg] = self.resolver.param_kind(self.rel, self.func, arg.arg)
            else:
                self.kinds[arg.arg] = UNKNOWN

    def _collect_bindings(self):
        for node in ast.walk(self.func):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(target, node.value, tuple_assignment=True)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._bind(node.target, node.value, tuple_assignment=True)
            elif isinstance(node, ast.For):
                self._bind(node.target, node.iter)
            elif isinstance(node, ast.comprehension):
                self._bind(node.target, node.iter)
            elif isinstance(node, ast.With):
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind(item.optional_vars, item.context_expr)

    def _bind(self, target: ast.AST, value: ast.expr, *, tuple_assignment=False):
        if isinstance(target, ast.Name):
            self.bindings.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            slots = None
            if (tuple_assignment and self.resolver is not None and self.rel is not None
                    and isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and all(isinstance(element, ast.Name) for element in target.elts)):
                slots = self.resolver.explicit_alias_tuple_reads(self.rel, value.func.id, len(target.elts))
            for i, element in enumerate(target.elts):
                if isinstance(element, ast.Name):
                    self.bindings.setdefault(element.id, []).append(value)
                    if slots is not None and slots[i]:
                        self.tuple_alias_taint.setdefault(element.id, set()).update(slots[i])

    def expr_kind(self, expr: ast.AST) -> str:
        if isinstance(expr, ast.Name):
            return self.kinds.get(expr.id, UNKNOWN)
        if isinstance(expr, ast.Call):
            callee = _leaf(_dotted(expr.func))
            if callee in self.meta.models:
                return MODEL
            if _mentions_model_class(expr, self.meta.models):
                return MODEL
            if callee in self.meta.repo_functions:
                return MODEL
            if isinstance(expr.func, ast.Attribute):
                base = self.expr_kind(expr.func.value)
                if base == MODEL and expr.func.attr in self.meta.relationships:
                    return MODEL
            return UNKNOWN
        if isinstance(expr, ast.Attribute):
            base = self.expr_kind(expr.value)
            if base == MODEL:
                return MODEL if expr.attr in self.meta.relationships else UNKNOWN
            return INPUT if base == INPUT else UNKNOWN
        if isinstance(expr, ast.Subscript):
            return self.expr_kind(expr.value)
        return UNKNOWN

    def _classify_bindings(self):
        changed = True
        while changed:
            changed = False
            for name, exprs in self.bindings.items():
                kinds = [self.expr_kind(expr) for expr in exprs]
                if MODEL in kinds:
                    kind = MODEL
                elif kinds and all(k == INPUT for k in kinds):
                    kind = INPUT
                else:
                    kind = UNKNOWN
                if name not in self.kinds:
                    self.kinds[name] = kind
                    changed = True
                elif self.kinds[name] == UNKNOWN and kind == MODEL:
                    self.kinds[name] = MODEL
                    changed = True

    # ---- 列读与污点 ----
    def _is_class_reference(self, base: ast.AST) -> bool:
        """`models.Invoice.id` / `EntityType.X.value` 这类类级别引用。"""
        if _leaf(_dotted(base)) in self.meta.models:
            return True
        root = _root_name(base)
        return bool(root) and root[:1].isupper() and root not in self.kinds

    def read_signatures(self, expr: ast.AST) -> set[tuple[str, str]]:
        """表达式读到的列：(基对象源码, 列名)。

        容器按键取值时只算那个键的污点：`red_prepared['change_date']` 只来自
        `prepare_red_invoice(change_date=...)`，别的关键字参数不算进来。
        """
        signatures: set[tuple[str, str]] = set()
        resolved_containers: set[int] = set()
        for sub in ast.walk(expr):
            if not isinstance(sub, ast.Subscript) or not isinstance(sub.value, ast.Name):
                continue
            if not isinstance(sub.slice, ast.Constant) or not isinstance(sub.slice.value, str):
                continue
            per_key = self.key_taint.get(sub.value.id)
            if per_key and sub.slice.value in per_key:
                signatures |= per_key[sub.slice.value]
                resolved_containers.add(id(sub.value))
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Attribute):
                if self._is_class_reference(sub.value):
                    continue
                kind = self.expr_kind(sub.value)
                if kind == INPUT:
                    continue
                if sub.attr not in self.meta.columns:
                    continue
                signatures.add((ast.unparse(sub.value), sub.attr))
            elif isinstance(sub, ast.Name) and sub.id in self.taint \
                    and id(sub) not in resolved_containers:
                signatures |= self.taint[sub.id]
        return signatures

    def _propagate_taint(self):
        changed = True
        while changed:
            changed = False
            for name, exprs in self.bindings.items():
                if name not in self.taint:
                    # Extra exact returned-slot evidence is additive; the existing
                    # argument, model and local binding rules always still run.
                    signatures = set(self.tuple_alias_taint.get(name, ()))
                    for expr in exprs:
                        signatures |= self.read_signatures(expr)
                    if signatures:
                        self.taint[name] = signatures
                        changed = True
                for expr in exprs:
                    if not isinstance(expr, ast.Call):
                        continue
                    for keyword in expr.keywords:
                        if not keyword.arg:
                            continue
                        key_signatures = self.read_signatures(keyword.value)
                        if not key_signatures:
                            continue
                        bucket = self.key_taint.setdefault(name, {}).setdefault(keyword.arg, set())
                        if not key_signatures <= bucket:
                            bucket |= key_signatures
                            changed = True


class _CallSiteResolver:
    """给无注解参数定类别：看调用方在这个位置传的是什么。

    调用方传 `cmd.data.allocations`（入参容器）→ INPUT；传 `db.query(Model).first()`
    （模型实例）→ MODEL；没有调用点、调用点传的东西判不出来、或多个调用点说法不一
    → UNKNOWN（按最保守一档：不证明是入参）。
    """

    def __init__(self, index: _SourceIndex, meta: LineageMetadata):
        self.index = index
        self.meta = meta
        self._cache: dict[tuple[str, int], _FunctionAnalyzer] = {}
        self._stack: set[tuple[str, int]] = set()
        self._tuple_alias_cache = {}

    def explicit_alias_tuple_reads(self, rel, name, arity):
        """Trace exact individual return slots, never merge unrelated tuple fields.

        Limited to proven explicit relative aliases and literal equal-arity returns.
        No change to ordinary source/argument detection when this proof is absent.
        """
        key = (rel, name, arity)
        if key in self._tuple_alias_cache:
            return self._tuple_alias_cache[key]
        self._tuple_alias_cache[key] = None
        func = self.index.explicit_relative_alias(rel, name)
        if func is None:
            return None

        def returns(node):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                if isinstance(child, ast.Return):
                    yield child
                else:
                    yield from returns(child)

        values = [node.value for node in returns(func)]
        if not values or any(not isinstance(value, (ast.Tuple, ast.List)) or len(value.elts) != arity
                             or any(isinstance(item, ast.Starred) for item in value.elts) for value in values):
            return None
        # Local analysis only: do not infer new parameter facts or recursively
        # guess another return value. Admit only L1..L4 reads of proven model bases.
        analyzer = _FunctionAnalyzer(func, self.meta)
        slots = [set() for _ in range(arity)]
        for value in values:
            for i, field in enumerate(value.elts):
                for base, attr in analyzer.read_signatures(field):
                    if analyzer.kinds.get(base) == MODEL and attr.endswith(TIER_SUFFIXES):
                        slots[i].add((base, attr))
        self._tuple_alias_cache[key] = slots
        return slots

    def _analyzer(self, rel: str, func: ast.AST) -> _FunctionAnalyzer:
        key = (rel, id(func))
        if key in self._cache:
            return self._cache[key]
        if key in self._stack:                      # 递归调用：本次按 UNKNOWN 处理
            return _FunctionAnalyzer(func, self.meta)
        self._stack.add(key)
        try:
            analyzer = _FunctionAnalyzer(func, self.meta, rel=rel, resolver=self)
        finally:
            self._stack.discard(key)
        self._cache[key] = analyzer
        return analyzer

    def _positional_params(self, func: ast.AST, call: ast.Call) -> list[str]:
        args = func.args
        names = [arg.arg for arg in [*args.posonlyargs, *args.args]]
        if names and names[0] in ("self", "cls") and isinstance(call.func, ast.Attribute):
            names = names[1:]                       # obj.method(...) 不传 self
        return names

    def _argument(self, func: ast.AST, call: ast.Call, param: str) -> ast.expr | None:
        positional = self._positional_params(func, call)
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            return None
        if param in positional:
            index = positional.index(param)
            if index < len(call.args):
                return call.args[index]
        for keyword in call.keywords:
            if keyword.arg == param:
                return keyword.value
        return None

    def param_kind(self, rel: str, func: ast.AST, param: str) -> str:
        kinds: list[str] = []
        for site_rel, caller, call in self.index.calls.get(func.name, []):
            argument = self._argument(func, call, param)
            if argument is None or caller is None:
                kinds.append(UNKNOWN)
                continue
            kinds.append(self._analyzer(site_rel, caller).expr_kind(argument))
        if not kinds:
            return UNKNOWN
        if MODEL in kinds:
            return MODEL
        if all(kind == INPUT for kind in kinds):
            return INPUT
        return UNKNOWN


def _write_sites(func: ast.AST, field: str, model: str) -> list[tuple[str, int, ast.expr, str]]:
    """函数体里对 field 的写入点：[(形态, 行号, 写入值表达式, 写入目标源码)]。

    构造入参只认被声明的那个模型：`ProjectCostTransfer(amount_l1=...)` 的同名字段
    不能算到 `@writes(ProjectCostTransferItem.amount_l1)` 头上。
    """
    sites: list[tuple[str, int, ast.expr, str]] = []
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == field:
                    sites.append(("属性赋值", node.lineno, node.value,
                                  ast.unparse(target.value)))
                elif isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
                        and target.slice.value == field:
                    sites.append(("下标赋值", node.lineno, node.value,
                                  ast.unparse(target.value)))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
            if isinstance(target, ast.Attribute) and target.attr == field:
                sites.append(("属性赋值", node.lineno, node.value, ast.unparse(target.value)))
        elif isinstance(node, ast.AugAssign):
            target = node.target
            if isinstance(target, ast.Attribute) and target.attr == field:
                sites.append(("增量赋值", node.lineno, node.value, ast.unparse(target.value)))
        elif isinstance(node, ast.Call):
            callee = _dotted(node.func)
            if callee.endswith("setattr") and len(node.args) >= 3 \
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == field:
                sites.append(("setattr", node.lineno, node.args[2],
                              ast.unparse(node.args[0])))
            if _leaf(callee) != model:
                continue
            for keyword in node.keywords:
                if keyword.arg == field:
                    sites.append(("构造入参", node.lineno, keyword.value, callee))
    return sites


@dataclass(frozen=True)
class WriteSite:
    path: str
    lineno: int
    model: str
    field: str
    writer: str
    kind: str
    target: str
    rhs: str
    reads: tuple[tuple[str, str], ...]
    shape: str = SHAPE_OTHER

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.model, self.field, self.writer)


def _is_self_read(signature: tuple[str, str], target: str, field: str) -> bool:
    """写入目标对象自己的同名字段（PATCH 沿用 / 兜底取自身旧值）不算从其他字段推导。"""
    return signature == (target, field)


def _tier_roots(signatures) -> set[str]:
    """读到的层级字段去掉 `_l1~_l4` 后缀的词根集合。"""
    return {attr.rsplit("_l", 1)[0] for _base, attr in signatures
            if attr.endswith(TIER_SUFFIXES)}


def _has_cross_source_or(analyzer: _FunctionAnalyzer, expr: ast.AST,
                         seen: set[int] | None = None) -> bool:
    """表达式（含它引用的局部变量的绑定）里有没有「两侧都是 `_lN` 且词根不同」的 `or` 换源。

    §2.9 把这一形状列为禁止：缺值时拿另一个字段顶替。`cmd.x or tx.y_l1`（入参 or 真相源）
    不算——只有 `or` 两侧都读到层级字段且词根不同才是换源。
    """
    seen = seen or set()
    if id(expr) in seen:
        return False
    seen.add(id(expr))
    for node in ast.walk(expr):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            roots = [_tier_roots(analyzer.read_signatures(operand))
                     for operand in node.values]
            for i, left in enumerate(roots):
                for right in roots[i + 1:]:
                    if left and right and left != right:
                        return True
        if isinstance(node, ast.Name):
            for binding in analyzer.bindings.get(node.id, []):
                if _has_cross_source_or(analyzer, binding, seen):
                    return True
    return False


def _classify_shape(analyzer: _FunctionAnalyzer, value: ast.expr,
                    signatures: set[tuple[str, str]]) -> str:
    """落点形状：右值全是带 `_lN` 后缀的字段读取、且没有 `or` 换源 → 直接取真相源字段。

    读到非层级列（账本聚合、行 id/name 等）或带 `or` 换源 → 其它形状，进不了
    「直接取真相源字段」这一档放行。
    """
    if not signatures:
        return SHAPE_OTHER
    if any(not attr.endswith(TIER_SUFFIXES) for _base, attr in signatures):
        return SHAPE_OTHER
    if _has_cross_source_or(analyzer, value):
        return SHAPE_OTHER
    return SHAPE_TRUTH_SOURCE_READ


def scan_sources(sources, meta: LineageMetadata, *, index: _SourceIndex | None = None,
                 use_call_sites: bool = True) -> list[WriteSite]:
    """扫给定源码（(相对路径, 源码) 序列），返回「L1 字段值来自其他列」的写入点。"""
    sources = list(sources)
    if index is None:
        index = _SourceIndex(sources)
    resolver = _CallSiteResolver(index, meta) if use_call_sites else None
    hits: list[WriteSite] = []
    for rel, text in sources:
        if "@writes" not in text:
            continue
        tree = ast.parse(text, filename=rel)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            declared = _declared_l1_writes(func)
            if not declared:
                continue
            analyzer = _FunctionAnalyzer(func, meta, rel=rel, resolver=resolver)
            for model, field in declared:
                for kind, lineno, value, target in _write_sites(func, field, model):
                    signatures = {
                        sig for sig in analyzer.read_signatures(value)
                        if not _is_self_read(sig, target, field)
                    }
                    if not signatures:
                        continue
                    hits.append(WriteSite(
                        path=rel, lineno=lineno, model=model, field=field,
                        writer=func.name, kind=kind, target=target,
                        rhs=ast.unparse(value),
                        reads=tuple(sorted(signatures)),
                        shape=_classify_shape(analyzer, value, signatures),
                    ))
    return hits


def scan_repo(meta: LineageMetadata, repo: Path = REPO_ROOT, *, index: _SourceIndex | None = None,
              use_call_sites: bool = True) -> list[WriteSite]:
    sources = list(_iter_sources(repo))
    return scan_sources(sources, meta, index=index, use_call_sites=use_call_sites)


# ═══════════════════════════════════════════════════════════════
# 放行集合：已声明的设计例外（逐条具名 + 分类 + 声明出处 + 跟进）
# ═══════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class DeclaredException:
    model: str
    field: str
    writer: str
    sites: int
    category: str
    declaration: str
    reason: str
    follow_up: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.model, self.field, self.writer)


#: 只装「有文档声明的例外」：列注释 / 血缘表字段说明 / docs 写明取数来源与理由。
#: 没有声明的一律不进这里，严格模式下照红。
DECLARED_EXCEPTIONS: tuple[DeclaredException, ...] = (
    DeclaredException(
        "PersonalTransaction", "amount_l1", "handle", 1, "PATCH 沿用",
        "docs/架构/单一真相源原则.md:165「更新沿用：`cmd.change_date or invoice.change_date_l1`"
        "｜允许｜PATCH 语义：调用方没改就保留原值，不是取另一来源」",
        "更新流水用「冲红旧行 + 新建新行」实现，未提供的字段沿用旧行同名字段",
        "实现改成就地更新后，这条不再命中，删掉本条"),
    DeclaredException(
        "PersonalTransaction", "date_l1", "handle", 1, "PATCH 沿用",
        "docs/架构/单一真相源原则.md:165「更新沿用：`cmd.change_date or invoice.change_date_l1`"
        "｜允许｜PATCH 语义：调用方没改就保留原值，不是取另一来源」",
        "同上：未提供日期时沿用旧行 date_l1",
        "实现改成就地更新后，这条不再命中，删掉本条"),
    DeclaredException(
        "ProjectCostTransfer", "amount_l1", "handle", 1, "列注释已声明取数来源",
        "backend/models.py:1436 列注释「[L1-外部] 结转金额（=本批次关联归集行金额之和，"
        "写库前逐分勾稽）」；docs/架构/血缘追溯表.md:186 同句",
        "结转金额是本批次归集行金额之和，列注释与血缘表都写明了这个来源",
        "口径改成显式录入后，这条不再命中，删掉本条"),
    DeclaredException(
        "ProjectCostTransferItem", "amount_l1", "handle", 1, "列注释已声明取数来源",
        "backend/models.py:1477 列注释「[L1-外部] 结转时的归集行金额快照」；"
        "docs/架构/血缘追溯表.md:187 同句",
        "结转明细金额是归集行金额快照，列注释与血缘表都写明了这个来源",
        "口径改成显式录入后，这条不再命中，删掉本条"),
    DeclaredException(
        "Receipt", "amount_l1", "reverse_single_receipt", 1, "红冲镜像",
        "docs/业务/会计实务.md:85-87「收款/付款/发票/费用等录错时，不能用 DELETE 删除，"
        "用红字冲销：生成反向分录（方向相反、金额为负）；原记录保留，审计痕迹完整」",
        "红冲收款行金额 = 原收款金额取负，是会计实务写明的红字冲销口径",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "Receipt", "receipt_date_l1", "reverse_single_receipt", 1, "冲红日期同期继承",
        "docs/架构/单一真相源原则.md:168「日期同期继承：冲红/冲回业务日期取被冲单据日期"
        "｜允许｜会计同期规则（D-8/BR-21）」",
        "红冲收款行日期未显式给定时取原收款日期",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "Payment", "amount_l1", "reverse_single_payment", 1, "红冲镜像",
        "docs/业务/会计实务.md:85-87「收款/付款/发票/费用等录错时，不能用 DELETE 删除，"
        "用红字冲销：生成反向分录（方向相反、金额为负）；原记录保留，审计痕迹完整」"
        "（收款/付款都在这句的列举里）",
        "红冲付款行金额 = 原付款金额取负",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "Payment", "payment_date_l1", "reverse_single_payment", 1, "冲红日期同期继承",
        "docs/架构/单一真相源原则.md:168「日期同期继承：冲红/冲回业务日期取被冲单据日期"
        "｜允许｜会计同期规则（D-8/BR-21）」",
        "红冲付款行日期未显式给定时取原付款日期",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "Payment", "withholding_tax_amount_l1", "reverse_single_payment", 1, "红冲镜像",
        "docs/业务/会计实务.md:85-87「收款/付款/发票/费用等录错时，不能用 DELETE 删除，"
        "用红字冲销：生成反向分录（方向相反、金额为负）；原记录保留，审计痕迹完整」"
        "（代扣税额是付款单的组成字段）",
        "红冲付款行代扣税额 = 原付款代扣税额取负",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "VATDeclaration", "total_revenue_l1", "handle", 1, "列注释已声明取数来源",
        "backend/models_finance.py:402 列注释「[L1-外部] 本期销售额：DeclareVAT 申报时"
        "按政策计算结果固化的申报表口径」；docs/架构/血缘追溯表.md:250 同句",
        "申报表销售额按政策计算结果固化，列注释与血缘表都写明了这个来源",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "SurchargeDeclaration", "vat_payable_l1", "handle", 1, "列注释已声明取数来源",
        "backend/models_finance.py:519 列注释「[L1-外部] 计税依据：附加税申报时取增值税申报的"
        "应纳/实缴增值税额」；docs/架构/血缘追溯表.md:238 同句",
        "附加税计税依据取增值税申报税额，列注释与血缘表都写明了这个来源",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "PurchaseInvoiceDiscrepancy", "invoice_total_l1",
        "_register_purchase_invoice_discrepancy", 1, "列注释已声明取数来源",
        "backend/models.py:810 列注释「[L1-外部] 登记时的发票价税合计快照」；"
        "docs/架构/血缘追溯表.md:194 同句",
        "登记时固化发票价税合计快照，列注释写明是快照",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "PurchaseInvoiceDiscrepancy", "purchase_total_l1",
        "_register_purchase_invoice_discrepancy", 1, "列注释已声明取数来源",
        "backend/models.py:812 列注释「[L1-外部] 登记时的采购单价税合计快照」；"
        "docs/架构/血缘追溯表.md:195 同句",
        "登记时固化采购单价税合计快照，列注释写明是快照",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "PurchaseInvoiceDiscrepancy", "difference_l1",
        "_register_purchase_invoice_discrepancy", 1, "列注释已声明取数来源",
        "backend/models.py:814 列注释「[L1-外部] 发票减采购的差额，登记时由前两项相减填充，"
        "不随后续变化重算」；docs/架构/血缘追溯表.md:193 同句",
        "差额由前两列相减填充，列注释写明了算法",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "BankReconciliation", "statement_balance_l1", "create_reconciliation", 1, "列注释已声明取数来源",
        "backend/models_bank.py:68 列注释「[L1-外部] 对账单余额：建调节表时取对账单期末余额 "
        "closing_balance_l1」",
        "新建时唯一固化已核绑定原件的期末余额，匹配仅核相等而不覆盖，列注释写明了该来源",
        "口径改成显式录入后，删掉本条"),
    DeclaredException(
        "ExpensePaymentAllocation", "amount_l1", "mirror_reversal_allocations", 1, "红冲镜像",
        "backend/models.py:1035 列注释「[L1-外部] 分摊到该费用的付款金额；冲红付款镜像为负数」；"
        "docs/架构/血缘追溯表.md:95 同句；"
        "docs/架构/字段状态矩阵.md:311 R74「冲红付款镜像为负数」",
        "冲红付款时按原分摊行镜像负数行，列注释逐字写明",
        "口径变了或改成显式录入后，删掉本条"),
    DeclaredException(
        "PersonalAdvanceRepayment", "amount_l1", "handle", 1, CATEGORY_TRUTH_SOURCE_READ,
        "docs/架构/单一真相源原则.md:167「直接取真相源字段（无入参）…"
        "逐处仍需登记可核验声明」",
        "待分配偿还金额直接取银行流水 tx.amount_l1，没有调用方入参可缺省",
        "口径改成显式录入后，这条不再命中，删掉本条"),
    DeclaredException(
        "PersonalAdvanceRepayment", "repayment_date_l1", "handle", 1, CATEGORY_TRUTH_SOURCE_READ,
        "docs/架构/单一真相源原则.md:167「直接取真相源字段（无入参）…"
        "逐处仍需登记可核验声明」",
        "待分配偿还日期直接取银行流水 tx.transaction_date_l1，没有调用方入参可缺省",
        "口径改成显式录入后，这条不再命中，删掉本条"),
    DeclaredException(
        "StockMove", "quantity_l1", "reverse", 1, CATEGORY_TRUTH_SOURCE_READ,
        "docs/架构/单一真相源原则.md:167「直接取真相源字段（无入参）…"
        "逐处仍需登记可核验声明」",
        "冲销流水数量 = 入参数量 × 原流水方向符号，符号直接取原流水 original.quantity_l1",
        "口径改成显式录入后，这条不再命中，删掉本条"),
    DeclaredException(
        "Invoice", "booked_date_l1", "handle", 1, CATEGORY_TRUTH_SOURCE_READ,
        "docs/架构/单一真相源原则.md:167「直接取真相源字段（无入参）…"
        "逐处仍需登记可核验声明」",
        "红票记账日直接取红票自身开票日期，没有缺值换源也没有猜值",
        "记账日改成显式录入或另设字段承载后，这条不再命中，删掉本条"),
)


# ═══════════════════════════════════════════════════════════════
# 全仓扫描（严格模式）
# ═══════════════════════════════════════════════════════════════
class Test全仓L1写入来源:
    def test_未登记的L1推导一律报红(self, metadata, source_index):
        """严格模式：任何没在放行集合里具名登记的 L1 推导即红。"""
        hits = scan_repo(metadata, index=source_index)
        allowed = {entry.key for entry in DECLARED_EXCEPTIONS}
        offenders = [site for site in hits if site.key not in allowed]
        assert not offenders, "未登记的 L1 推导（真问题另立票修，修完再合）:\n" + "\n".join(
            f"  {site.path}:{site.lineno} {site.model}.{site.field} <- {site.writer}() "
            f"[{site.kind}] {site.rhs} 读 {site.reads}"
            for site in offenders)

    def test_放行集合的条目在源码里仍命中(self, metadata, source_index):
        """棘轮只降：放行条目若源码里不再命中（已修或口径变了），必须红。"""
        hits = scan_repo(metadata, index=source_index)
        actual: dict[tuple[str, str, str], int] = {}
        for site in hits:
            actual[site.key] = actual.get(site.key, 0) + 1
        for entry in DECLARED_EXCEPTIONS:
            assert actual.get(entry.key) == entry.sites, (
                f"放行条目 {entry.key} 在源码里的命中数变了："
                f"实际 {actual.get(entry.key, 0)}，登记 {entry.sites}；"
                f"已修或口径变了就删掉这条放行")

    def test_放行条目逐条写了分类出处理由与跟进(self):
        """放行集合不是整文件豁免：每条都要点名模型.字段 + 写入函数，并给出声明出处。"""
        for entry in DECLARED_EXCEPTIONS:
            assert entry.model and entry.field.endswith("_l1") and entry.writer, entry
            assert entry.category, f"{entry.key} 没写分类"
            assert entry.declaration, f"{entry.key} 没写声明出处（哪个文件哪一句）"
            assert len(entry.reason) >= 10, f"{entry.key} 的理由太短，读者无从判断"
            assert entry.follow_up, f"{entry.key} 没写跟进（修完怎么摘）"

    def test_放行条目在源码里真实存在(self, source_index):
        """放行不能指向已删除的字段：键必须在源码的 @writes 声明里查得到。"""
        declared = set()
        for _rel, text in source_index.sources:
            if "@writes" not in text:
                continue
            for func in ast.walk(ast.parse(text)):
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    declared.update(_declared_l1_writes(func))
        for entry in DECLARED_EXCEPTIONS:
            assert (entry.model, entry.field) in declared, f"放行指向不存在的声明: {entry.key}"

    def test_直接取真相源字段这一档的落点形状必须相符(self, metadata, source_index):
        """这一档只装「右值全是 `_lN` 字段读取、且没有 `or` 换源」的落点。

        防的是有人把换源、账本聚合、常量落值伪装成「直接取真相源字段」混进放行集合。
        """
        hits = scan_repo(metadata, index=source_index)
        by_key: dict[tuple[str, str, str], list[WriteSite]] = {}
        for site in hits:
            by_key.setdefault(site.key, []).append(site)
        mismatched = [
            f"{entry.key} 登记为「{CATEGORY_TRUTH_SOURCE_READ}」，实际形状 "
            f"{[site.shape for site in by_key.get(entry.key, [])]}"
            for entry in DECLARED_EXCEPTIONS
            if entry.category == CATEGORY_TRUTH_SOURCE_READ
            and any(site.shape != SHAPE_TRUTH_SOURCE_READ
                    for site in by_key.get(entry.key, []))
        ]
        assert not mismatched, "放行条目的形状与分类不符:\n" + "\n".join(
            f"  {line}" for line in mismatched)


# ═══════════════════════════════════════════════════════════════
# 直接取真相源字段：正反成对（形状放宽不等于无条件放行）
# ═══════════════════════════════════════════════════════════════
_TRUTH_SOURCE_HEADER = (
    "from lineage import writes\n"
    "from models import BankTransaction, Invoice, Payment\n"
    "\n"
    "@writes(Payment.amount_l1)\n"
    "def handle(cmd: CreatePayment, db: Any):\n"
    "    tx = db.query(BankTransaction).first()\n"
    "    payment = db.query(Payment).first()\n"
)


def _registered_for(sources, meta: LineageMetadata) -> list[DeclaredException]:
    """给合成源码配一份只含「直接取真相源字段」的放行登记。"""
    hits = scan_sources(sources, meta)
    return [DeclaredException(
        model=site.model, field=site.field, writer=site.writer, sites=1,
        category=CATEGORY_TRUTH_SOURCE_READ,
        declaration="docs/架构/单一真相源原则.md:167「直接取真相源字段（无入参）」",
        reason="合成用例：直接取真相源字段", follow_up="合成用例，不入库")
        for site in hits]


class Test直接取真相源字段形状:
    def test_正_直接取真相源字段且已登记则不报(self, metadata):
        """正：右值是 `_lN` 字段读取 + 已在放行集合登记 → 落点形状相符，不算未登记推导。"""
        source = _TRUTH_SOURCE_HEADER + "    payment.amount_l1 = tx.amount_l1\n"
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].shape == SHAPE_TRUTH_SOURCE_READ, hits
        entries = _registered_for([("probe.py", source)], metadata)
        assert entries and all(entry.category == CATEGORY_TRUTH_SOURCE_READ for entry in entries)
        offenders = [site for site in hits
                     if site.key not in {entry.key for entry in entries}]
        assert not offenders, f"已登记却仍算未登记推导: {offenders}"

    def test_反_缺值换源两侧都是层级字段仍红(self, metadata):
        """反：`A_l1 or B_l1`（词根不同）是 §2.9 禁止的换源，形状不许算直接取真相源。"""
        source = _TRUTH_SOURCE_HEADER + (
            "    payment.amount_l1 = tx.amount_l1 or payment.total_price_l1\n")
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1, hits
        assert hits[0].shape == SHAPE_OTHER, (
            f"换源形状被误判成直接取真相源: {hits[0].shape}")

    def test_反_入参or真相源不算换源(self, metadata):
        """正对照：`cmd.x or tx.y_l1`（入参 or 真相源）不是换源，形状仍算直接取真相源。"""
        source = _TRUTH_SOURCE_HEADER + (
            "    payment.amount_l1 = cmd.amount_l1 or tx.amount_l1\n")
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].shape == SHAPE_TRUTH_SOURCE_READ, hits

    def test_反_直接取常量不算直接取真相源(self, metadata):
        """反：直接取常量/字面量没有列读，进不了这一档（也登记不进放行集合）。"""
        source = _TRUTH_SOURCE_HEADER + "    payment.amount_l1 = Decimal('0')\n"
        hits = scan_sources([("probe.py", source)], metadata)
        assert not hits, f"常量落值被报成推导: {hits}"
        assert _registered_for([("probe.py", source)], metadata) == []

    def test_反_读到非层级列不算直接取真相源(self, metadata):
        """反：账本聚合/行 id 这类非层级列读，形状是 other。"""
        source = (
            "from lineage import writes\n"
            "from models import FixedAsset, PersonalAdvance\n"
            "\n"
            "@writes(PersonalAdvance.amount_l1)\n"
            "def create_linked_asset_advance(db, account_id: int, asset):\n"
            "    rows = _asset_journal_rows(db, account_id, asset.id)\n"
            "    credit = sum((amount for _code, _kind, amount in rows), Decimal('0'))\n"
            "    advance = PersonalAdvance(amount_l1=credit)\n"
            "\n"
            "def caller(cmd: CreateAssetAdvance, db: Any):\n"
            "    asset = db.query(FixedAsset).first()\n"
            "    create_linked_asset_advance(db, cmd.account_id, asset)\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].shape == SHAPE_OTHER, hits

    def test_反_未登记的直接取真相源字段仍红(self, metadata):
        """反：形状对了但没登记 → 严格模式照样报红。"""
        source = _TRUTH_SOURCE_HEADER + "    payment.amount_l1 = tx.amount_l1\n"
        hits = scan_sources([("probe.py", source)], metadata)
        offenders = [site for site in hits if site.key not in set()]
        assert offenders, "未登记的直接取真相源字段没有被报红"

    def test_反_摘掉登记后对应落点转红(self, metadata, source_index):
        """反：把某一条登记摘掉，对应落点必须回到未登记推导（棘轮真在转）。"""
        hits = scan_repo(metadata, index=source_index)
        victim = next(entry for entry in DECLARED_EXCEPTIONS
                      if entry.key == ("PersonalAdvanceRepayment", "amount_l1", "handle"))
        remaining = {entry.key for entry in DECLARED_EXCEPTIONS if entry.key != victim.key}
        offenders = [site for site in hits if site.key not in remaining]
        assert any(site.key == victim.key for site in offenders), (
            f"摘掉 {victim.key} 后它没有回到未登记推导")


# ═══════════════════════════════════════════════════════════════
# 声明出处核验：放行条目的出处必须真实可核
# ═══════════════════════════════════════════════════════════════
#: 引用形状 `路径:行号[-行号]`，路径可省略（沿用上一处引用的文件）。
_CITATION_RE = re.compile(
    r"(?P<path>[0-9A-Za-z_一-鿿./\-]+\.(?:md|py))?\s*[:：]\s*"
    r"(?P<start>\d+)(?:-(?P<end>\d+))?")
_ANCHOR_RE = re.compile(r"「(?P<quote>[^」]*)」")
#: 锚点按省略号与句读切片段：文档里常把多行要点用「；」并在引文里，逐行原文对不上整句。
_ANCHOR_SPLIT_RE = re.compile(r"[…；。]")
#: 片段太短等于没锚（例如单独一个「允许」），判为无法核验。
_MIN_FRAGMENT = 4
#: 「该行附近」的窗口：列定义常写成 `字段 = Column(` 换行后才写 comment=，锚点在下一行。
_WINDOW = 2
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+)?")


def _normalize(text: str) -> str:
    """去空白、全角竖线归一：表格行的 `｜` 与 markdown 的 `|` 是同一个分隔符。"""
    return re.sub(r"\s+", "", text).replace("｜", "|")


@dataclass(frozen=True)
class Citation:
    path: str
    start: int
    end: int
    anchor: str | None
    anchor_from_previous: bool


def _parse_citations(declaration: str) -> list[Citation]:
    """把 declaration 拆成引用序列；锚点取该引用之后、下一个引用之前的「…」或「同句」。"""
    matches = list(_CITATION_RE.finditer(declaration))
    citations: list[Citation] = []
    current_path: str | None = None
    previous_anchor: str | None = None
    for index, match in enumerate(matches):
        tail_end = matches[index + 1].start() if index + 1 < len(matches) else len(declaration)
        segment = declaration[match.end():tail_end]
        if match.group("path"):
            current_path = match.group("path")
        anchor_match = _ANCHOR_RE.search(segment)
        anchor = anchor_match.group("quote") if anchor_match else None
        inherits = anchor is None and "同句" in segment
        if anchor is not None:
            previous_anchor = anchor
        citations.append(Citation(
            path=current_path or "",
            start=int(match.group("start")),
            end=int(match.group("end") or match.group("start")),
            anchor=anchor,
            anchor_from_previous=inherits,
        ))
    return citations


def _verify_declaration(declaration: str, repo: Path = REPO_ROOT) -> list[str]:
    """核验一条 declaration 的出处；返回问题清单，空列表 = 真实可核。

    口径：① 能解析出至少一处 `文件:行`；② 文件存在且在仓库内；③ 行号在文件范围内；
    ④ 每处引用都要有原句锚点（「…」；`同句` 沿用上一处锚点），锚点按 `…；。` 切片段，
    去空白、去掉行首列表符号后必须按顺序出现在所引行前后各 2 行内，任一片段短于 4 字
    判为没锚；⑤ 不许写「同上」。
    """
    problems: list[str] = []
    if "同上" in declaration:
        problems.append("不允许「同上」简写：每条放行要写全 文件:行 + 原句")
    citations = _parse_citations(declaration)
    if not citations:
        problems.append("没解析出任何 `文件:行` 引用")
        return problems

    previous_anchor: str | None = None
    for citation in citations:
        where = f"{citation.path}:{citation.start}-{citation.end}"
        if not citation.path:
            problems.append(f"{where} 前面没有可沿用的文件路径")
            continue
        target = (repo / citation.path).resolve()
        if repo.resolve() not in target.parents or not target.is_file():
            problems.append(f"{where} 文件不存在或不在仓库内")
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        if citation.start < 1 or citation.end > len(lines) or citation.start > citation.end:
            problems.append(f"{where} 行号越界（文件共 {len(lines)} 行）")
            continue
        anchor = citation.anchor or (previous_anchor if citation.anchor_from_previous else None)
        if anchor is None:
            problems.append(f"{where} 没有原句锚点（既没写「…」也没写「同句」）")
            continue
        previous_anchor = anchor
        fragments = [frag for frag in _ANCHOR_SPLIT_RE.split(_normalize(anchor)) if frag]
        if not fragments:
            problems.append(f"{where} 锚点是空的")
            continue
        too_short = [frag for frag in fragments if len(frag) < _MIN_FRAGMENT]
        if too_short:
            problems.append(f"{where} 锚点片段过短、等于没锚: {too_short}")
            continue
        haystack = _normalize("\n".join(
            _LIST_MARKER_RE.sub("", line)
            for line in lines[max(0, citation.start - 1 - _WINDOW):
                            citation.end + _WINDOW]))
        position = 0
        for fragment in fragments:
            found = haystack.find(fragment, position)
            if found < 0:
                problems.append(f"{where} 锚点片段不在所引行范围内: {fragment!r}")
                break
            position = found + len(fragment)
    return problems


class Test放行出处可核:
    def test_每条放行条目的声明出处真实可核(self):
        """放行条目的出处必须能核到文件、行号与原句——否则严格模式会退化成变相豁免。"""
        problems: list[str] = []
        for entry in DECLARED_EXCEPTIONS:
            for problem in _verify_declaration(entry.declaration):
                problems.append(f"{entry.key}: {problem}")
        assert not problems, "放行条目的声明出处核不上:\n" + "\n".join(
            f"  {problem}" for problem in problems)

    def test_真实出处可核(self):
        """正对照：一条真实出处必须过得去，否则上面那条红可能只是核验器坏了。"""
        real = DECLARED_EXCEPTIONS[0].declaration
        assert _verify_declaration(real) == [], _verify_declaration(real)

    def test_伪造文件必红(self):
        problems = _verify_declaration("docs/架构/根本不存在.md:1「本句纯属伪造」")
        assert problems and "文件不存在" in problems[0], problems

    def test_越界行号必红(self):
        problems = _verify_declaration("docs/架构/单一真相源原则.md:9999「本句纯属伪造」")
        assert problems and "行号越界" in problems[0], problems

    def test_原句不在该行必红(self):
        problems = _verify_declaration(
            "docs/架构/单一真相源原则.md:165「本句纯属伪造，文件里根本没有这一行」")
        assert problems and "锚点片段不在所引行范围内" in problems[0], problems

    def test_没写原句锚点必红(self):
        problems = _verify_declaration("docs/架构/单一真相源原则.md:165")
        assert problems and "没有原句锚点" in problems[0], problems

    def test_同上简写必红(self):
        problems = _verify_declaration("docs/架构/单一真相源原则.md:165（同上）")
        assert problems and "不允许「同上」简写" in problems[0], problems

    def test_片段过短必红(self):
        problems = _verify_declaration("docs/架构/单一真相源原则.md:165「允许」")
        assert problems and "锚点片段过短" in problems[0], problems

    def test_没解析出引用必红(self):
        problems = _verify_declaration("见文档某处，口头约定")
        assert problems and "没解析出任何" in problems[0], problems


# ═══════════════════════════════════════════════════════════════
# 四种推导形状：推导→报出，入参→不报
# ═══════════════════════════════════════════════════════════════
_SHAPE_HEADER = (
    "from lineage import writes\n"
    "from models import BankTransaction, Invoice\n"
    "\n"
    "@writes(Invoice.booked_date_l1)\n"
    "def handle(cmd: CreateInvoice, db: Any):\n"
    "    invoice = db.query(Invoice).filter(Invoice.id == cmd.invoice_id).first()\n"
    "    tx = db.query(BankTransaction).filter(BankTransaction.id == cmd.tx_id).first()\n"
)

_SHAPES = {
    "直接赋值其他列": (
        "    invoice.booked_date_l1 = tx.transaction_date_l1\n",
        "    invoice.booked_date_l1 = cmd.booked_date_l1\n",
    ),
    "or兜底取另一列": (
        "    invoice.booked_date_l1 = cmd.booked_date_l1 or tx.transaction_date_l1\n",
        "    invoice.booked_date_l1 = cmd.booked_date_l1 or DEFAULT_BOOKED_DATE\n",
    ),
    "条件分支取不同列": (
        "    if cmd.change_type == 'correction':\n"
        "        posting = invoice.issue_date_l1\n"
        "    else:\n"
        "        posting = tx.transaction_date_l1\n"
        "    invoice.booked_date_l1 = posting\n",
        "    if cmd.change_type == 'correction':\n"
        "        posting = cmd.issue_date_l1\n"
        "    else:\n"
        "        posting = cmd.booked_date_l1\n"
        "    invoice.booked_date_l1 = posting\n",
    ),
    "调用参数来自其他列": (
        "    invoice.booked_date_l1 = resolve_date(tx.transaction_date_l1)\n",
        "    invoice.booked_date_l1 = resolve_date(cmd.booked_date_l1)\n",
    ),
}


class Test推导形状:
    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    def test_真推导必须报出(self, metadata, shape):
        derived, _ = _SHAPES[shape]
        hits = scan_sources([("probe.py", _SHAPE_HEADER + derived)], metadata)
        assert len(hits) == 1, f"{shape} 没被报出: {hits}"
        assert hits[0].model == "Invoice" and hits[0].field == "booked_date_l1"
        assert hits[0].reads, "报出条目必须点名读了哪一列"

    @pytest.mark.parametrize("shape", sorted(_SHAPES))
    def test_同形状但值来自入参不报(self, metadata, shape):
        _, from_input = _SHAPES[shape]
        hits = scan_sources([("probe.py", _SHAPE_HEADER + from_input)], metadata)
        assert not hits, f"{shape} 的入参写法被误报: {hits}"

    def test_构造入参形态同样报出(self, metadata):
        """新记录的 L1 字段从别的记录取列值（构造器 kwargs）也必须报出。"""
        source = (
            "from lineage import writes\n"
            "from models import BankTransaction, Invoice\n"
            "\n"
            "@writes(Invoice.booked_date_l1)\n"
            "def handle(cmd: CreateInvoice, db: Any):\n"
            "    tx = db.query(BankTransaction).first()\n"
            "    invoice = Invoice(booked_date_l1=tx.transaction_date_l1)\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].kind == "构造入参", hits

    def test_跨函数传递的污点能追到(self, metadata):
        """推导藏在中间变量里（先赋值给局部名，再写字段）也必须报出。"""
        source = (
            "from lineage import writes\n"
            "from models import BankTransaction, Invoice\n"
            "\n"
            "@writes(Invoice.booked_date_l1)\n"
            "def handle(cmd: CreateInvoice, db: Any):\n"
            "    tx = db.query(BankTransaction).first()\n"
            "    posting = tx.transaction_date_l1\n"
            "    invoice = db.query(Invoice).first()\n"
            "    invoice.booked_date_l1 = posting\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].reads == (("tx", "transaction_date_l1"),), hits


# ═══════════════════════════════════════════════════════════════
# 收窄的反证：摘掉收窄必红
# ═══════════════════════════════════════════════════════════════
class Test收窄反证:
    _CLASS_REF_SOURCE = (
        "from lineage import writes\n"
        "from models import Invoice\n"
        "\n"
        "@writes(Invoice.booked_date_l1)\n"
        "def handle(cmd: UpdateInvoice, db: Any):\n"
        "    invoice = db.query(Invoice).filter(\n"
        "        Invoice.booked_date_l1 == cmd.booked_date_l1).first()\n"
        "    invoice.booked_date_l1 = invoice.booked_date_l1\n"
    )

    def test_类级别列引用不算值读取(self, metadata):
        """查询谓词里的 `Invoice.booked_date_l1` 是类级别列引用，不把查到的记录污点化。"""
        assert not scan_sources([("probe.py", self._CLASS_REF_SOURCE)], metadata)

    def test_摘掉类级别收窄后同形状必须报出(self, metadata, monkeypatch):
        """反证：把「类级别引用不算列读」关掉，上面那条必须转红。"""
        monkeypatch.setattr(_FunctionAnalyzer, "_is_class_reference", lambda self, base: False)
        hits = scan_sources([("probe.py", self._CLASS_REF_SOURCE)], metadata)
        assert hits, "关掉收窄后仍然不报，这条收窄是空转"

    _PATCH_SOURCE = (
        "from lineage import writes\n"
        "from models import Invoice\n"
        "\n"
        "@writes(Invoice.change_date_l1)\n"
        "def handle(cmd: UpdateInvoice, db: Any):\n"
        "    invoice = db.query(Invoice).first()\n"
        "    invoice.change_date_l1 = cmd.change_date_l1 or invoice.change_date_l1\n"
    )

    def test_目标对象自己的同名字段是PATCH沿用(self, metadata):
        """`invoice.change_date_l1 = ... or invoice.change_date_l1` 沿用自身旧值，不算推导。"""
        assert not scan_sources([("probe.py", self._PATCH_SOURCE)], metadata)

    def test_摘掉PATCH沿用收窄后同形状必须报出(self, metadata, monkeypatch):
        """反证：把「同对象同名字段」摘掉，上面那条必须转红。"""
        monkeypatch.setattr(sys.modules[__name__], "_is_self_read", lambda *a: False)
        hits = scan_sources([("probe.py", self._PATCH_SOURCE)], metadata)
        assert hits, "关掉收窄后仍然不报，这条收窄是空转"

    def test_同对象的其他字段仍然报出(self, metadata):
        """沿用收窄只摘「同对象同名字段」，同对象的其他字段照报。"""
        source = (
            "from lineage import writes\n"
            "from models import Invoice\n"
            "\n"
            "@writes(Invoice.booked_date_l1)\n"
            "def handle(cmd: UpdateInvoice, db: Any):\n"
            "    invoice = db.query(Invoice).first()\n"
            "    invoice.booked_date_l1 = cmd.booked_date_l1 or invoice.issue_date_l1\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].reads == (("invoice", "issue_date_l1"),), hits

    _UNKNOWN_BASE_SOURCE = (
        "from lineage import writes\n"
        "from models import ExpensePaymentAllocation\n"
        "\n"
        "@writes(ExpensePaymentAllocation.amount_l1)\n"
        "def create_payment_allocations(db, account_id: int, payment, allocations):\n"
        "    rows = [ExpensePaymentAllocation(amount_l1=item.amount) for item in allocations]\n"
        "\n"
        "def caller(cmd: CreatePayment, db: Any):\n"
        "    create_payment_allocations(db, cmd.account_id, payment, cmd.allocations)\n"
    )

    def test_调用方传入参容器时不报(self, metadata):
        """无注解参数靠调用点定类别：调用方传 `cmd.allocations` 就是入参容器，不算列读。"""
        assert not scan_sources([("probe.py", self._UNKNOWN_BASE_SOURCE)], metadata)

    def test_摘掉调用点解析后同一形状必须报出(self, metadata):
        """反证：不做调用点解析，`item` 判不出类别，`item.amount` 就会被误报。"""
        hits = scan_sources([("probe.py", self._UNKNOWN_BASE_SOURCE)], metadata,
                            use_call_sites=False)
        assert hits, "关掉调用点解析后仍然不报，调用点分析是空转"

    def test_调用方传模型实例时必报(self, metadata):
        """调用方传查询结果就是模型实例，读它的列必须报出。"""
        source = (
            "from lineage import writes\n"
            "from models import Expense, PersonalAdvance\n"
            "\n"
            "@writes(PersonalAdvance.amount_l1)\n"
            "def create_linked_expense_advance(db, account_id: int, expense):\n"
            "    advance = PersonalAdvance(amount_l1=expense.amount_l1)\n"
            "\n"
            "def caller(cmd: CreateExpenseAdvance, db: Any):\n"
            "    db_expense = db.query(Expense).first()\n"
            "    create_linked_expense_advance(db, cmd.account_id, db_expense)\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].reads == (("expense", "amount_l1"),), hits

    def test_经容器与元组解包传来的推导也报出(self, metadata):
        """判据原先的盲区：金额经「仓内函数返回值 → 推导式解包」传进 L1 字段。"""
        source = (
            "from lineage import writes\n"
            "from models import FixedAsset, PersonalAdvance\n"
            "\n"
            "@writes(PersonalAdvance.amount_l1)\n"
            "def create_linked_asset_advance(db, account_id: int, asset):\n"
            "    rows = _asset_journal_rows(db, account_id, asset.id)\n"
            "    credit_2241 = sum((credit for code, _, credit in rows), Decimal('0'))\n"
            "    advance = PersonalAdvance(amount_l1=credit_2241)\n"
            "\n"
            "def caller(cmd: CreateAssetAdvance, db: Any):\n"
            "    asset = db.query(FixedAsset).first()\n"
            "    create_linked_asset_advance(db, cmd.account_id, asset)\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1, f"账本行推导没被报出: {hits}"
        assert ("asset", "id") in hits[0].reads, hits



class Test显式别名返回槽:
    _SOURCE = (
        "from models import Invoice\n"
        "def original_facts(cmd: ReverseInvoice, db):\n"
        "    red = db.query(Invoice).first()\n"
        "    day = red.issue_date_l1.date()\n"
        "    return red, red.amount_with_tax_l1, day, cmd.data.booked_date_l1\n"
    )
    _WRITER = (
        "from .owned_source import original_facts as actual_facts\n"
        "from lineage import writes\n"
        "from models import Invoice\n"
        "@writes(Invoice.booked_date_l1)\n"
        "def handle(cmd: ReverseInvoice, db):\n"
        "    invoice, amount, day, user_day = actual_facts(cmd, db)\n"
    )

    def _sources(self, code, source=None):
        return [("backend/commands/owned_source.py", source or self._SOURCE),
                ("backend/commands/writer.py", code)]

    def test_已核原件经显式别名返回槽仍被判出(self, metadata):
        hits = scan_sources(self._sources(self._WRITER + "    invoice.booked_date_l1 = day\n"), metadata)
        assert len(hits) == 1, hits
        assert hits[0].reads == (("red", "issue_date_l1"),)
        assert hits[0].shape == SHAPE_TRUTH_SOURCE_READ

    def test_同返回元组其他原件列不污染实际入参槽(self, metadata):
        code = self._WRITER + "    invoice.booked_date_l1 = user_day\n"
        assert not scan_sources(self._sources(code), metadata)

    def test_被遮蔽的别名不是已证明的返回边(self, metadata):
        code = self._WRITER.replace("    invoice, amount, day, user_day = actual_facts(cmd, db)\n",
                                    "    actual_facts = cmd.data.read_facts\n"
                                    "    invoice, amount, day, user_day = actual_facts(cmd, db)\n")
        assert not scan_sources(self._sources(code + "    invoice.booked_date_l1 = day\n"), metadata)

    def test_已识别的原件列不能因别名而逃出未登记检查(self, metadata):
        code = self._WRITER + "    invoice.booked_date_l1 = day\n"
        hits = scan_sources(self._sources(code), metadata)
        assert hits and all(hit.key == ("Invoice", "booked_date_l1", "handle") for hit in hits)
        assert not scan_sources(self._sources(code), metadata, use_call_sites=False)

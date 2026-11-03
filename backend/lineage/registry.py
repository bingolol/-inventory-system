"""数据血缘装饰器注册表与校验逻辑

设计基于数字源原则四层级：
- L1 外部输入（发票金额、银行流水、用户录入）
- L2 引擎计算（移动加权平均成本、税额、凭证金额）
- L3 政策配置（税率、纳税人类型、主数据价格）
- L4 派生汇总（科目余额、库存缓存、报表数字）

声明只有一种写法——对 ORM 列的引用，层级与来源都由列本身派生：
    @writes(StockMove.unit_cost_l2)
    @derives(Inventory.quantity_l4, from_fields=[StockMove.quantity_l1])

旧字符串写法（`@writes("StockMove.unit_cost_l2", tier=TIER_L2, source="engine")`）已在
#207 从接口删除：首参是字符串、或还带着 tier/source，装饰器求值就抛
LineageDeclarationError 并点名改用列引用；tests/invariants/test_lineage_column_ref.py
的 Test结构锁 扫全仓 AST，断言旧写法不能回流。

装饰器求值（= 模块 import）时对照 SQLAlchemy 映射校验：列不存在、模型不在映射里、
字段名没有 _l1~_l4 后缀、注释 [L?-...] 前缀缺失或与后缀冲突，都当场失败（TS00）。
删列或改名会让声明模块导入失败，门禁因此变红。层级只有一个真相：字段名后缀
_l1~_l4；列元数据里的 info["tier"] 副本已删除，出现即 TS06 违规；全仓任何列的
注释前缀与后缀冲突都是 TS07。

合法数据链规则：
- 层级单调不降：L1→L2→L4 合法；L4→L2 非法（回写）
- writer 唯一：每个 L2 真相源字段只能由一个 writer 写入（避免双算法）
- 禁止跳层：L1 直写 L4 缺少 L2 计算环节属可疑（除期初余额等例外）
- L4 不作为下游计算输入：L4 字段被 @reads 引用即违规，**只有出口层例外**
  （出口层只是把已算好的派生值装配进响应展示，见下面的 SCOPES；#228）
"""
from __future__ import annotations
import functools
import importlib
import pkgutil
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field as dc_field
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Callable, Optional


# ═══════════════════════════════════════════════════════════════
# 层级常量
# ═══════════════════════════════════════════════════════════════
TIER_L1 = "L1"  # 外部输入
TIER_L2 = "L2"  # 引擎计算
TIER_L3 = "L3"  # 政策配置
TIER_L4 = "L4"  # 派生汇总

TIER_ORDER = {TIER_L1: 1, TIER_L2: 2, TIER_L3: 2, TIER_L4: 3}
# L3 与 L2 同序：L3 是政策输入，不参与 L1→L2→L4 的派生链，
# 但 L3 不能由 L4 派生（回写禁止）

#: 层级唯一真相 = 字段名后缀（#204）。列元数据不再复制这个值。
SUFFIX_TIER = {"_l1": TIER_L1, "_l2": TIER_L2, "_l3": TIER_L3, "_l4": TIER_L4}
#: 列引用形式没写 source 时的兜底；列上有 info["source"] 时以列为准
#: （实测 11 列是「后缀 L1 但来源 engine」的测算对照槽位，映射不等价，不能反推层级）
TIER_DEFAULT_SOURCE = {TIER_L1: "external", TIER_L2: "engine",
                       TIER_L3: "policy", TIER_L4: "derived"}
_COMMENT_TIER_RE = re.compile(r"^\[L([1-4])-")

BACKEND_DIR = Path(__file__).resolve().parents[1]


# ═══════════════════════════════════════════════════════════════
# 作域：读方代码在哪一层（L4 展示读取只在出口层放行，#228）
# ═══════════════════════════════════════════════════════════════
#: 「哪些模块算出口层」只有一个位置：判据（TS02 / AS-08 / AS-10）只引用作域名，
#: 不各自散写目录。口径见 docs/架构/单一真相源原则.md §2.12。
#:
#: 与 tests/guard/rules.py 的 SCOPES 同一个约束、不同的投影：护栏拿到的是文件路径
#: （用 (根目录, glob) 匹配），血缘声明拿到的是模块名 func_module（backend 平铺，
#: 形如 routers.bank_reconcile），所以这里按顶层包分档。这张表留在 lineage 侧而不
#: 是复用护栏那份，因为 backend 不能反向 import tests/——桌面产物不收 tests
#: （#204 把扫描器搬进 backend 就是同一个病）；护栏以后要复用，从这里取。
SCOPES: dict[str, tuple[str, ...]] = {
    #: 出口层 = HTTP 响应装配（routers/）与命令回执装配（commands/）
    "export": ("routers", "commands"),
}
EXPORT_SCOPE = "export"


def in_scope(module_name: str, scope_name: str) -> bool:
    """声明所在模块是否落在某个作域（按 SCOPES 的顶层包匹配）。

    模块名取不到时算「不在任何作域」= 按最严一档处理，绝不因为定位失败而放行。
    """
    if not module_name:
        return False
    return module_name.split(".", 1)[0] in SCOPES[scope_name]


class LineageDeclarationError(RuntimeError):
    """血缘声明对不上真实列（#204）：在装饰器求值时抛，模块 import 即失败。

    需求方已接受这一失效方式（桌面打包版也会因此起不来），换来的是声明表
    不再能凭空指向不存在的模型或字段。
    """


# ═══════════════════════════════════════════════════════════════
# 列元数据对照
# ═══════════════════════════════════════════════════════════════
_mapped_columns: Optional[dict[str, dict[str, Any]]] = None

#: 模型图自身的模块：在这些模块的执行栈上映射表还是半成品，求出来的列不能缓存
MODEL_GRAPH_MODULES = frozenset({
    "models", "models_bank", "models_facts", "models_finance", "models_knowledge",
    "models_reporting", "models_tax_evidence", "models_todos", "database",
})


def _inside_model_graph() -> bool:
    """当前调用栈是否落在模型层的 import 里（那一刻映射表还不完整）。"""
    frame = sys._getframe()
    while frame is not None:
        if frame.f_globals.get("__name__") in MODEL_GRAPH_MODULES:
            return True
        frame = frame.f_back
    return False


def mapped_columns() -> dict[str, dict[str, Any]]:
    """模型名 → {列名: Column}，对照已注册的 SQLAlchemy 映射。

    循环导入实测不是障碍：models / models_finance / models_reporting / models_facts /
    models_knowledge 都不 import lineage，所以 lineage 引模型层不会成环。
    代价是 lineage 在这里被拖重：第一次求值声明就会间接拉起
    database / workspace / errors。因此保持惰性 import——只读 TIER_* 常量的模块
    （如 schemas）不会付出这个代价。

    「栈在模型图里」时求到的是半成品（那一刻映射类还没建完），绝不能缓存，否则整个
    进程后续都拿不到列。列引用写法的首参必然来自一个已建好的映射类，正常声明走不到
    这个分支；它防的是「模型层 import 期间就求值声明」这种写法本身。
    """
    global _mapped_columns
    if _mapped_columns is not None:
        return _mapped_columns

    partial = _inside_model_graph()
    import models  # noqa: F401  模型图的根，它自己 import models_reporting/models_facts/...
    for info in pkgutil.iter_modules([str(BACKEND_DIR)]):
        # models_bank / models_finance / models_knowledge 不在根模块的 import 链上，
        # 漏掉它们会让这些表上的列一律被判「模型不存在」。
        if info.name.startswith("models"):
            importlib.import_module(info.name)
    from database import Base

    columns: dict[str, dict[str, Any]] = {}
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        columns[cls.__name__] = dict(cls.__table__.columns)
    if not partial:
        _mapped_columns = columns
    return columns


def suffix_tier(field_name: str) -> Optional[str]:
    """字段名后缀 → 层级；没有 _l1~_l4 后缀返回 None（层级无真相源）。"""
    for suffix, tier in SUFFIX_TIER.items():
        if field_name.endswith(suffix):
            return tier
    return None


def _missing(path: str, reason: str, decorator: str) -> LineageDeclarationError:
    model_name, _, field_name = path.partition(".")
    candidates = []
    columns = mapped_columns().get(model_name)
    if columns and field_name:
        candidates = get_close_matches(field_name, list(columns), n=3, cutoff=0.6)
    hint = f"相近字段：{', '.join(candidates)}。" if candidates else ""
    return LineageDeclarationError(
        f"{decorator} 声明对不上真实列：{path} —— {reason}。{hint}"
        f"列引用写法：{decorator[1:]}({model_name}.{field_name or '字段名'})，"
        f"模型类与列名都要真实存在。"
    )


def validate_column(path: str, *, decorator: str) -> str:
    """校验一条声明指向真实存在的列，并核对注释里的层级前缀；返回后缀层级。

    在装饰器求值时调用，失败即抛 LineageDeclarationError —— 也就是 import 期失败。
    字段名必须带 _l1~_l4 后缀：后缀是层级唯一真相，没有后缀就没有层级可派生。
    """
    if "." not in path:
        raise _missing(path, "缺少 `模型.字段` 结构", decorator)
    model_name, field_name = path.split(".", 1)
    columns = mapped_columns().get(model_name)
    if columns is None:
        raise _missing(path, f"模型 {model_name} 不在 SQLAlchemy 映射里", decorator)
    column = columns.get(field_name)
    if column is None:
        raise _missing(path, f"模型 {model_name} 没有字段 {field_name}", decorator)

    tier = suffix_tier(field_name)
    if tier is None:
        raise _missing(path, "字段名没有 _l1~_l4 后缀，层级没有真相来源", decorator)

    match = _COMMENT_TIER_RE.match(column.comment or "")
    if match is None:
        raise _missing(
            path, f"列注释缺 `[L{tier[-1]}-...]` 层级前缀（后缀是 {tier}），"
                  f"当前注释: {column.comment!r}", decorator)
    if f"L{match.group(1)}" != tier:
        raise _missing(
            path, f"列注释前缀写的是 L{match.group(1)}，与字段名后缀指示的 {tier} 冲突；"
                  f"层级唯一真相是后缀，改注释不要改后缀", decorator)
    return tier


def column_source(column: Any, tier: str) -> str:
    """列的来源事实：以列元数据为准，缺则按层级兜底（外部/引擎/政策/派生）。"""
    declared = (column.info or {}).get("source")
    if declared:
        return str(declared)
    return TIER_DEFAULT_SOURCE[tier]


@dataclass(frozen=True)
class FieldRef:
    """字段引用：Model.field_name 字符串路径"""
    path: str  # 例如 "StockMove.unit_cost_l2"

    @property
    def model_name(self) -> str:
        return self.path.split(".")[0]

    @property
    def field_name(self) -> str:
        return self.path.split(".", 1)[1]

    @property
    def tier_from_suffix(self) -> Optional[str]:
        """从字段名后缀推断层级（_l1~_l4）"""
        return suffix_tier(self.field_name)


def resolve_target(target: Any, *, decorator: str) -> tuple[FieldRef, str, str]:
    """把声明首参解析成 (字段引用, 层级, 来源)：只认列引用。

    层级取字段名后缀，来源取列元数据 info["source"]，两者都不在参数里手写。
    首参的形状在装饰器被调用时就判掉了（见 _check_declaration_target），这里只管求值。
    """
    column, model_name, field_name = _as_column(target)
    tier = validate_column(f"{model_name}.{field_name}", decorator=decorator)
    return (FieldRef(f"{model_name}.{field_name}"), tier, column_source(column, tier))


def _string_target_rejected(target: str, decorator: str) -> LineageDeclarationError:
    """字符串首参的迁移提示；decorator 可能带部位（"@derives from_fields"）。"""
    model_name, _, field_name = target.partition(".")
    placeholder = f"{model_name}.{field_name or '字段名'}"
    fix = (f"from_fields=[{placeholder}]" if decorator.endswith("from_fields")
           else f"{decorator[1:]}({placeholder})")
    return LineageDeclarationError(
        f"{decorator} 不接受字符串路径 {target!r}：旧写法要手写的层级与来源，"
        f"现在都由列本身派生。改传列引用 {fix}")


def _describe_target(target: Any) -> str:
    """给报错用的人话版首参：列引用打成 模型.字段，其他形状打类型与 repr。"""
    try:
        _, model_name, field_name = _as_column(target)
    except LineageDeclarationError:
        return f"{type(target).__name__}: {target!r}"
    return f"{model_name}.{field_name}"


def _check_declaration_target(target: Any, decorator: str,
                              legacy_args: tuple, legacy_kwargs: dict) -> None:
    """声明的参量形状在装饰器被调用时就判掉，报错点对着写错的那一行。

    自己报错而不是让它退化成 TypeError：load_declarations() 只把
    LineageDeclarationError 原样抛给调用方，其他异常会变成一条笼统的「模块导入失败」，
    改代码的人看不到该换成什么写法。
    """
    if isinstance(target, str):
        raise _string_target_rejected(target, decorator)
    if legacy_args or legacy_kwargs:
        leftovers = ", ".join([*(repr(a) for a in legacy_args), *sorted(legacy_kwargs)])
        raise LineageDeclarationError(
            f"{decorator} 的参数只有首参这个列引用（{_describe_target(target)}）："
            f"层级与来源由列本身派生，不要再传 tier/source（{leftovers}）")


def _as_column(target: Any) -> tuple[Any, str, str]:
    """取列引用背后的 (Column, 模型名, 字段名)；不是列就报可诊断的声明错误。"""
    try:
        from sqlalchemy.orm.attributes import InstrumentedAttribute
        from sqlalchemy import Column as SAColumn
    except ImportError:  # pragma: no cover - sqlalchemy 是硬依赖
        InstrumentedAttribute = SAColumn = ()  # type: ignore[assignment]

    if isinstance(target, InstrumentedAttribute):
        cls = target.class_
        return getattr(cls.__table__.columns, target.key, None), cls.__name__, target.key
    if isinstance(target, SAColumn):
        return target, target.table.name, target.key
    raise LineageDeclarationError(
        f"血缘声明要传列引用（如 StockMove.unit_cost_l2），"
        f"收到 {type(target).__name__}: {target!r}")


# ═══════════════════════════════════════════════════════════════
# 记录结构
# ═══════════════════════════════════════════════════════════════
@dataclass
class WriteRecord:
    """函数对某字段的写入声明"""
    field: FieldRef
    tier: str           # 声明的层级
    source: str         # external / engine / policy / derived
    func_qualname: str  # 函数完整限定名
    func_module: str
    is_derived: bool = False  # @derives 装饰的派生写入（L4 缓存更新）
    from_fields: list = None  # @derives 的源字段路径列表（仅 is_derived=True 时有效）


@dataclass
class ReadRecord:
    """函数对某字段的读取声明"""
    field: FieldRef
    tier: str
    source: str
    func_qualname: str
    func_module: str

    @property
    def in_export_scope(self) -> bool:
        """读方是否在出口层：只有这一层允许把 L4 派生值读出去展示（#228）"""
        return in_scope(self.func_module, EXPORT_SCOPE)


@dataclass
class LineageViolation:
    """数据链违规"""
    code: str           # TS01~TS99
    severity: str       # ERROR / WARNING
    rule: str           # 规则名
    message: str
    field: Optional[str] = None
    writers: list = dc_field(default_factory=list)
    readers: list = dc_field(default_factory=list)


# ═══════════════════════════════════════════════════════════════
# 全局注册表
# ═══════════════════════════════════════════════════════════════
class _LineageRegistry:
    """writer/reader 全局注册表"""

    def __init__(self):
        self._writes: list[WriteRecord] = []
        self._reads: list[ReadRecord] = []

    def add_write(self, rec: WriteRecord) -> None:
        self._writes.append(rec)

    def add_read(self, rec: ReadRecord) -> None:
        self._reads.append(rec)

    @property
    def writes(self) -> list[WriteRecord]:
        return list(self._writes)

    @property
    def reads(self) -> list[ReadRecord]:
        return list(self._reads)

    def writers_for(self, field_path: str) -> list[WriteRecord]:
        return [w for w in self._writes if w.field.path == field_path]

    def readers_for(self, field_path: str) -> list[ReadRecord]:
        return [r for r in self._reads if r.field.path == field_path]

    def all_written_fields(self) -> set[str]:
        return {w.field.path for w in self._writes}

    def all_read_fields(self) -> set[str]:
        return {r.field.path for r in self._reads}

    def reset(self) -> None:
        """测试用：清空注册表"""
        self._writes.clear()
        self._reads.clear()


REGISTRY = _LineageRegistry()


# ═══════════════════════════════════════════════════════════════
# 装饰器
# ═══════════════════════════════════════════════════════════════
def writes(target, *legacy, **legacy_kwargs):
    """声明函数写入某真相源字段

    Args:
        target: 列引用（StockMove.unit_cost_l2）；层级取字段名后缀，
            来源取列元数据 info["source"]，都不在参数里手写

    用法:
        @writes(StockMove.quantity_l1)
        @writes(StockMove.unit_cost_l2)
        def inbound(self, ...): ...
    """
    _check_declaration_target(target, "@writes", legacy, legacy_kwargs)

    def decorator(func: Callable) -> Callable:
        ref, resolved_tier, resolved_source = resolve_target(
            target, decorator="@writes")
        REGISTRY.add_write(WriteRecord(
            field=ref, tier=resolved_tier, source=resolved_source,
            func_qualname=func.__qualname__,
            func_module=getattr(func, "__module__", ""),
        ))

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        return wrapper
    return decorator


def reads(target, *legacy, **legacy_kwargs):
    """声明函数读取某真相源字段

    用于报表/读取方，扫描器据此校验读取的字段是否合法真相源。

    Args:
        target: 列引用（StockMove.unit_cost_l2）；层级与来源同 @writes，由列派生

    用法:
        @reads(StockMove.unit_cost_l2)
        def calc_cogs(...): ...
    """
    _check_declaration_target(target, "@reads", legacy, legacy_kwargs)

    def decorator(func: Callable) -> Callable:
        ref, resolved_tier, resolved_source = resolve_target(
            target, decorator="@reads")
        REGISTRY.add_read(ReadRecord(
            field=ref, tier=resolved_tier, source=resolved_source,
            func_qualname=func.__qualname__,
            func_module=getattr(func, "__module__", ""),
        ))

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        return wrapper
    return decorator


def derives(target, from_fields, *legacy, **legacy_kwargs):
    """声明函数计算某派生字段（L4 缓存）来自哪些源字段

    用于 LedgerEngine.update_balance / InventoryEngine._update_cache 等
    L4 缓存更新方法，显式声明 L4 ← L2 的派生关系。

    Args:
        target: 派生字段的列引用（LedgerAccountBalance.balance_l4）
        from_fields: 源字段列引用列表，与首参同一套存在性校验

    用法:
        @derives(LedgerAccountBalance.balance_l4,
                 from_fields=[AccountMoveLine.debit_l2, AccountMoveLine.credit_l2])
        def update_balance(self, line): ...
    """
    _check_declaration_target(target, "@derives", legacy, legacy_kwargs)

    def decorator(func: Callable) -> Callable:
        ref, resolved_tier, resolved_source = resolve_target(
            target, decorator="@derives")
        sources = [_resolve_source_ref(src, "@derives from_fields")
                   for src in from_fields]
        module = getattr(func, "__module__", "")
        REGISTRY.add_write(WriteRecord(
            field=ref, tier=resolved_tier, source=resolved_source,
            func_qualname=func.__qualname__,
            func_module=module,
            is_derived=True,
            from_fields=[path for path, _ in sources],
        ))

        # 注册对源字段的读取
        for path, src_tier in sources:
            REGISTRY.add_read(ReadRecord(
                field=FieldRef(path), tier=src_tier, source="engine",
                func_qualname=func.__qualname__,
                func_module=module,
            ))

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        return wrapper
    return decorator


def _resolve_source_ref(target: Any, decorator: str) -> tuple[str, str]:
    """@derives 的源字段引用 → (路径, 层级)；只认列引用，同样在 import 期校验。"""
    if isinstance(target, str):
        raise _string_target_rejected(target, decorator)
    _, model_name, field_name = _as_column(target)
    path = f"{model_name}.{field_name}"
    return path, validate_column(path, decorator=decorator)


# ═══════════════════════════════════════════════════════════════
# 不变量校验
# ═══════════════════════════════════════════════════════════════
def validate_invariants() -> list[LineageViolation]:
    """校验数据链不变量，返回违规列表

    校验规则：
    - TS01 [ERROR] writer 唯一性：每个 L2 真相源字段只能有一个 writer
    - TS02 [ERROR] 禁止 L4 当下游计算输入：L4 字段被非出口层的 @reads 引用即违规；
      出口层（SCOPES["export"]）把派生值读出去展示是合法声明（#228）
    - TS03 [ERROR] 层级回写禁止：writer 的 tier 低于同字段 reader 的 tier
    - TS04 [WARNING] 跳层警告：L1→L4 派生缺少 L2 中间环节
    - TS05 [ERROR] 字段后缀与声明 tier 不一致
    - TS06 [ERROR] 列元数据里还留着层级副本 info["tier"]（#204：层级只剩后缀一份真相）
    - TS07 [ERROR] 列注释的 [L?-] 前缀与字段名后缀冲突
    """
    violations: list[LineageViolation] = []

    # TS06 / TS07：列元数据自身（不看声明，看映射）
    for model_name, columns in sorted(mapped_columns().items()):
        for field_name, column in sorted(columns.items()):
            tier = suffix_tier(field_name)
            if "tier" in (column.info or {}):
                violations.append(LineageViolation(
                    code="TS06", severity="ERROR", rule="no_tier_metadata_copy",
                    message=f"{model_name}.{field_name} 的列元数据里还留着层级副本 "
                            f"info['tier']={(column.info or {}).get('tier')}；"
                            f"层级唯一真相是字段名后缀 _l1~_l4，删掉这个副本",
                    field=f"{model_name}.{field_name}",
                ))
            match = _COMMENT_TIER_RE.match(column.comment or "")
            if tier and match and f"L{match.group(1)}" != tier:
                violations.append(LineageViolation(
                    code="TS07", severity="ERROR", rule="tier_comment_suffix_mismatch",
                    message=f"{model_name}.{field_name} 注释前缀写 L{match.group(1)}，"
                            f"字段名后缀指示 {tier}；按后缀改注释，层级真相不在注释里",
                    field=f"{model_name}.{field_name}",
                ))

    # TS01: writer 唯一性（仅校验 L2 真相源，L4 派生允许多 writer）
    # 同一类内多方法写同字段合法（如 InventoryEngine.inbound/outbound/reverse 都写 StockMove），
    # 只有不同类写同字段才视为双算法违规
    field_writers: dict[str, list[WriteRecord]] = defaultdict(list)
    for w in REGISTRY.writes:
        if w.tier == TIER_L2 and not w.is_derived:
            field_writers[w.field.path].append(w)

    for path, writers in field_writers.items():
        # 提取类/模块唯一标识（ClassName.method 用 ClassName，module.func 用 module）
        owners = set()
        for w in writers:
            qualname = w.func_qualname
            if "." in qualname:
                owners.add(qualname.rsplit(".", 1)[0])
            else:
                owners.add(w.func_module)
        if len(owners) > 1:
            violations.append(LineageViolation(
                code="TS01", severity="ERROR",
                rule="writer_uniqueness",
                message=f"L2 真相源 {path} 有多个不同类的 writer（双算法风险）: "
                        + ", ".join(sorted(owners)),
                field=path,
                writers=[w.func_qualname for w in writers],
            ))

    # TS02: L4 不可作为下游计算输入（出口层的展示读取除外，见 SCOPES）
    l4_fields = {w.field.path for w in REGISTRY.writes if w.tier == TIER_L4}
    for r in REGISTRY.reads:
        if not (r.field.path in l4_fields or r.tier == TIER_L4):
            continue
        if r.in_export_scope:
            continue
        violations.append(LineageViolation(
            code="TS02", severity="ERROR",
            rule="no_l4_as_truth_source",
            message=f"L4 派生字段 {r.field.path} 被 {r.func_qualname}"
                    f"（{r.func_module}）读取，L4 不可作为下游计算输入",
            field=r.field.path,
            readers=[r.func_qualname],
        ))

    # TS03: 层级回写禁止（writer tier < reader tier）
    # 对每个被读字段，检查是否有更低层级 writer（回写）
    field_write_tier: dict[str, str] = {}
    for w in REGISTRY.writes:
        # 同字段取最高 tier（多个 writer 时 TS01 已报）
        if w.field.path not in field_write_tier or \
           TIER_ORDER.get(w.tier, 0) > TIER_ORDER.get(field_write_tier[w.field.path], 0):
            field_write_tier[w.field.path] = w.tier

    for r in REGISTRY.reads:
        wt = field_write_tier.get(r.field.path)
        if wt and TIER_ORDER.get(wt, 0) < TIER_ORDER.get(r.tier, 0):
            violations.append(LineageViolation(
                code="TS03", severity="ERROR",
                rule="no_reverse_write",
                message=f"{r.field.path} 被 {r.func_qualname} 以 {r.tier} 读取，"
                        f"但 writer 以 {wt} 写入（层级回写）",
                field=r.field.path,
            ))

    # TS04: 跳层警告（L1→L4 缺少 L2）
    derives_records = [w for w in REGISTRY.writes if w.is_derived]
    for d in derives_records:
        # 找该派生函数读取的源字段
        src_reads = [r for r in REGISTRY.reads if r.func_qualname == d.func_qualname]
        has_l1 = any(r.tier == TIER_L1 for r in src_reads)
        has_l2 = any(r.tier == TIER_L2 for r in src_reads)
        if has_l1 and not has_l2 and d.tier == TIER_L4:
            violations.append(LineageViolation(
                code="TS04", severity="WARNING",
                rule="no_skip_tier",
                message=f"{d.func_qualname} 直接从 L1 派生 L4 ({d.field.path})，"
                        f"缺少 L2 计算环节",
                field=d.field.path,
            ))

    # TS05: 字段后缀与声明 tier 不一致
    for w in REGISTRY.writes:
        suffix_tier_value = w.field.tier_from_suffix
        if suffix_tier_value and suffix_tier_value != w.tier:
            violations.append(LineageViolation(
                code="TS05", severity="ERROR",
                rule="tier_suffix_mismatch",
                message=f"{w.field.path} 后缀指示 {suffix_tier_value}，"
                        f"但 @writes/@derives 声明 {w.tier}",
                field=w.field.path,
                writers=[w.func_qualname],
            ))
    for r in REGISTRY.reads:
        suffix_tier_value = r.field.tier_from_suffix
        if suffix_tier_value and suffix_tier_value != r.tier:
            violations.append(LineageViolation(
                code="TS05", severity="ERROR",
                rule="tier_suffix_mismatch",
                message=f"{r.field.path} 后缀指示 {suffix_tier_value}，"
                        f"但 @reads 声明 {r.tier}",
                field=r.field.path,
                readers=[r.func_qualname],
            ))

    return violations

"""血缘判据：声明为 L1 外部输入的字段，其值不得由引擎从其他字段推导（#398）

背景：血缘追溯表把 `Invoice.booked_date_l1` 声明为 L1 外部输入（注释写「记账时点由录入
确定，不是引擎算出来的」），实现却从原票日期推导（`backend/commands/orders/_invoice.py`
的 `red_invoice.booked_date_l1 = posting_date`）。既有判据只看装饰器声明表与列元数据，
看不见函数体里这个值是从别的字段算出来的，声明与实现的冲突可以长期静默。

本文件钉住的口径：
1. 对每个 `@writes(模型.字段_l1)` 声明的函数，扫函数体里对该字段的写入点；写入值只要
   读到别的列（而不是命令入参 / 请求体 / 外部录入）即报出。
2. 识别四种推导形状：直接赋值其他列、`or` 兜底取另一列、条件分支取不同列、
   调用参数来自其他列。每种形状各有一条反证（推导→报出）与一条正对照（入参→不报）。
3. 放行集合为空：命中一律报出，不做整文件/整目录豁免。当前已知的命中逐条登记在
   KNOWN_L1_DERIVATIONS（带分类、理由、跟进），测试断言「实际命中集合 == 登记集合」：
   少报（判据瞎了）与多报（新推导或登记过期）都会红。

三条收窄（每条都配了「摘掉收窄必红」的反证）：
- 类级别列引用（`db.query(models.Invoice).filter(models.Invoice.id == x)`）是查询谓词，
  不是读某个实例的字段值，不算推导。
- 写入目标对象自己的同名字段（`invoice.change_date_l1 = ... invoice.change_date_l1 ...`）
  是 PATCH 沿用，不是「从其他字段推导」。
- 基对象类别判不出来（无注解参数等）时，只有落在带层级后缀列名上的读取才算列读；
  命令入参对象不带 `_l1~_l4` 后缀，不会被误伤。

运行：pytest tests/invariants/test_l1_write_source_guard.py -v
"""
from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

TIER_SUFFIXES = ("_l1", "_l2", "_l3", "_l4")
#: 真正写了血缘装饰器的只有这两个目录（scripts/ 与 tests/ 里出现的是文档字符串与源码样例）
SCAN_ROOTS = ("backend", "mcp_server")
SCAN_SKIP = frozenset({"__pycache__", "node_modules", ".venv", "dist", "build",
                       "ARCHIVE", "migrations"})

MODEL, INPUT, UNKNOWN = "model", "input", "unknown"


# ═══════════════════════════════════════════════════════════════
# 元数据：哪些名字是模型类、列、关系、仓内函数
# ═══════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class LineageMetadata:
    models: frozenset[str]
    columns: frozenset[str]
    tier_columns: frozenset[str]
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


@pytest.fixture(scope="module")
def metadata() -> LineageMetadata:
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
        tier_columns=frozenset(c for c in columns if c.endswith(TIER_SUFFIXES)),
        relationships=frozenset(relationships),
        repo_functions=_repo_function_names(REPO_ROOT),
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

    def __init__(self, func: ast.AST, meta: LineageMetadata):
        self.func = func
        self.meta = meta
        self.kinds: dict[str, str] = {}
        self.bindings: dict[str, list[ast.expr]] = {}
        self.taint: dict[str, set[tuple[str, str]]] = {}
        self.key_taint: dict[str, dict[str, set[tuple[str, str]]]] = {}
        self._classify_params()
        self._collect_bindings()
        self._classify_bindings()
        self._propagate_taint()

    # ---- 名字类别 ----
    def _classify_params(self):
        args = self.func.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is None:
                self.kinds[arg.arg] = UNKNOWN
                continue
            names = _annotation_names(arg.annotation)
            self.kinds[arg.arg] = MODEL if names & self.meta.models else INPUT

    def _collect_bindings(self):
        for node in ast.walk(self.func):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(target, node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._bind(node.target, node.value)
            elif isinstance(node, ast.For):
                self._bind(node.target, node.iter)
            elif isinstance(node, ast.With):
                for item in node.items:
                    if item.optional_vars is not None:
                        self._bind(item.optional_vars, item.context_expr)

    def _bind(self, target: ast.AST, value: ast.expr):
        if isinstance(target, ast.Name):
            self.bindings.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                if isinstance(element, ast.Name):
                    self.bindings.setdefault(element.id, []).append(value)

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
                if not self._counts_as_column_read(kind, sub.attr):
                    continue
                signatures.add((ast.unparse(sub.value), sub.attr))
            elif isinstance(sub, ast.Name) and sub.id in self.taint \
                    and id(sub) not in resolved_containers:
                signatures |= self.taint[sub.id]
        return signatures

    def _counts_as_column_read(self, kind: str, attr: str) -> bool:
        """判不出类别的对象只认带层级后缀的列名：命令入参对象不用 _l1~_l4 命名。"""
        if attr not in self.meta.columns:
            return False
        if kind == UNKNOWN:
            return attr in self.meta.tier_columns
        return True

    def _propagate_taint(self):
        changed = True
        while changed:
            changed = False
            for name, exprs in self.bindings.items():
                if name not in self.taint:
                    signatures: set[tuple[str, str]] = set()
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

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.model, self.field, self.writer)


def _is_self_read(signature: tuple[str, str], target: str, field: str) -> bool:
    """写入目标对象自己的同名字段（PATCH 沿用 / 兜底取自身旧值）不算从其他字段推导。"""
    return signature == (target, field)


def scan_sources(sources, meta: LineageMetadata) -> list[WriteSite]:
    """扫给定源码（(相对路径, 源码) 序列），返回「L1 字段值来自其他列」的写入点。"""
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
            analyzer = _FunctionAnalyzer(func, meta)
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
                    ))
    return hits


def scan_repo(meta: LineageMetadata, repo: Path = REPO_ROOT) -> list[WriteSite]:
    return scan_sources(_iter_sources(repo), meta)


# ═══════════════════════════════════════════════════════════════
# 已知命中登记（逐条具名 + 分类 + 理由 + 跟进）
# ═══════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class KnownDerivation:
    model: str
    field: str
    writer: str
    sites: int
    category: str
    reason: str
    follow_up: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.model, self.field, self.writer)


#: 分类只有两档：
#: - 真问题-待修：声明是 L1 外部输入，值却是算出来的/从别的记录推出来的，要改实现或改层级；
#: - 设计如此-待拍板：推导是业务设计（红冲镜像、关联单据复制源单据事实），是否登记成
#:   设计例外由 bigboss 拍板，拍板前一律报出、不豁免。
KNOWN_L1_DERIVATIONS: tuple[KnownDerivation, ...] = (
    KnownDerivation(
        "Invoice", "booked_date_l1", "handle", 1, "真问题-待修",
        "红冲记账日取原票开票日/红票自身变更日（_invoice.py 的 posting_date），"
        "与列注释「记账时点由录入确定，不是引擎算出来的」冲突",
        "#396 修实现后删除本条"),
    KnownDerivation(
        "FixedAsset", "original_value_l1", "handle", 1, "真问题-待修",
        "资产原值在含税/不含税之间取值，分支取决于 invoice.invoice_type 与已确认业务事实，"
        "不是录入值本身",
        "待 bigboss 定口径：要求显式录入原值，或把该列改成引擎计算层级"),
    KnownDerivation(
        "PersonalAdvanceRepayment", "amount_l1", "handle", 1, "设计如此-待拍板",
        "无关联偿还金额取银行流水金额（同一事实在关联记录上的复制）",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvanceRepayment", "repayment_date_l1", "handle", 1, "设计如此-待拍板",
        "偿还日期取银行流水交易日期（异名字段的跨记录复制）",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalTransaction", "amount_l1", "handle", 1, "设计如此-待拍板",
        "更新流水用「冲红旧行 + 新建新行」实现，未提供的字段沿用旧行同名字段（跨记录 PATCH 沿用）",
        "待 bigboss 拍板：登记为设计例外，或改成就地更新"),
    KnownDerivation(
        "PersonalTransaction", "date_l1", "handle", 1, "设计如此-待拍板",
        "同上：未提供日期时沿用旧行 date_l1",
        "待 bigboss 拍板：登记为设计例外，或改成就地更新"),
    KnownDerivation(
        "ProjectCostTransfer", "amount_l1", "handle", 1, "真问题-待修",
        "结转金额 = 本批次归集行金额之和（账本计算），列注释已写明是逐分勾稽后的和",
        "待 bigboss 定口径：列注释已声明来源 engine，考虑改层级或显式登记为设计例外"),
    KnownDerivation(
        "ProjectCostTransferItem", "amount_l1", "handle", 1, "真问题-待修",
        "结转明细金额 = 归集行金额快照，由 _entry_amount 从账本行算出",
        "待 bigboss 定口径：与 ProjectCostTransfer.amount_l1 同批处理"),
    KnownDerivation(
        "Receipt", "amount_l1", "reverse_single_receipt", 1, "设计如此-待拍板",
        "红冲收款行金额 = 原收款金额取负，镜像行必须复制原单事实",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "Receipt", "receipt_date_l1", "reverse_single_receipt", 1, "设计如此-待拍板",
        "红冲收款行日期未显式给定时取原收款日期（BR-21 禁止用 now() 回退）",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "Payment", "amount_l1", "reverse_single_payment", 1, "设计如此-待拍板",
        "红冲付款行金额 = 原付款金额取负，镜像行必须复制原单事实",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "Payment", "payment_date_l1", "reverse_single_payment", 1, "设计如此-待拍板",
        "红冲付款行日期未显式给定时取原付款日期",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "Payment", "withholding_tax_amount_l1", "reverse_single_payment", 1, "设计如此-待拍板",
        "红冲付款行代扣税额 = 原付款代扣税额取负",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "VATDeclaration", "total_revenue_l1", "handle", 1, "真问题-待修",
        "申报表销售额取引擎计算结果 vat_result.total_revenue_l1，不是申报录入值",
        "待 bigboss 定口径：申报口径固化属引擎计算，考虑改层级或显式登记为设计例外"),
    KnownDerivation(
        "SurchargeDeclaration", "vat_payable_l1", "handle", 2, "设计如此-待拍板",
        "附加税计税依据取增值税申报的应纳/实缴税额，列注释已写明该来源",
        "待 bigboss 拍板：登记为设计例外（列注释已声明）"),
    KnownDerivation(
        "PurchaseInvoiceDiscrepancy", "invoice_total_l1",
        "_register_purchase_invoice_discrepancy", 1, "真问题-待修",
        "登记时固化发票价税合计快照，值来自发票列",
        "待 bigboss 定口径：快照列是否应改层级"),
    KnownDerivation(
        "PurchaseInvoiceDiscrepancy", "purchase_total_l1",
        "_register_purchase_invoice_discrepancy", 1, "真问题-待修",
        "登记时固化采购单价税合计快照，值来自采购单列",
        "待 bigboss 定口径：快照列是否应改层级"),
    KnownDerivation(
        "PurchaseInvoiceDiscrepancy", "difference_l1",
        "_register_purchase_invoice_discrepancy", 1, "真问题-待修",
        "差额 = 发票合计 − 采购合计，是计算值；列元数据 info['source'] 已写 engine",
        "待 bigboss 定口径：与前两条同批处理"),
    KnownDerivation(
        "BankReconciliation", "statement_balance_l1", "run_matching", 1, "设计如此-待拍板",
        "调节表起点取对账单期末余额 closing_balance_l1，列注释已写明该来源",
        "待 bigboss 拍板：登记为设计例外（列注释已声明）"),
    KnownDerivation(
        "StockMove", "quantity_l1", "reverse", 1, "设计如此-待拍板",
        "冲销流水数量 = 入参数量 × 原流水方向符号，符号取自原流水 quantity_l1",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "ExpensePaymentAllocation", "amount_l1", "mirror_reversal_allocations", 1,
        "设计如此-待拍板",
        "冲红付款时按原分摊行镜像负数行，费用累计已付随之回落",
        "待 bigboss 拍板：登记为设计例外（红冲镜像）"),
    KnownDerivation(
        "PersonalAdvance", "amount_l1", "create_linked_expense_advance", 1, "设计如此-待拍板",
        "关联垫付明细金额取费用金额（同一事实在关联记录上的复制）",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvance", "advance_date_l1", "create_linked_expense_advance", 1,
        "设计如此-待拍板",
        "关联垫付明细日期取费用发生日期",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvance", "amount_l1", "create_linked_advance", 1, "设计如此-待拍板",
        "关联垫付明细金额取付款单金额",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvance", "advance_date_l1", "create_linked_advance", 1, "设计如此-待拍板",
        "关联垫付明细日期取付款日期",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvance", "amount_l1", "create_linked_purchase_advance", 1, "设计如此-待拍板",
        "关联垫付明细金额取采购单价税合计",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
    KnownDerivation(
        "PersonalAdvance", "advance_date_l1", "create_linked_asset_advance", 1,
        "设计如此-待拍板",
        "关联垫付明细日期取固定资产开始使用日期",
        "待 bigboss 拍板：登记为设计例外，或改成显式录入"),
)


# ═══════════════════════════════════════════════════════════════
# 全仓扫描
# ═══════════════════════════════════════════════════════════════
class Test全仓L1写入来源:
    def test_命中集合与登记逐条一致(self, metadata):
        """实际命中必须正好是登记的那几条：少报=判据瞎了，多报=新推导或登记过期。"""
        hits = scan_repo(metadata)
        actual = {}
        for site in hits:
            actual[site.key] = actual.get(site.key, 0) + 1
        registered = {entry.key: entry.sites for entry in KNOWN_L1_DERIVATIONS}

        missing = sorted(set(registered) - set(actual))
        extra = sorted(set(actual) - set(registered))
        assert not missing, f"登记了却没扫到（判据看不见了）: {missing}"
        assert not extra, "扫到未登记的 L1 推导:\n" + "\n".join(
            f"  {site.path}:{site.lineno} {site.model}.{site.field} <- {site.writer}() "
            f"[{site.kind}] {site.rhs} 读 {site.reads}"
            for site in hits if site.key in set(extra))
        drifted = {key: (actual[key], registered[key]) for key in actual
                   if key in registered and actual[key] != registered[key]}
        assert not drifted, f"同一字段的写入点数变了（实际, 登记）: {drifted}"

    def test_登记条目逐条写了分类理由与跟进(self):
        """登记不是整文件豁免：每条都要点名模型.字段 + 写入函数，并写清为什么留着。"""
        for entry in KNOWN_L1_DERIVATIONS:
            assert entry.model and entry.field.endswith("_l1") and entry.writer, entry
            assert entry.category, f"{entry.key} 没写分类"
            assert len(entry.reason) >= 10, f"{entry.key} 的理由太短，读者无从判断"
            assert entry.follow_up, f"{entry.key} 没写跟进（修还是登记为设计例外）"

    def test_登记条目在源码里真实存在(self, metadata):
        """登记不能指向已删除的字段或函数：键必须在扫描结果或源码里查得到。"""
        declared = set()
        for _rel, text in _iter_sources(REPO_ROOT):
            if "@writes" not in text:
                continue
            for func in ast.walk(ast.parse(text)):
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    declared.update(_declared_l1_writes(func))
        for entry in KNOWN_L1_DERIVATIONS:
            assert (entry.model, entry.field) in declared, f"登记指向不存在的声明: {entry.key}"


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
    )

    def test_未知对象的非层级列名不算列读(self, metadata):
        """判不出类别的对象（无注解参数）只认带层级后缀的列名，命令入参不带后缀。"""
        assert not scan_sources([("probe.py", self._UNKNOWN_BASE_SOURCE)], metadata)

    def test_摘掉未知对象收窄后同形状必须报出(self, metadata, monkeypatch):
        """反证：让未知对象也认全部列名，上面那条必须转红。"""
        monkeypatch.setattr(_FunctionAnalyzer, "_counts_as_column_read",
                            lambda self, kind, attr: attr in self.meta.columns)
        hits = scan_sources([("probe.py", self._UNKNOWN_BASE_SOURCE)], metadata)
        assert hits, "关掉收窄后仍然不报，这条收窄是空转"

    def test_未知对象读带层级后缀的列名仍然报出(self, metadata):
        """层级后缀列名在未知对象上照报，否则关联单据复制金额会漏。"""
        source = (
            "from lineage import writes\n"
            "from models import Expense, PersonalAdvance\n"
            "\n"
            "@writes(PersonalAdvance.amount_l1)\n"
            "def create_linked_expense_advance(db, account_id: int, expense):\n"
            "    advance = PersonalAdvance(amount_l1=expense.amount_l1)\n"
        )
        hits = scan_sources([("probe.py", source)], metadata)
        assert len(hits) == 1 and hits[0].reads == (("expense", "amount_l1"),), hits

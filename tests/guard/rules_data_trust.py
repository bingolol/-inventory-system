"""数据可信度冻结清单（#244）：只能变短的欠账登记（ratchet，BoardPandas 四条规则）。

两层结构（基线文件 tests/guard/baseline_data_trust.json）：
- 计数层 ``counts``：``{"规则ID": {"count": N, "note": "..."}}``——每条规则一个存量
  上限，只拦增长；G-44/G-45/G-46 三键对应声明层默认值三层（ORM 列 / 创建型 schema /
  命令 dataclass）。存量真实减少时由改动方在同一提交里下调计数，降到 0 后删该键。
- 条目层 ``items``：``[{file, line, rule, reason, doc_ref, expires}]``——要逐条烧掉的
  欠账（G-47 金额缺值取 0、G-48 G-40 特许位欠账），reason/doc_ref/expires 必填，
  缺字段判据直接红（防「安静地加条目」）。

ratchet 四条规则（对 §3.2 伪码的映射，limit=0）：
- 计数层：n > baseline → 红 "grew from X to Y"；n == 0 → 提示删基线条目；
  0 < n < baseline → 提示 "shrank; lower its baseline entry"；
  规则不在基线而 n > 0 → 红 "do NOT add it to the baseline"（新欠账不得入册）。
- 条目层：不在册违规 → 红 "not in baseline"；在册违规消失 → 红「删除该条目」；
  条目缺必填字段/多出未知字段 → 红。

条目匹配粒度是 (rule, file) 内按条数对齐（与 allowlist 的 max_count 同款，行号
漂移免疫）；条目里的 line 是给人看的定位，不参与匹配。在册违规消失判红而不是
只提示：基线只能变短，允许只提示会留下空壳条目供新违规藏身（allowlist 对过期
条目同此口径）。

棘轮失效方式（https://tim-schipper.nl/en/blog/quality-ratchets-for-ai-code ，纪律）：
1. 为消红重新生成/扩充基线是最致命失效——基线只能变短，唯一合法的下调是欠账
   真实被烧（计数层随存量真实减少下调、条目层违规消失后删条目）。
2. 代理（AI）编辑基线文件消红同罪。基线文件当前未设文件系统只读位（残余风险
   「代理可写」），由评审纪律补位：基线 diff 验收时逐条核对。

规则编号续接护栏家族（G-44~G-48）；故意不注册进 rules.py 的
PYTHON_DETECTORS/SCOPED_RULES——那套注册接入 scan_repo 与 pre-commit 暂存扫描，
是零容忍语义；本模块的违规是「预期在册存量」，只对全仓计数 + 基线比对有意义，
暂存扫描看不到全仓，接进去只会让任何 models.py 改动红一片。快速入口是
test_guard_data_trust.py（pytest 收集，quick 层）。
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from tests.guard import rules

BASELINE_RELPATH = "tests/guard/baseline_data_trust.json"

COUNT_RULES = ("G-44", "G-45", "G-46")
ITEM_RULES = ("G-47", "G-48")

_ITEM_FIELDS = frozenset({"file", "line", "rule", "reason", "doc_ref", "expires"})
_COUNT_FIELDS = frozenset({"count", "note"})

# 计数层扫描口径按「声明层默认值」三层的形状定义（ORM 列 / 创建型 schema / 命令
# dataclass），判据与计数必须出自同一份定义：口径漂移会让基线的数字失去复算依据。
_ORM_MODEL_FILE = re.compile(r"^backend/models[^/]*\.py$")
_SCHEMA_DIR_PREFIX = "backend/schemas/"
_DATACLASS_EXCLUDED_PREFIXES = ("backend/migrations/", "backend/scripts/", "backend/ARCHIVE/")
_ORM_EMPTY_DEFAULTS = frozenset({"None", "datetime.now", "''", '""'})
_SCHEMA_EMPTY_DEFAULTS = frozenset({"None", "''", '""'})
# G-45 位置默认的显式缺口登记：登记的是「确属猜值、但按别的票收口」的位置。
# 每条必须在源文件里查得回同名字段的位置默认（g45_unresolvable_gaps 校验），
# 查不回即红——否则它会退化成第二张 allowlist。
# (相对路径, 字段名) -> (reason, doc_ref, expires)
_G45_POSITION_DEFAULT_GAPS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("backend/schemas/finance.py", "counter_account_code"): (
        "属 #251 范围：该字段的默认值 ACCOUNTS_PAYABLE（2202）是替调用方猜「对方科目」，"
        "改必填会打挂现有调用面，按 §2.9 待 #251 收口",
        "docs/架构/单一真相源原则.md §2.9",
        "2026-12-31",
    ),
}
_DATACLASS_EMPTY_DEFAULTS = frozenset({"None", "''", '""', "0", "0.0", "False", "[]", "{}"})
# 条目层 G-47 的扫描口径：写入链路内 `_lN or 0/Decimal(...)` 形态，按 A/B 类定性
# 逐条登记进基线 items（A 类 NULL 会计上就是 0、B 类 NULL 是「不知道」）。
_G47_WRITE_PREFIXES = (
    "backend/engine_", "backend/commands/", "backend/crud/", "backend/services/",
    "mcp_server/tools.py",
)
_EXPIRES_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_DOCS_ANCHOR_SPLIT = re.compile(r"\s")


class FreezeBaselineError(ValueError):
    """基线文件结构非法（缺必填字段、未知字段、类型错、指向不存在的文件等）。

    这是「防安静地加条目」闸：条目缺 reason/doc_ref/expires、G-47 条目 reason
    不带 A/B 定性，一律在这里红。
    """


@dataclass(frozen=True)
class CountEntry:
    count: int
    note: str


@dataclass(frozen=True)
class ItemEntry:
    file: str
    line: int
    rule: str
    reason: str
    doc_ref: str
    expires: str


@dataclass(frozen=True)
class FreezeBaseline:
    counts: dict[str, CountEntry]
    items: tuple[ItemEntry, ...]


@dataclass(frozen=True)
class RatchetResult:
    failures: list[str]
    warnings: list[str]
    notes: tuple[str, ...] = ()


def _require(condition: bool, problems: list[str], message: str) -> None:
    if not condition:
        problems.append(message)


def load_baseline(repo_root: Path) -> FreezeBaseline:
    """读并校验基线文件；结构非法抛 FreezeBaselineError（全部问题一次列全）。"""
    path = repo_root / BASELINE_RELPATH
    problems: list[str] = []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise FreezeBaselineError(f"基线文件读不了/非法 JSON：{path}（{error}）") from error
    if not isinstance(raw, dict):
        raise FreezeBaselineError("基线文件顶层必须是对象 {counts, items}")
    allowed_top = {"counts", "items", "_meta"}
    _require(allowed_top.issuperset(raw), problems,
             f"顶层出现未知键：{sorted(set(raw) - allowed_top)}（允许 counts/items/_meta）")
    _require("counts" in raw and "items" in raw, problems, "顶层缺 counts 或 items")

    counts: dict[str, CountEntry] = {}
    raw_counts = raw.get("counts", {})
    _require(isinstance(raw_counts, dict), problems, "counts 必须是对象")
    if isinstance(raw_counts, dict):
        for key, value in raw_counts.items():
            _require(key in COUNT_RULES, problems,
                     f"counts[{key!r}] 不是计数层规则（允许 {list(COUNT_RULES)}）")
            if key not in COUNT_RULES:
                continue
            _require(isinstance(value, dict) and _COUNT_FIELDS.issuperset(value)
                     and _COUNT_FIELDS <= set(value),
                     problems, f"counts[{key}] 的字段必须是 {{count, note}}，实为 {sorted(value)}")
            if not (isinstance(value, dict) and _COUNT_FIELDS <= set(value)):
                continue
            number = value["count"]
            _require(isinstance(number, int) and not isinstance(number, bool) and number >= 0,
                     problems, f"counts[{key}].count 必须是 ≥0 的整数，实为 {number!r}")
            _require(isinstance(value["note"], str) and value["note"].strip(),
                     problems, f"counts[{key}].note 必须是非空说明（计数为什么在册）")
            if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                counts[key] = CountEntry(count=number, note=value["note"])

    items: list[ItemEntry] = []
    raw_items = raw.get("items", [])
    _require(isinstance(raw_items, list), problems, "items 必须是数组")
    if isinstance(raw_items, list):
        for index, entry in enumerate(raw_items):
            prefix = f"items[{index}]"
            _require(isinstance(entry, dict) and _ITEM_FIELDS.issuperset(entry)
                     and _ITEM_FIELDS <= set(entry),
                     problems,
                     f"{prefix} 字段必须恰为 {sorted(_ITEM_FIELDS)}（缺=安静加条目，多=拼错字段名），"
                     f"实为 {sorted(entry) if isinstance(entry, dict) else entry!r}")
            if not (isinstance(entry, dict) and _ITEM_FIELDS <= set(entry)
                    and _ITEM_FIELDS.issuperset(entry)):
                continue
            file, line = entry["file"], entry["line"]
            rule, reason = entry["rule"], entry["reason"]
            doc_ref, expires = entry["doc_ref"], entry["expires"]
            _require(isinstance(file, str) and file.strip()
                     and "\\" not in file and not file.startswith("/")
                     and ".." not in Path(file).parts,
                     problems, f"{prefix}.file 必须是相对仓库根的 POSIX 路径，实为 {file!r}")
            if isinstance(file, str) and file.strip() and "\\" not in file \
                    and not file.startswith("/") and ".." not in Path(file).parts \
                    and not (repo_root / file).is_file():
                problems.append(f"{prefix}.file 指向不存在的文件：{file}（欠账位置已不在，删条目）")
            _require(isinstance(line, int) and not isinstance(line, bool) and line >= 1,
                     problems, f"{prefix}.line 必须是 ≥1 的整数，实为 {line!r}")
            _require(rule in ITEM_RULES, problems,
                     f"{prefix}.rule {rule!r} 不是条目层规则（允许 {list(ITEM_RULES)}）")
            _require(isinstance(reason, str) and reason.strip(),
                     problems, f"{prefix}.reason 必填且非空（为什么欠着）")
            if rule == "G-47" and isinstance(reason, str):
                _require("A 类" in reason or "B 类" in reason,
                         problems, f"{prefix}.reason 必须写明 A 类/B 类定性（金额缺值当 0 的语义分档）")
            _require(isinstance(doc_ref, str) and doc_ref.strip(),
                     problems, f"{prefix}.doc_ref 必填且非空（指向权威文档小节）")
            if isinstance(doc_ref, str) and doc_ref.strip():
                doc_file = _DOCS_ANCHOR_SPLIT.split(doc_ref.strip(), maxsplit=1)[0]
                if not (repo_root / doc_file).is_file():
                    problems.append(f"{prefix}.doc_ref 指向不存在的文档：{doc_file}")
            _require(isinstance(expires, str) and _EXPIRES_SHAPE.match(expires or "")
                     and _parse_expires(expires) is not None,
                     problems, f"{prefix}.expires 必须是 ISO 日期 YYYY-MM-DD，实为 {expires!r}")
            items.append(ItemEntry(file=file, line=line, rule=rule, reason=reason,
                                   doc_ref=doc_ref, expires=expires))
    if problems:
        raise FreezeBaselineError(
            "基线文件校验失败（防「安静地加条目」，逐条修掉再跑）：\n"
            + "\n".join(f"- {p}" for p in problems))
    return FreezeBaseline(counts=counts, items=tuple(items))


def _parse_expires(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


# ---------- 检测器（签名与 rules.PYTHON_DETECTORS 一致：rel, tree） ----------


def _detect_g44_orm(rel: str, tree: ast.Module):
    """G-44 计数层：ORM 列的非空默认值（backend/models*.py 的 Column(default=...)）。"""
    if not _ORM_MODEL_FILE.match(rel):
        return
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", None) == "Column"):
            continue
        keywords = {kw.arg: kw.value for kw in node.value.keywords if kw.arg}
        if "default" not in keywords:
            continue
        rendered = ast.unparse(keywords["default"])
        if rendered in _ORM_EMPTY_DEFAULTS:
            continue
        name = node.targets[0].id if isinstance(node.targets[0], ast.Name) else "?"
        nullable = keywords.get("nullable")
        yield rules.Violation(
            "G-44", rel, node.lineno,
            f"ORM 列 {name} 声明了默认值 {rendered}（nullable={ast.unparse(nullable) if nullable else '默认可空'}）"
            "——声明层猜值入口，缺值应在入口显式传或抛 TRUTH_SOURCE_FIELD_MISSING"
        )


def _g45_is_empty_default(node: ast.AST) -> bool:
    """默认值是否属「空着」或「必填」——这两类不是猜值。

    `Ellipsis` 是 pydantic 的「必填」（不是默认值）；`None`/`""`/`''` 是「保持为空」
    （§4 兜底分支允许的形态）。业务常量、属性访问、数字字面量顶替缺值才是猜值。
    """
    if isinstance(node, ast.Constant):
        if node.value is Ellipsis or node.value is None:
            return True
        if isinstance(node.value, str) and node.value == "":
            return True
    return ast.unparse(node) in _SCHEMA_EMPTY_DEFAULTS


def _detect_g45_schema(rel: str, tree: ast.Module):
    """G-45 计数层：创建型 schema 字段的非空默认值（两种形状都计）。

    形状一：裸赋值 `x: str = "company"`；
    形状二：`Field(...)` 的默认值，**关键字与位置两种写法同等对待**——
    pydantic 里 `Field(<首参>, ...)` 的首个位置参数就是 default，只认 `default=` 会让
    位置形态整体逃过判据（`Field(ACCOUNTS_PAYABLE, ...)` 即此形状）。

    **类名集边界（显式口径，不是隐含过滤）**：只计 `*Create`/`*Base` 结尾的创建型 schema。
    类名集外的非空默认整段不进本计数——出参/报表响应类（`*Out`/`*Response`）的 `Decimal("0")`
    归 #267/#245 的读侧折 0；`*Update` 类在 PATCH 语义下是「沿用原值」，属 §2.9 豁免；
    政策常量作默认归 #250/#246。扩类名集须同轮烧掉该档存量，另开票。

    **PrivateAttr 不是输入面**：`PrivateAttr(default=...)` 声明的是 pydantic 私有属性，
    不在模型字段集里，调用方无论传什么都不会落成该字段的默认值——缺值静默落猜值这条
    风险对私有属性不成立。它只在类内由 validator 覆写，形态上以 `_` 开头。
    注意豁免只认 `PrivateAttr` 调用本身：普通字段写成 `_x: str = "公司"` 仍按裸赋值计。
    """
    if not rel.startswith(_SCHEMA_DIR_PREFIX):
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if not (node.name.endswith("Create") or node.name.endswith("Base")):
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                continue
            if not isinstance(stmt.target, ast.Name):
                continue
            if (isinstance(stmt.value, ast.Call)
                    and getattr(stmt.value.func, "id", None) == "PrivateAttr"):
                continue
            rendered = ast.unparse(stmt.value)
            if isinstance(stmt.value, ast.Call) and getattr(stmt.value.func, "id", None) == "Field":
                keywords = {kw.arg: kw.value for kw in stmt.value.keywords if kw.arg}
                if "default" in keywords:
                    default_node = keywords["default"]
                elif stmt.value.args:
                    default_node = stmt.value.args[0]
                else:
                    continue
                if _g45_is_empty_default(default_node):
                    continue
                rendered = ast.unparse(default_node)
            elif rendered in _SCHEMA_EMPTY_DEFAULTS:
                continue
            field_name = stmt.target.id
            if (rel, field_name) in _G45_POSITION_DEFAULT_GAPS:
                continue
            yield rules.Violation(
                "G-45", rel, stmt.lineno,
                f"创建型 schema {node.name}.{field_name} 声明了默认值 {rendered}"
                "——入口缺值会静默落猜值，应在第一跳报错"
            )


def g45_unresolvable_gaps(repo_root: Path) -> list[str]:
    """登记项必须查得回原表：源文件里得真找得到该字段的「位置默认」Field 调用。"""
    problems: list[str] = []
    for (rel, field_name), (reason, doc_ref, expires) in sorted(_G45_POSITION_DEFAULT_GAPS.items()):
        if not reason.strip() or not doc_ref.strip() or not expires.strip():
            problems.append(f"[G-45] 缺口登记 {rel}:{field_name} 的 reason/doc_ref/expires 必须齐全")
            continue
        path = repo_root / rel
        if not path.is_file():
            problems.append(f"[G-45] 缺口登记指向不存在的文件：{rel}")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError) as error:
            problems.append(f"[G-45] 缺口登记 {rel} 解析失败：{error}")
            continue
        still_there = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.AnnAssign) or node.value is None:
                continue
            if not isinstance(node.target, ast.Name) or node.target.id != field_name:
                continue
            if not (isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "id", None) == "Field"):
                continue
            keywords = {kw.arg: kw.value for kw in node.value.keywords if kw.arg}
            if "default" in keywords:
                default_node = keywords["default"]
            elif node.value.args:
                default_node = node.value.args[0]
            else:
                continue
            # 只有「真猜值」才算登记还活着：改成必填（Ellipsis）或空着（None/空串）即视为已收口
            if not _g45_is_empty_default(default_node):
                still_there = True
                break
        if not still_there:
            problems.append(
                f"[G-45] 缺口登记 {rel}:{field_name} 在源文件里已查不到该字段的位置默认；删除该登记")
    return problems


_FIELD_EMPTY_FACTORIES = frozenset({"dict", "list", "set", "str", "tuple"})


def _is_field_empty_default(node: ast.AST) -> bool:
    """field(default=空值) 或 field(default_factory=空容器) 是否属于空默认。"""
    if not isinstance(node, ast.Call):
        return False
    if getattr(node.func, "id", None) != "field":
        return False
    for kw in node.keywords:
        if kw.arg == "default":
            return ast.unparse(kw.value) in _DATACLASS_EMPTY_DEFAULTS
        if kw.arg == "default_factory":
            factory = kw.value
            name = getattr(factory, "id", None) or getattr(factory, "attr", None)
            return name in _FIELD_EMPTY_FACTORIES
    return False


def _detect_g46_dataclass(rel: str, tree: ast.Module):
    """G-46 计数层：命令 dataclass 字段的非空默认值。"""
    if rel.startswith(_DATACLASS_EXCLUDED_PREFIXES):
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if not any(getattr(deco, "id", None) == "dataclass" for deco in node.decorator_list):
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                continue
            if not isinstance(stmt.target, ast.Name):
                continue
            # ClassVar 标注的赋值不是 dataclass 字段（dataclass 明确排除），不构成
            # 「构造缺值静默顶替」——business_date_field 这类声明标记就长这样。
            if "ClassVar" in ast.unparse(stmt.annotation):
                continue
            rendered = ast.unparse(stmt.value)
            if rendered in _DATACLASS_EMPTY_DEFAULTS:
                continue
            # field(default=<空值>) / field(default_factory=<空容器或时间>) 与
            # 字面量空默认是同一件事：命令缺值时的语义仍是「未提供」，不是顶替。
            # 只放行这些具名空值，其他 default 仍按违规报。
            if _is_field_empty_default(stmt.value):
                continue
            yield rules.Violation(
                "G-46", rel, stmt.lineno,
                f"命令 dataclass {node.name}.{stmt.target.id} 声明了默认值 {rendered}"
                "——命令构造缺值静默顶替，应必填并在入口报错"
            )


def _detect_g47_or_zero(rel: str, tree: ast.Module):
    """G-47 条目层：金额真相源字段缺值取 0（`_lN or 0/Decimal(...)`，写链路内）。

    0 是金额值不是空值；A 类（NULL 会计上就是 0）待改 zero_if_absent 显式登记，
    B 类（NULL 是不知道）待改抛 TRUTH_SOURCE_FIELD_MISSING。逐条欠账在基线
    items 里，reason 带 A/B 定性。
    """
    if not rel.startswith(_G47_WRITE_PREFIXES):
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.BoolOp) or not isinstance(node.op, ast.Or):
            continue
        for left, right in zip(node.values, node.values[1:]):
            if not isinstance(left, ast.Attribute) \
                    or not rules._G40_TRUTH_SUFFIX.search(left.attr or ""):
                continue
            is_zero = (isinstance(right, ast.Constant) and right.value in (0, 0.0)) or \
                      (isinstance(right, ast.Call) and getattr(right.func, "id", None) == "Decimal")
            if not is_zero:
                continue
            yield rules.Violation(
                "G-47", rel, node.lineno,
                f"金额真相源 {ast.unparse(left)} 缺值取 {ast.unparse(right)}——0 是金额值不是空值；"
                "A 类改 zero_if_absent() 显式登记、B 类改抛 "
                "BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING)（冻结清单条目层在册）",
            )


def _detect_g48_sanction_view(rel: str, tree: ast.Module):
    """G-48 条目层：G-40 特许位上的欠账（§2.9「业务默认值特许位」13 处）。

    复用 G-40 同一判据、以「无豁免视角」（sanctions=空集）扫描：特许位对 G-40
    不红，但对 G-48 在册计数——豁免表是欠账登记，不是真特许（§2.9）。
    """
    for violation in rules._detect_g40(rel, tree, sanctions=frozenset()):
        yield replace(violation, rule="G-48")


DATA_TRUST_DETECTORS = {
    "G-44": _detect_g44_orm,
    "G-45": _detect_g45_schema,
    "G-46": _detect_g46_dataclass,
    "G-47": _detect_g47_or_zero,
    "G-48": _detect_g48_sanction_view,
}


def scan_freeze_source(rel: str, source: str, rule_ids) -> list[rules.Violation]:
    """对单文件源码跑指定冻结清单规则（供合成样例测试用）。"""
    tree = ast.parse(source)
    problems: list[rules.Violation] = []
    for rule_id in rule_ids:
        problems.extend(DATA_TRUST_DETECTORS[rule_id](rel, tree))
    return problems


def scan_count_violations(repo_root: Path) -> dict[str, list[rules.Violation]]:
    """全仓扫计数层三条规则；扫描口径与 measure_declaration_layer.py 一致。"""
    result: dict[str, list[rules.Violation]] = {rule_id: [] for rule_id in COUNT_RULES}
    backend = repo_root / "backend"

    for path in sorted(backend.glob("models*.py")):
        rel = path.relative_to(repo_root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        result["G-44"].extend(_detect_g44_orm(rel, tree))

    schemas = backend / "schemas"
    if schemas.is_dir():
        for path in sorted(schemas.rglob("*.py")):
            rel = path.relative_to(repo_root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError, OSError):
                continue
            result["G-45"].extend(_detect_g45_schema(rel, tree))

    for path in sorted(backend.rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if "__pycache__" in rel or rel.startswith(_DATACLASS_EXCLUDED_PREFIXES):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        result["G-46"].extend(_detect_g46_dataclass(rel, tree))
    return result


def scan_item_violations(repo_root: Path) -> dict[str, list[rules.Violation]]:
    """全仓扫条目层两条规则；范围与 G-40 的 python_no_fallback 一致。"""
    result: dict[str, list[rules.Violation]] = {rule_id: [] for rule_id in ITEM_RULES}
    for rel, source in rules.iter_scope_files(repo_root, rules.SCOPES["python_no_fallback"]):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        result["G-47"].extend(_detect_g47_or_zero(rel, tree))
        result["G-48"].extend(_detect_g48_sanction_view(rel, tree))
    return result


def _match_items(entries: list[ItemEntry], violations: list[rules.Violation]):
    """(rule, file) 内按条数对齐，返回 (未在册违规, 空壳条目)。"""
    violations_by_file: dict[str, list[rules.Violation]] = {}
    entries_by_file: dict[str, list[ItemEntry]] = {}
    for violation in violations:
        violations_by_file.setdefault(violation.path, []).append(violation)
    for entry in entries:
        entries_by_file.setdefault(entry.file, []).append(entry)
    unmatched: list[rules.Violation] = []
    stale: list[ItemEntry] = []
    for file in sorted(set(violations_by_file) | set(entries_by_file)):
        found = sorted(violations_by_file.get(file, []), key=lambda v: v.line)
        registered = entries_by_file.get(file, [])
        if len(found) > len(registered):
            unmatched.extend(found[len(registered):])
        elif len(registered) > len(found):
            stale.extend(registered[len(found):])
    return unmatched, stale


def run_ratchet(repo_root: Path, baseline: FreezeBaseline | None = None,
                violations: dict[str, list[rules.Violation]] | None = None) -> RatchetResult:
    """冻结清单棘轮：返回 (红灯, 提示, 进度摘要)。

    baseline/violations 可注入（单测用）；缺省时读基线文件并全仓扫描。
    """
    try:
        resolved = baseline if baseline is not None else load_baseline(repo_root)
    except FreezeBaselineError as error:
        return RatchetResult(failures=[str(error)], warnings=[], notes=[])
    if violations is None:
        violations = {**scan_count_violations(repo_root), **scan_item_violations(repo_root)}

    failures: list[str] = []
    warnings: list[str] = []
    notes: list[str] = []

    for rule_id in COUNT_RULES:
        found = len(violations.get(rule_id, []))
        entry = resolved.counts.get(rule_id)
        if entry is None:
            if found > 0:
                failures.append(
                    f"[{rule_id}] {found} 处存量违规超过 0 上限；请修复"
                    "（do NOT add it to the baseline——新欠账不得入册）")
            continue
        if found > entry.count:
            failures.append(
                f"[{rule_id}] 计数层存量 grew from {entry.count} to {found}；"
                "拆掉而不是长出来——不许为消红上调基线（棘轮失效方式 1）")
        elif found == 0:
            warnings.append(f"[{rule_id}] 计数层存量已清零；删除基线 counts 条目")
        elif found < entry.count:
            warnings.append(
                f"[{rule_id}] 计数层存量 shrank from {entry.count} to {found}；"
                f"把基线降到 {found}（每删一批减一次计数）")
        notes.append(f"[{rule_id}] 计数层：基线 {entry.count}，实测 {found}")

    today = date.today()
    for rule_id in ITEM_RULES:
        found = violations.get(rule_id, [])
        registered = [item for item in resolved.items if item.rule == rule_id]
        unmatched, stale = _match_items(registered, found)
        for violation in unmatched:
            failures.append(
                f"[{rule_id}] {violation.path}:{violation.line} {violation.message}"
                " —— not in baseline（不在冻结清单）；请修复，不要加条目（基线只能变短）")
        for item in stale:
            failures.append(
                f"[{rule_id}] 条目 {item.file}:{item.line} 在册的违规已消失；删除该条目"
                "——基线只能变短，修掉一条必须减一条")
        for item in registered:
            expires = _parse_expires(item.expires)
            if expires is not None and expires < today:
                failures.append(
                    f"[{rule_id}] 条目 {item.file}:{item.line} 已于 {item.expires} 到期；"
                    "烧掉欠账或按流程续期——到期的豁免不许继续当豁免用")
        notes.append(
            f"[{rule_id}] 条目层：在册 {len(registered)}，实测命中 {len(found)}，"
            f"未在册 {len(unmatched)}，空壳 {len(stale)}")

    return RatchetResult(failures=failures, warnings=warnings, notes=tuple(notes))

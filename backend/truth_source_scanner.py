"""Truth Source 静态扫描 + 装饰器注册表校验 + DSL 规则校验

判据本体在 backend/lineage/registry.py；本模块是「跑一遍所有判据」的入口。

放在后端包而不是 tests/ 下，是因为 backend/main.py 的启动硬约束要用它：桌面版
（PyInstaller）的 datas 只收 backend 子目录，tests/ 不进产物——扫描器留在
tests/invariants/ 时，打包版加载它必然失败，而失败发生在 launcher 的后台线程里，
表现只是端口起不来等到超时，用户看不到任何原因（#204）。

三层校验：
1. 装饰器注册表校验（registry-based）：
   从 backend/lineage 注册表读取 @writes/@reads/@derives 声明，
   校验层级单调、writer 唯一、禁止 L4 当下游计算输入（出口层的展示读取除外，#228）、
   禁止回写/分叉/跳层，
   以及列元数据/注释的层级真相是否只剩一份（TS06/TS07）。
   这是主校验路径，基于声明式元数据。

2. DSL 规则校验（rules-based）：
   从 backend/rules 读取 15 条会计准则规则定义(AS-01~AS-15)，
   与装饰器注册表交叉校验，确保代码实现符合会计业务指导。
   覆盖 AS-08(层级单调)/AS-09(Writer 唯一)/AS-10(L4 报表禁读)/AS-14(服务产品)。
   AS-08 与 AS-10 都按 lineage.SCOPES 的作域分层：出口层的 L4 展示读取放行（#228）。

3. 正则静态扫描（legacy regex-based）：
   扫描 backend/commands/ 和 backend/engine_*.py，
   检测代码中残留的 "Truth Source Bypass" 反模式（无装饰器声明的违规）。
   作为兜底，捕获装饰器未覆盖的角落。

运行：python backend/truth_source_scanner.py
退出码：0 通过，1 发现违规
自动门禁：pytest tests/invariants/test_truth_source_gate.py（quick 层）
          scripts/pre_commit_check.py（暂存区链路）
          backend/main.py 启动硬约束
绿灯边界：注册表/DSL 两层判的是**装饰器声明表**，未声明的读取看不见；
          「0 违规」不等于「报表层没绕过引擎」，落差清单见
          tests/invariants/test_truth_source_gate.py 模块文档串。
"""
import argparse
import ast
import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger("truth_source")

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
SCAN_DIRS = [
    BACKEND_DIR / "commands",
    BACKEND_DIR,  # engine_*.py 在根目录
]
SCAN_GLOB = "*.py"


# ═══════════════════════════════════════════════════════════════
# Layer 1: 装饰器注册表校验
# ═══════════════════════════════════════════════════════════════
def _ensure_path() -> None:
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))


def _violation(rule_id: str, rule_name: str, message: str, fix_hint: str,
               severity: str = "ERROR", field: str | None = None) -> dict:
    """注册表层判据的统一形状（没有源码位置，只有字段与规则名）。"""
    return {
        "file": "(lineage_registry)", "line": 0, "code": "",
        "rule_id": rule_id, "rule_name": rule_name, "severity": severity,
        "message": message, "fix_hint": fix_hint, "field": field,
    }


def load_status() -> dict:
    """加载全部血缘声明并回报加载结果，供 scan_registry() 与门禁共用一份口径。

    返回 {"violations": [...]}：
    - 声明模块（backend 侧）导入失败 = ERROR：它的声明整批缺席，门禁会因此看漏；
    - mcp_server 侧失败 = WARNING：桌面打包产物不收 mcp_server，属已知边界，
      MCP 声明的特许位置由护栏 G-38 的 AST 派生（直接读源码）保证。
    - LineageDeclarationError 不在这里吞：声明写错就该让调用栈炸出来。
    """
    _ensure_path()
    from lineage import load_declarations

    violations = []
    try:
        failures = load_declarations()
    except Exception as error:  # noqa: BLE001 - 加载器本身炸了必须作为违规报出
        from lineage import LineageDeclarationError
        if isinstance(error, LineageDeclarationError):
            raise
        violations.append(_violation(
            "TS00", "declaration_load_broken",
            f"血缘声明加载器无法运行: {type(error).__name__}: {error}",
            "看 traceback 修导入；注册表空=门禁没上膛，不能当通过"))
        return {"violations": violations}

    for item in failures:
        module_name = item.split(":", 1)[0].strip()
        if module_name.startswith("mcp_server"):
            violations.append(_violation(
                "TS09", "declaration_module_unavailable",
                f"声明模块未加载: {item}",
                "mcp_server 不在打包产物内属已知边界；开发环境要能导入该模块",
                severity="WARNING"))
        else:
            violations.append(_violation(
                "TS00", "declaration_module_broken",
                f"声明模块导入失败，其装饰器声明整批对门禁不可见: {item}",
                f"修好 {module_name} 的导入错误；不要把它从 lineage 的清单里删掉来消红"))
    return {"violations": violations}


def scan_registry() -> list:
    """从装饰器注册表校验数据链不变量，返回违规列表

    违规 dict 字段与 scan_file() 一致：{file, line, code, rule_id, rule_name, severity, message, fix_hint}
    """
    _ensure_path()
    from lineage import validate_invariants

    violations = list(load_status()["violations"])

    for v in validate_invariants():
        # 映射 LineageViolation → 统一违规 dict
        violations.append({
            "file": "(lineage_registry)",
            "line": 0,
            "code": "",
            "rule_id": v.code,
            "rule_name": v.rule,
            "severity": v.severity,
            "message": v.message,
            "fix_hint": _fix_hint_for(v.code, v.field),
            "field": v.field,
            "writers": getattr(v, "writers", []),
            "readers": getattr(v, "readers", []),
        })

    return violations


def registry_loaded() -> bool:
    """装饰器注册表是否拿到了声明。

    空表意味着引擎模块没导入成功，此时 validate_invariants() 也返回空——
    门禁会全绿但形同失效，调用方必须把这种情况当失败。
    """
    _ensure_path()
    from lineage import REGISTRY, load_declarations

    load_declarations()
    return bool(REGISTRY.writes)


def _fix_hint_for(code: str, field: str | None) -> str:
    """根据违规代码给出修复提示

    口径（2026-11-01 拍板，L4 不许当计算输入；#228 按作域分层）：提示里的出口只能是
    L2 聚合或引擎函数，不得把写者往 L4 指；改 tier 声明、删声明都算绕过判据，不是修
    数据流。只是把已算好的派生值展示出去，就在出口层（routers/ 与 commands/ 的装配）
    声明 @reads——判定哪个模块算出口层只有一张表，见 lineage.SCOPES。
    """
    hints = {
        "TS01": f"确保字段 {field} 只有一个 writer；合并重复的 @writes 或拆分为不同字段",
        "TS02": f"字段 {field} 是 L4 派生缓存，不可作为下游计算输入；改读 L2 真相源或走已命名"
                f"入口（crud/finance/_snapshot.py 的 LedgerSnapshot.bal/crd/pnl_dc、"
                f"reports/inventory.py 的 inventory_value、engine_bank_reconcile.py 的 "
                f"_read_book_balance）；只做展示取数请把声明放在出口层（routers/ 或 commands/）；"
                f"删声明或改 tier 不修数据流，不算修复",
        "TS03": f"字段 {field} 存在层级回写：低层 writer 又在读高层结果；把写入改成读 L2 源"
                f"字段或改走上面的已命名入口，不要靠改 @reads/@writes 的 tier 声明消红",
        "TS04": f"字段 {field} 从 L1 直接派生 L4，缺少 L2 计算环节；补 L2 计算层再派生",
        "TS05": f"字段 {field} 的 @writes/@reads tier 声明与字段名后缀不一致；按真实层级"
                f"改声明或改字段名，两者都要跟数据流一致",
        "TS06": f"删掉 {field} 列元数据里的 info[\"tier\"]：层级唯一真相是字段名后缀 "
                f"_l1~_l4（#204）。要表达「录入槽位但值由引擎填充」请写 info[\"source\"]",
        "TS07": f"{field} 的列注释 [L?-...] 前缀与字段名后缀冲突；以后缀为准改注释，"
                f"不要改列名（列名变更要走审计/迁移脚本）",
    }
    return hints.get(code, "检查装饰器声明")


# ═══════════════════════════════════════════════════════════════
# 覆盖率计数（#208）：门禁与出图工具的取数口径只在这里有一份
# ═══════════════════════════════════════════════════════════════
TIERS = ("L1", "L2", "L3", "L4")

#: 判定「这一列有没有人用」时扫的生产源码根。alembic 迁移与打包脚本不参与：
#: 迁移里出现列名只说明建过表，不说明业务代码读写过它。
_REFERENCE_ROOTS = ("backend", "mcp_server")
_REFERENCE_SKIP_DIRS = frozenset({"__pycache__", "migrations", "lineage", "data"})


def _column_tier_counts() -> dict[str, dict[str, str]]:
    """全部带层级后缀的列：{"Model.field": tier}，层级取字段名后缀（#204 口径）。"""
    _ensure_path()
    from lineage import mapped_columns, suffix_tier

    tiered: dict[str, dict[str, str]] = {}
    for model_name, columns in mapped_columns().items():
        for field_name in columns:
            tier = suffix_tier(field_name)
            if tier:
                tiered[f"{model_name}.{field_name}"] = tier
    return tiered


def comment_prefix_coverage() -> dict:
    """带后缀列的注释层级前缀覆盖情况（#208 地基：声明的门票）。

    列引用形式在装饰器求值时要求注释带与后缀同层级的 `[L?-...]` 前缀
    （registry.validate_column），缺前缀 = 补声明的那个会话 import 期就炸。
    这里前移成一条可重跑的计数，别让它只在别人提交时才现形。
    """
    _ensure_path()
    from lineage import mapped_columns, suffix_tier

    missing: list[str] = []
    conflicting: list[str] = []
    total = 0
    for model_name, columns in mapped_columns().items():
        for field_name, column in columns.items():
            tier = suffix_tier(field_name)
            if not tier:
                continue
            total += 1
            match = re.match(r"^\[L([1-4])-", column.comment or "")
            if match is None:
                missing.append(f"{model_name}.{field_name}")
            elif f"L{match.group(1)}" != tier:
                conflicting.append(f"{model_name}.{field_name}")
    return {"total": total, "missing": sorted(missing), "conflicting": sorted(conflicting)}


def _reference_records() -> list[tuple[str, frozenset[str]]]:
    """生产源码逐文件的 (源码文本, 被访问过的属性名集合)。

    `Model.amount_l2`、`row.amount_l2`、`amount_l2=...` 都算读写引用；
    `amount_l2 = Column(...)` 是定义不是引用（赋值目标不是属性访问，天然排除）。
    只扫 backend/ 与 mcp_server/：alembic 里出现列名只说明建过表，tests 里出现
    只说明有人给它写过用例，两者都不能替「业务代码还在用这列」作证。
    """
    records: list[tuple[str, frozenset[str]]] = []
    for root_name in _REFERENCE_ROOTS:
        root = REPO_ROOT / root_name
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            if _REFERENCE_SKIP_DIRS & set(path.parts):
                continue
            try:
                text = path.read_text(encoding="utf-8")
                tree = ast.parse(text)
            except (SyntaxError, UnicodeDecodeError, OSError):  # pragma: no cover
                continue
            names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    names.add(node.attr)
                elif isinstance(node, ast.keyword) and node.arg:
                    names.add(node.arg)
            records.append((text, frozenset(names)))
    return records


def zero_reference_columns(undeclared_paths, records, *, model_bound: bool) -> list[str]:
    """未声明列里「生产代码没有任何读写引用」的那批；两种口径同一份数据。

    model_bound=False（**主口径，门禁与缺口清单用它**）：字段名在任意生产文件
    被访问过就算有引用。误差方向是宁可少报零引用——同名列互相「作证」会让个别
    其实没人用的列留在线上，但不会把真在用的列送去退役。删列是可回退的，
    误删一张有数据的列不是，所以取保守这一侧。

    model_bound=True（**诊断口径，不进任何结论**）：要求同一个文件既提到模型名
    又访问过该字段。它把「靠兄弟表同名列作证」的那批捞出来（实测多 7 列，全是
    PurchaseEstimateItem/SaleReturnItem 的 quantity_l1 这类每个单据行都有的名字），
    代价是把只在工具函数里 `row.amount_l2` 取值的列错判成零引用——误差方向危险，
    所以只用来列差集给人核，不作判据。

    口径只能从代码真相源派生，不许为了对上某个历史数字调档；票面上那个 19
    出自临时脚本（同 166/65 那批已作废的量法），不是验收目标。
    """
    out: list[str] = []
    for path in undeclared_paths:
        model_name, field_name = path.split(".", 1)
        if model_bound:
            referenced = any(field_name in names and re.search(
                rf"\b{re.escape(model_name)}\b", text) for text, names in records)
        else:
            referenced = any(field_name in names for _, names in records)
        if not referenced:
            out.append(path)
    return out


def declaration_coverage() -> dict:
    """带层级后缀的真相源列 × 是否进了血缘声明表，按 L1~L4 分层。

    「已声明」= @writes/@derives 写过或 @reads 读过（含 @derives 的源字段）。
    未声明的列里，零引用的那批是「退出 + 候选退役」的候选，见 gap_rows。
    """
    _ensure_path()
    from lineage import REGISTRY, load_declarations

    failures = load_declarations()
    declared = REGISTRY.all_written_fields() | REGISTRY.all_read_fields()
    tiered = _column_tier_counts()
    undeclared_paths = [path for path in sorted(tiered) if path not in declared]
    records = _reference_records()
    zero_ref = zero_reference_columns(undeclared_paths, records, model_bound=False)
    zero_ref_bound = zero_reference_columns(undeclared_paths, records, model_bound=True)

    stats = {tier: {"total": 0, "declared": 0, "undeclared": 0, "zero_reference": 0}
             for tier in TIERS}
    zero_ref_set = set(zero_ref)
    for path, tier in sorted(tiered.items()):
        stats[tier]["total"] += 1
        if path in declared:
            stats[tier]["declared"] += 1
        else:
            stats[tier]["undeclared"] += 1
            if path in zero_ref_set:
                stats[tier]["zero_reference"] += 1

    return {
        "by_tier": stats,
        "total": sum(s["total"] for s in stats.values()),
        "declared": sum(s["declared"] for s in stats.values()),
        "undeclared": undeclared_paths,
        "undeclared_count": len(undeclared_paths),
        "zero_reference": zero_ref,
        "zero_reference_model_bound": zero_ref_bound,
        "load_failures": failures,
    }
PATTERNS = [
    {
        "id": "TS001",
        "name": "采购退货用 StockMove.unit_cost 计算库存贷方",
        "pattern": r"StockMove.*\.unit_cost|move\.unit_cost|original\.unit_cost",
        "context_filter": "purchase_order",
        "exclude_context": "sale_order",
        "severity": "ERROR",
        "message": (
            "采购退货的库存贷方金额必须用 orig_item.unit_price（原发票不含税单价），"
            "不能用 StockMove.unit_cost（移动加权平均成本）。"
            "用 avg_cost 会导致借贷不平衡。"
        ),
        "fix_hint": "改用 orig_item.unit_price × qty_ret",
        "check_context": True,
    },
    {
        "id": "TS002",
        "name": "反向 StockMove 用 original.unit_cost",
        "pattern": r"effective_unit_cost\s*=\s*original\.unit_cost",
        "severity": "ERROR",
        "message": (
            "反向 StockMove 的 total_cost 必须用 original.total_cost / original.quantity，"
            "不能用 original.unit_cost（移动加权平均）。"
        ),
        "fix_hint": "改用 (original.total_cost / original.quantity).quantize(Decimal('0.000001'))",
        "check_context": False,
    },
]


def scan_file(filepath: Path) -> list:
    """扫描单个文件，返回违规列表（正则扫描层）"""
    try:
        content = filepath.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []

    lines = content.splitlines()
    violations = []

    for rule in PATTERNS:
        for i, line in enumerate(lines, 1):
            if not re.search(rule["pattern"], line, re.IGNORECASE):
                continue
            if rule.get("check_context"):
                ctx_start = max(0, i - 10)
                ctx_end = min(len(lines), i + 10)
                context = "\n".join(lines[ctx_start:ctx_end])
                if not re.search(rule["context_filter"], context, re.IGNORECASE):
                    continue
                if rule.get("exclude_context") and re.search(rule["exclude_context"], context, re.IGNORECASE):
                    continue
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith('"""') or stripped.startswith("'''"):
                continue
            violations.append({
                "file": str(filepath.relative_to(REPO_ROOT)),
                "line": i,
                "code": stripped,
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "severity": rule["severity"],
                "message": rule["message"],
                "fix_hint": rule["fix_hint"],
            })

    return violations


def scan_regex() -> list:
    """正则静态扫描，返回违规列表"""
    all_files = []
    for d in SCAN_DIRS:
        if d.exists():
            all_files.extend(d.glob(SCAN_GLOB))

    all_violations = []
    for f in all_files:
        all_violations.extend(scan_file(f))
    return all_violations


# ═══════════════════════════════════════════════════════════════
# Layer 3: DSL 规则校验
# ═══════════════════════════════════════════════════════════════
def scan_rules() -> list:
    """DSL 规则校验：15 条会计准则与装饰器注册表交叉校验

    返回违规列表，格式与 scan_registry() 一致。
    """
    _ensure_path()

    from lineage import REGISTRY, load_declarations
    from rules import validate_rules

    # 确保装饰器注册表已加载（导入引擎模块触发注册）
    load_declarations()

    rule_violations = validate_rules(REGISTRY)
    violations = []
    for v in rule_violations:
        violations.append({
            "file": "(rules_validator)",
            "line": 0,
            "code": "",
            "rule_id": v.rule_id,
            "rule_name": v.rule_name,
            "severity": v.severity,
            "message": v.message,
            "fix_hint": v.fix_hint or "",
            "field": v.field,
            "detail": v.detail,
        })
    return violations


# ═══════════════════════════════════════════════════════════════
# 统一入口
# ═══════════════════════════════════════════════════════════════
def scan() -> list:
    """扫描 backend 源码，返回 Truth Source 违规列表。

    三层校验合并：
    1. 装饰器注册表校验（TS01~TS07）
    2. DSL 规则校验（AS-08/09/10/14 交叉校验）
    3. 正则静态扫描（TS001/TS002 兜底）

    可被外部调用（如 main.py startup 集成）：
        from truth_source_scanner import scan
        violations = scan()
    每条违规是 dict：{file, line, code, rule_id, rule_name, severity, message, fix_hint}
    """
    violations = []
    try:
        violations.extend(scan_registry())
    except Exception as e:
        # 注册表校验失败不能只打日志：那等于门禁没上膛还报绿（#204 实测的失效路径）。
        violations.append(_violation(
            "TS00", "registry_scan_broken",
            f"装饰器注册表校验无法完成: {type(e).__name__}: {e}",
            "看 traceback；判据没跑成不等于没有违规"))
        logger.error("[ERROR] 装饰器注册表校验失败: %s", e)

    try:
        violations.extend(scan_rules())
    except Exception as e:
        violations.append(_violation(
            "TS00", "rules_scan_broken",
            f"DSL 规则校验无法完成: {type(e).__name__}: {e}",
            "看 traceback；判据没跑成不等于没有违规"))
        logger.error("[ERROR] DSL 规则校验失败: %s", e)

    violations.extend(scan_regex())
    return violations


def error_violations(violations: list) -> list:
    """筛出阻塞门禁的 ERROR 级违规；severity 取值只有 ERROR/WARNING 两种。"""
    return [v for v in violations if v["severity"] == "ERROR"]


def format_violation(v: dict) -> list:
    """把一条违规渲染成日志行（规则头 + 位置/字段 + 问题 + 修复）。

    CLI、pytest 门禁与 pre_commit_check 共用本函数，违规输出格式只有一份。
    注册表/DSL 层的违规没有源码位置，改打字段与 writer/reader 限定名。
    """
    lines = [f"[{v['severity']}] {v['rule_id']} {v.get('rule_name', '')}".rstrip()]
    if v.get("file") and v.get("line"):
        lines.append(f"  位置: {v['file']}:{v['line']}")
        lines.append(f"  代码: {v['code']}")
    elif v.get("field"):
        lines.append(f"  字段: {v['field']}")
        if v.get("writers"):
            lines.append(f"  writers: {', '.join(v['writers'])}")
        if v.get("readers"):
            lines.append(f"  readers: {', '.join(v['readers'])}")
        if v.get("detail"):
            lines.append(f"  详情: {v['detail']}")
    lines.append(f"  问题: {v['message']}")
    lines.append(f"  修复: {v['fix_hint']}")
    return lines


def render_violations(violations: list) -> str:
    """多条违规的统一渲染，供断言消息与钩子日志直接复用。"""
    blocks = ["\n".join(format_violation(v)) for v in violations]
    return "\n\n".join(blocks)


def render_stats(coverage: dict, prefixes: dict) -> str:
    """覆盖率计数的人读渲染；数字与 --stats 输出同一份来源。"""
    zero_ref = coverage["zero_reference"]
    bound_only = [p for p in coverage["zero_reference_model_bound"] if p not in set(zero_ref)]
    lines = ["=== 血缘声明覆盖率（层级真相 = 字段名后缀）==="]
    lines.append(f"{'层级':<5}{'带后缀列':>10}{'已声明':>9}{'未声明':>9}{'其中零引用':>12}")
    for tier in TIERS:
        s = coverage["by_tier"][tier]
        lines.append(f"{tier:<5}{s['total']:>10}{s['declared']:>9}"
                     f"{s['undeclared']:>9}{s['zero_reference']:>12}")
    lines.append(f"{'合计':<4}{coverage['total']:>10}{coverage['declared']:>9}"
                 f"{coverage['undeclared_count']:>9}{len(zero_ref):>12}")
    lines.append("")
    lines.append("零引用口径：主口径（门禁与缺口清单）= 生产代码里该字段名从未被"
                 f"读写 → {len(zero_ref)} 列；"
                 f"诊断口径（绑模型的同一文件共现）多 {len(bound_only)} 列，不进结论。")

    lines.append("")
    lines.append("未声明列（按层级，供显式缺口清单逐条对账）:")
    by_tier: dict[str, list[str]] = {tier: [] for tier in TIERS}
    for path in coverage["undeclared"]:
        by_tier[_tier_of(path)].append(path)
    for tier in TIERS:
        if by_tier[tier]:
            lines.append(f"  {tier}（{len(by_tier[tier])}）:")
            lines.extend(f"    {path}" for path in by_tier[tier])
    if zero_ref:
        lines.append("")
        lines.append(f"主口径零引用 {len(zero_ref)} 列（缺口清单第三档候选）:")
        lines.extend(f"    {path}" for path in zero_ref)
    if bound_only:
        lines.append("")
        lines.append(f"仅诊断口径算零引用 {len(bound_only)} 列（有兄弟表同名列在生产代码"
                     "被访问，需 #209 重建时逐列核）:")
        lines.extend(f"    {path}" for path in bound_only)

    lines.append("")
    lines.append("=== 注释层级前缀（列引用声明的门票）===")
    lines.append(f"带后缀列 {prefixes['total']}：缺前缀 {len(prefixes['missing'])}，"
                 f"前缀与后缀冲突 {len(prefixes['conflicting'])}")
    if prefixes["missing"]:
        lines.append("  缺前缀:")
        lines.extend(f"    {path}" for path in prefixes["missing"])
    if prefixes["conflicting"]:
        lines.append("  冲突:")
        lines.extend(f"    {path}" for path in prefixes["conflicting"])
    if coverage["load_failures"]:
        lines.append("")
        lines.append(f"声明模块导入失败 {len(coverage['load_failures'])} 个: "
                     + "; ".join(coverage["load_failures"]))
    return "\n".join(lines)


def _tier_of(path: str) -> str:
    """字段名后缀 → 层级，用于把未声明列按层分组渲染。"""
    _ensure_path()
    from lineage import suffix_tier

    return suffix_tier(path.split(".", 1)[1]) or "?"


def main(argv: list[str] | None = None):
    # Windows 重定向 stdout 时 sys.stdout.encoding 为 GBK，emoji 在 logging emit
    # 阶段抛 UnicodeEncodeError（扫描本身是通的，却每次附赠一段栈）。显式切 UTF-8，
    # 让 print 与 logging 同一编码，与 scripts/ 下同类脚本一致。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="真相源判据扫描；--stats 输出血缘声明覆盖率与注释前缀计数（#208）")
    parser.add_argument("--stats", action="store_true",
                        help="只报覆盖率计数（带后缀列/已声明/未声明，按 L1~L4 分层），不跑判据")
    args = parser.parse_args(argv)

    if args.stats:
        coverage = declaration_coverage()
        print(render_stats(coverage, comment_prefix_coverage()))
        return 0

    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    all_violations = scan()

    if not all_violations:
        logger.info("通过：未检测到 Truth Source 违规（装饰器注册表 + DSL 规则 + 正则扫描）")
        return 0

    # 按严重程度分组
    errors = error_violations(all_violations)
    warnings = [v for v in all_violations if v["severity"] != "ERROR"]

    logger.error("发现 %s 处违规（%s ERROR, %s WARNING）:\n",
                 len(all_violations), len(errors), len(warnings))

    for v in all_violations:
        for line_text in format_violation(v):
            logger.error(line_text)
        logger.error("")

    # 只有 ERROR 才返回 1
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

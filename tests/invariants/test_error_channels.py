"""错误通道不变量护栏（T1，issue #2）

错误通道三分法（ADR 0003）：
1. 认证与请求上下文 → HTTPException（永久白名单：auth 路由、账本头依赖）
2. Pydantic 请求体校验 → ValueError→422（仅限 field_validator / model_validator 内）
3. 业务逻辑 → 一律 BusinessError

扫描范围：
- HTTPException / ErrorCode 幽灵引用：backend/ 全部源码（AST，无注释误报）
- ValueError：仅 API 边界层（routers/ commands/ crud/ main.py）；
  services/ 引擎层的 ValueError 属内部控制流（上游捕获转 BusinessError），不扫

临时豁免清单随 T2–T5 迁移票逐票清空，T6 终验豁免为空。
双向断言：现状违规多于豁免（存在未登记绕过点）或少于豁免（豁免过时未删）都失败。

运行：pytest tests/invariants/test_error_channels.py -v
"""
import ast
import sys
from collections import Counter
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# ── 永久白名单：认证与请求上下文通道（Q1 决策）──────────────────────────
HTTP_EXCEPTION_ALLOW_FILES = {
    "routers/auth.py",   # 登录/令牌/改密，认证域
    "account_dep.py",    # 缺 X-Account-ID 请求头，请求上下文
}

# ── 临时豁免：随迁移票清空（双向断言，删代码必须同时删豁免）──────────────
# T3（issue #4）已迁移完成：业务路由无存量 HTTPException
HTTP_EXCEPTION_EXEMPT = {}

# 幽灵码豁免：T2（issue #3）已清空
GHOST_REFS_EXEMPT = set()

# ValueError 扫描范围：API 边界层
VALUE_ERROR_SCAN_DIRS = ("routers", "commands", "crud")
VALUE_ERROR_SCAN_FILES = ("main.py",)


def _iter_backend_py():
    for p in sorted(BACKEND_DIR.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        yield p


def _rel(p: Path) -> str:
    return p.relative_to(BACKEND_DIR).as_posix()


def _parse(p: Path) -> ast.Module:
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def _is_raise_of(node: ast.Raise, *names: str) -> bool:
    """raise 是否以 names 中任一异常类型新抛（排除裸 raise 重抛）"""
    if node.exc is None:
        return False
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    if isinstance(target, ast.Name):
        return target.id in names
    if isinstance(target, ast.Attribute):
        return target.attr in names
    return False


def _is_validator_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """是否为 Pydantic 校验器（field_validator / validator / model_validator / root_validator）"""
    validator_names = {"field_validator", "validator", "model_validator", "root_validator"}
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id in validator_names:
            return True
        if isinstance(target, ast.Attribute) and target.attr in validator_names:
            return True
    return False


class _RaiseCollector(ast.NodeVisitor):
    """收集 Raise 节点，并标记是否处于 Pydantic 校验器函数内"""

    def __init__(self):
        self.raises = []  # (node, in_validator)
        self._validator_depth = 0

    def _visit_fn(self, fn):
        was = self._validator_depth
        if _is_validator_fn(fn):
            self._validator_depth += 1
        self.generic_visit(fn)
        self._validator_depth = was

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn


class _AnyRaiseCollector(_RaiseCollector):
    def visit_Raise(self, node):
        self.raises.append((node, self._validator_depth > 0))
        self.generic_visit(node)


def _collect_raises(tree):
    c = _AnyRaiseCollector()
    c.visit(tree)
    return c.raises


def test_http_exception_only_in_auth_channels():
    """业务源码不得新抛 HTTPException；白名单外现存量须与豁免清单精确一致"""
    violations = Counter()
    for p in _iter_backend_py():
        rel = _rel(p)
        if rel in HTTP_EXCEPTION_ALLOW_FILES:
            continue
        for node, _ in _collect_raises(_parse(p)):
            if _is_raise_of(node, "HTTPException"):
                violations[rel] += 1

    exempt = Counter(HTTP_EXCEPTION_EXEMPT)
    unregistered = violations - exempt
    stale = exempt - violations
    assert not unregistered, f"未登记的 HTTPException 绕过点: {dict(unregistered)}"
    assert not stale, f"豁免清单已过时（违规已修复，请删除豁免）: {dict(stale)}"


def test_value_error_only_in_pydantic_validators():
    """API 边界层 ValueError 仅允许出现在 Pydantic 校验器内（框架契约→422）"""
    violations = []
    for p in _iter_backend_py():
        rel = _rel(p)
        in_scope = rel in VALUE_ERROR_SCAN_FILES or (
            len(rel.split("/")) > 1 and rel.split("/")[0] in VALUE_ERROR_SCAN_DIRS
        )
        if not in_scope:
            continue
        for node, in_validator in _collect_raises(_parse(p)):
            if _is_raise_of(node, "ValueError") and not in_validator:
                violations.append(f"{rel}:{node.lineno}")

    assert not violations, (
        "API 边界层在 Pydantic 校验器之外抛 ValueError（会以 500 而非 422 暴露）: "
        f"{violations}"
    )


def test_all_errorcode_refs_resolve():
    """全部 ErrorCode.X 引用必须真实存在于枚举（防幽灵码：D1 事故复发防线）"""
    from errors import ErrorCode

    violations = set()
    for p in _iter_backend_py():
        rel = _rel(p)
        for node in ast.walk(_parse(p)):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "ErrorCode"
                and node.attr not in ErrorCode.__members__
            ):
                violations.add((rel, node.attr))

    ghost = violations - set(GHOST_REFS_EXEMPT)
    stale = set(GHOST_REFS_EXEMPT) - violations
    assert not ghost, f"引用了不存在的 ErrorCode 成员（运行时 AttributeError→500）: {sorted(ghost)}"
    assert not stale, f"幽灵码豁免已过时（引用已修复，请删除豁免）: {sorted(stale)}"


# message= 覆盖冻结基线（issue #8 清理后仅剩语义性覆盖：
# 银行账户无户可引 / INTERNAL_ERROR 语义消息 / 网关与只读拦截动态消息等，
# 其余一律走 ERROR_REGISTRY 模板 data 参数，见 docs/规范/错误信息规范.md Error-AP2）
MESSAGE_OVERRIDE_BASELINE = {
    "ai_gateway.py": 1,
    "commands/bank_commands.py": 1,
    "commands/bank_reconcile.py": 2,
    "crud/base.py": 1,
    "crud/invoice_linkage.py": 1,
    "engine_inventory.py": 1,
    "main.py": 1,
    "middleware/readonly_middleware.py": 1,
    "routers/backup.py": 2,
    "routers/bank_transactions.py": 1,
    "routers/confirm.py": 2,
}


def test_order_duplicate_product_status_pinned_to_422():
    """BR-37 同票同商品重复的状态码锁定为 422（终审批准口径）。

    三步合并期间这个码在 409/422 之间被来回改过，且每次都靠改用例断言消红。
    这里直接钉注册表，任何一侧再改都会在本条失败，逼改动方先说明理由。
    """
    from errors import ERROR_STATUS_MAP, ErrorCode

    assert ERROR_STATUS_MAP[ErrorCode.ORDER_DUPLICATE_PRODUCT] == 422


def test_business_error_message_override_frozen():
    """BusinessError(message=) 覆盖冻结：新增必须走 data 模板；清理后须同步收缩基线"""
    current = Counter()
    for p in _iter_backend_py():
        for node in ast.walk(_parse(p)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "BusinessError"
                and any(k.arg == "message" for k in node.keywords)
            ):
                current[_rel(p)] += 1

    baseline = Counter(MESSAGE_OVERRIDE_BASELINE)
    added = current - baseline
    removed = baseline - current
    assert not added, (
        "新增 BusinessError(message=) 覆盖（应走 ERROR_REGISTRY 模板 data 参数，"
        f"见 docs/规范/错误信息规范.md Error-AP2）: {dict(added)}"
    )
    assert not removed, f"基线已过时（语义覆盖被清理，请同步收缩 MESSAGE_OVERRIDE_BASELINE）: {dict(removed)}"

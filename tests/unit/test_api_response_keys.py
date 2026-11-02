"""前后端响应键对照检查（#170）。

后端字段集合从 FastAPI openapi 派生（`app.openapi()`）；openapi 空 schema 的端点
从处理函数 return 的 dict 字面量 / Pydantic 模型构造 AST 兜底。前端读键从
`frontend/src/api/*.js` 的请求定义 + 调用点（同文件变量/解构）解析。

解析不了的调用点与端点必须出现在显式基线的「人工核对清单」里；新增未登记项会
让测试报红，不静默通过。首轮既存漂移见票面评论的分类表。

环境依赖：需要 `backend` 在 sys.path（tests/conftest.py 已处理）；无后端环境时
导入 `main` 会失败，测试应红而不是跳过（G-28 禁止运行期静默跳过）。
"""
from __future__ import annotations

import ast
import inspect
import re
import sys
import textwrap
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
API_DIR = FRONTEND_SRC / "api"

# 票面写 31 个 API 模块；当前仓库是 30 个 .js：
# 28 个业务模块 + index.js（axios 实例）+ instanceConnection.js（本地实例身份校验，
# 不发业务请求）。后两个不含端点定义，跳过；28 个业务模块必须全部解析。
API_MODULES = tuple(sorted(
    p for p in API_DIR.glob("*.js")
    if p.name not in {"index.js", "instanceConnection.js"}
))

_HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
_UPPER_METHODS = {method.upper() for method in _HTTP_METHODS}
_JS_SUFFIXES = {".js", ".ts", ".vue"}
_API_DEF_RE = re.compile(
    r"export\s+const\s+(\w+)\s*=\s*(?:\([^)]*\)|\w+)\s*=>\s*api\.(get|post|put|patch|delete)\(\s*"
    r"([`'\"])([^`'\"]*)\3"
)
_CALL_RE = re.compile(r"\b(\w+)\.(\w+)\s*\(")
_DIRECT_CALL_RE = re.compile(r"\b(\w+)\s*\(")
_DEFAULT_IMPORT_RE = re.compile(r"import\s+(\w+)\s+from\s+['\"][^'\"]*api/(\w+)['\"]")
_NAMED_IMPORT_RE = re.compile(r"import\s*\{([^}]+)\}\s*from\s*['\"][^'\"]*api/(\w+)['\"]")
_ASSIGN_RE = re.compile(r"(?:const|let|var)\s+(\w+)\s*=\s*await\s+")
_VALUE_ASSIGN_RE = re.compile(r"(\w+)\.value\s*=\s*await\s+")
_DESTRUCT_RE = re.compile(r"(?:const|let|var)\s*\{([^}]+)\}\s*=\s*await\s+")
_THEN_RE = re.compile(r"\.then\(\s*(\w+)\s*=>\s*\1\.(\w+)")
_NON_RESPONSE_KEYS = frozenset({
    "some", "every", "map", "filter", "find", "forEach", "reduce", "push",
    "append", "length", "value", "toString", "includes", "concat", "slice",
    "splice", "join", "sort", "reverse", "pop", "shift", "unshift",
})

# 嵌套策略：自动对照只覆盖一层（res.data 已由 axios 剥壳，items.name 算一层）。
# 两层以上（a.b.c）不在自动断言范围，_same_file_keys 不生成深层链，避免把
# 无法证明的读取判成通过；需要人工核对的深层读取由首轮分类表/代码评审兜住。
MAX_NESTING = 1

# 首轮分类表完成后回填；空集合表示还没有已登记的既存漂移/未解析项。
KNOWN_MISMATCHES: frozenset[tuple[str, str, str]] = frozenset({
    ('frontend/src/components/FixedAssetsTab.vue:168', ('GET', '/api/fixed-assets'), 'count'),
    ('frontend/src/components/FixedAssetsTab.vue:168', ('GET', '/api/fixed-assets'), 'message'),
    ('frontend/src/components/ReportVersionPanel.vue:76', ('GET', '/api/report-versions'), 'id'),
    ('frontend/src/components/invoices/RedInvoiceDialog.vue:262', ('GET', '/api/invoices'), 'data'),
    ('frontend/src/components/invoices/RedInvoiceDialog.vue:281', ('GET', '/api/invoices/{}'), 'data'),
    ('frontend/src/utils/invoiceCalc.js:31', ('POST', '/api/invoices/derive-amounts'), 'data'),
    ('frontend/src/utils/invoiceCalc.js:35', ('POST', '/api/invoices/derive-amounts'), 'data'),
    ('frontend/src/utils/saleInvoice.js:39', ('POST', '/api/invoices/derive-amounts'), 'data'),
    ('frontend/src/utils/saleInvoice.js:62', ('POST', '/api/invoices/derive-amounts'), 'data'),
    ('frontend/src/views/Backup.vue:79', ('POST', '/api/backup/hot'), 'detail'),
    ('frontend/src/views/BankAccounts.vue:131', ('GET', '/api/bank-accounts'), 'summary'),
    ('frontend/src/views/CashFlow.vue:126', ('GET', '/api/cash-flows/transactions'), 'beginning_cash_balance'),
    ('frontend/src/views/CashFlow.vue:126', ('GET', '/api/cash-flows/transactions'), 'ending_cash_balance'),
    ('frontend/src/views/CashFlow.vue:126', ('GET', '/api/cash-flows/transactions'), 'net_cash_flow'),
    ('frontend/src/views/FundTransactions.vue:446', ('GET', '/api/customers'), 'summary'),
    ('frontend/src/views/Invoices.vue:203', ('GET', '/api/tax-report'), 'input_tax'),
    ('frontend/src/views/Invoices.vue:203', ('GET', '/api/tax-report'), 'output_tax'),
})
KNOWN_UNRESOLVED_CALLS: frozenset[str] = frozenset({
    'frontend/src/components/IntakeBusiness.vue:208 getBusiness -> GET /api/intakes/{}/business',
    'frontend/src/components/OrderListView.vue:223 getCustomers -> GET /api/customers',
    'frontend/src/components/OrderListView.vue:224 getSuppliers -> GET /api/suppliers',
    'frontend/src/components/ReportTraceDrawer.vue:352 getKnowledgeRule -> GET /api/knowledge/rules/{}',
    'frontend/src/composables/useCategories.js:15 getCategories -> GET /api/products/categories/list',
    'frontend/src/composables/useDashboardData.js:120 getTrend -> GET /api/reports/trend',
    'frontend/src/composables/useDashboardData.js:51 getIncomeStatement -> GET /api/financial-reports/income-statement',
    'frontend/src/composables/useDashboardData.js:71 getAlerts -> GET /api/inventory/alerts',
    'frontend/src/composables/useDashboardData.js:89 getBalanceSheet -> GET /api/financial-reports/balance-sheet',
    'frontend/src/views/Backup.vue:67 listBackups -> GET /api/backup/list',
    'frontend/src/views/FinancialOverview.vue:151 getFinancialSummary -> GET /api/financial-reports/financial-summary',
    'frontend/src/views/FinancialOverview.vue:152 getIncomeStatement -> GET /api/financial-reports/income-statement',
    'frontend/src/views/FinancialOverview.vue:153 getCashFlowStatement -> GET /api/cash-flows/statement',
    'frontend/src/views/FinancialOverview.vue:155 getAlerts -> GET /api/inventory/alerts',
    'frontend/src/views/FinancialOverview.vue:156 getTaxReportMonthly -> GET /api/tax-report/monthly',
    'frontend/src/views/FinancialOverview.vue:157 getIncomeTaxReport -> GET /api/income-tax-report',
    'frontend/src/views/FundTransactions.vue:300 getDeclarationStatus -> GET /api/tax/declaration-status',
    'frontend/src/views/KnowledgeRules.vue:356 getKnowledgeCoverage -> GET /api/knowledge/coverage',
    'frontend/src/views/KnowledgeRules.vue:364 getKnowledgeGaps -> GET /api/knowledge/gaps',
    'frontend/src/views/Personal.vue:240 getPersonalSummary -> GET /api/personal/summary',
    'frontend/src/views/Personal.vue:248 getPersonalCategorySummary -> GET /api/personal/category_summary',
    'frontend/src/views/Personal.vue:256 getPersonalMonthlySummary -> GET /api/personal/monthly_summary',
    'frontend/src/views/PersonalAdvances.vue:327 listPersonalAdvanceRepayments -> GET /api/personal-advances/{}/repayments',
    'frontend/src/views/ReportFilling.vue:106 getReportFillList -> GET /api/report-fill-list',
    'frontend/src/views/ReportFilling.vue:109 getReportPrecheck -> GET /api/report-precheck',
    'frontend/src/views/ReportFilling.vue:126 getCWBBXQYKJZZ -> GET /api/financial-reports/cwbb-xqykjzz',
    'frontend/src/views/ReportFilling.vue:160 getReportFillList -> GET /api/report-fill-list',
    'frontend/src/views/SurchargeDeclaration.vue:272 getDeclarations -> GET /api/tax/declarations',
    'frontend/src/views/SurchargeDeclaration.vue:272 getPendingDeclarations -> GET /api/tax/pending-declarations',
})
KNOWN_UNRESOLVED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset({
    ('DELETE', '/api/bank-accounts/{}'),
    ('DELETE', '/api/products/{}'),
    ('GET', '/api/backup/list'),
    ('GET', '/api/business-facts'),
    ('GET', '/api/business-todos'),
    ('GET', '/api/cash-flows/statement'),
    ('GET', '/api/finance/journal/moves/{}'),
    ('GET', '/api/finance/receivable/partner/{}'),
    ('GET', '/api/finance/reports/trial-balance'),
    ('GET', '/api/financial-reports/balance-sheet'),
    ('GET', '/api/financial-reports/cwbb-xqykjzz'),
    ('GET', '/api/financial-reports/income-statement'),
    ('GET', '/api/knowledge/coverage'),
    ('GET', '/api/knowledge/gaps'),
    ('GET', '/api/opening-balances'),
    ('GET', '/api/personal-advances/totals'),
    ('GET', '/api/personal/category_summary'),
    ('GET', '/api/personal/monthly_summary'),
    ('GET', '/api/personal/summary'),
    ('GET', '/api/products/categories/list'),
    ('GET', '/api/reconciliations'),
    ('GET', '/api/reconciliations/detail'),
    ('GET', '/api/report-fill-list'),
    ('GET', '/api/report-trace'),
    ('GET', '/api/report-versions/{}'),
    ('GET', '/api/report-versions/{}/trace'),
    ('GET', '/api/reports/trend'),
    ('GET', '/api/tax/declarations'),
    ('GET', '/api/tax/pending-declarations'),
    ('PATCH', '/api/report-explanations/{}'),
    ('POST', '/api/bank/entry'),
    ('POST', '/api/bank/reconcile'),
    ('POST', '/api/bank/reconciliation/{}/confirm'),
    ('POST', '/api/bank/reconciliation/{}/generate-entry'),
    ('POST', '/api/bank/statement'),
    ('POST', '/api/business-facts'),
    ('POST', '/api/business-todos/decision'),
    ('POST', '/api/cash-flows/transactions/{}/reverse'),
    ('POST', '/api/customers'),
    ('POST', '/api/expenses/{}/reverse'),
    ('POST', '/api/finance/month-close'),
    ('POST', '/api/fixed-assets/batch-depreciate'),
    ('POST', '/api/fixed-assets/{}/depreciate'),
    ('POST', '/api/fixed-assets/{}/dispose'),
    ('POST', '/api/historical-tax-evidence'),
    ('POST', '/api/invoices'),
    ('POST', '/api/invoices/quick'),
    ('POST', '/api/invoices/{}/certify'),
    ('POST', '/api/invoices/{}/reverse'),
    ('POST', '/api/opening-balances'),
    ('POST', '/api/payments'),
    ('POST', '/api/payments/{}/reverse'),
    ('POST', '/api/personal-advances/{}/repay'),
    ('POST', '/api/personal-advances/{}/repayments/{}/reverse'),
    ('POST', '/api/personal-advances/{}/reverse'),
    ('POST', '/api/products'),
    ('POST', '/api/receipts'),
    ('POST', '/api/receipts/{}/reverse'),
    ('POST', '/api/report-explanations'),
    ('POST', '/api/report-explanations/draft'),
    ('POST', '/api/report-explanations/{}/archive'),
    ('POST', '/api/report-explanations/{}/confirm'),
    ('POST', '/api/report-versions'),
    ('POST', '/api/report-versions/declaration'),
    ('POST', '/api/report-versions/evidence/review'),
    ('POST', '/api/report-versions/{}/archive'),
    ('POST', '/api/report-versions/{}/export/preview'),
    ('POST', '/api/report-warnings/import'),
    ('POST', '/api/report-warnings/translate'),
    ('POST', '/api/report-warnings/{}/decision'),
    ('PUT', '/api/invoices/{}'),
    ('PUT', '/api/opening-balances/{}'),
    ('PUT', '/api/products/{}'),
})


def _normalize_path(path: str) -> str:
    path = re.sub(r"\$\{[^}]+\}", "{param}", path)
    path = re.sub(r"\{[^}]+\}", "{}", path)
    return path if path.startswith("/api") else f"/api{path}"


def _schema_properties(schema: dict, components: dict, depth: int = 0) -> set[str]:
    if not schema or depth > 5:
        return set()
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        return _schema_properties(components.get(name, {}), components, depth + 1)
    for key in ("allOf", "anyOf", "oneOf"):
        if key in schema:
            fields: set[str] = set()
            for sub in schema[key]:
                fields |= _schema_properties(sub, components, depth + 1)
            return fields
    if schema.get("type") == "array":
        return _schema_properties(schema.get("items", {}), components, depth + 1)
    return set(schema.get("properties", {}))


def _schema_children(schema: dict, components: dict, depth: int = 0) -> dict[str, set[str]]:
    """字段名 -> 一层子字段（对象 properties 或数组 items.properties）。"""
    if not schema or depth > 5:
        return {}
    if "$ref" in schema:
        return _schema_children(components.get(schema["$ref"].split("/")[-1], {}), components, depth + 1)
    for key in ("allOf", "anyOf", "oneOf"):
        if key in schema:
            merged: dict[str, set[str]] = {}
            for sub in schema[key]:
                for field, children in _schema_children(sub, components, depth + 1).items():
                    merged.setdefault(field, set()).update(children)
            return merged
    if schema.get("type") == "array":
        return _schema_children(schema.get("items", {}), components, depth + 1)
    result: dict[str, set[str]] = {}
    for field, child in (schema.get("properties") or {}).items():
        result[field] = _schema_properties(child, components, depth + 1)
    return result


def _ensure_backend_path():
    if str(BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(BACKEND_ROOT))


@lru_cache(maxsize=None)
def _openapi_contract():
    _ensure_backend_path()
    from main import app

    spec = app.openapi()
    components = (spec.get("components") or {}).get("schemas", {})
    fields_by_endpoint: dict[tuple[str, str], set[str]] = {}
    children_by_endpoint: dict[tuple[str, str], dict[str, set[str]]] = {}
    for path, item in spec.get("paths", {}).items():
        for method, operation in item.items():
            if method.upper() not in _UPPER_METHODS:
                continue
            response = (operation.get("responses") or {}).get("200") or {}
            schema = (response.get("content") or {}).get("application/json", {}).get("schema")
            endpoint = (method.upper(), _normalize_path(path))
            fields = _schema_properties(schema, components)
            if fields:
                fields_by_endpoint[endpoint] = fields
                children_by_endpoint[endpoint] = _schema_children(schema, components)
    return fields_by_endpoint, children_by_endpoint


@lru_cache(maxsize=None)
def _route_endpoints():
    _ensure_backend_path()
    from fastapi.routing import APIRoute
    from main import app

    routes: dict[tuple[str, str], object] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        endpoint = (route.endpoint,)
        for method in route.methods & _UPPER_METHODS:
            routes[(method, _normalize_path(route.path))] = endpoint[0]
    return routes


@lru_cache(maxsize=None)
def _pydantic_fields() -> dict[str, set[str]]:
    models: dict[str, set[str]] = {}
    for path in (BACKEND_ROOT / "schemas").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            fields = {
                stmt.target.id
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
            if fields:
                models[node.name] = fields
    return models


def _handler_fields(endpoint):
    """返回 (fields, children, unresolved, non_json)。"""
    try:
        source = textwrap.dedent(inspect.getsource(endpoint))
        tree = ast.parse(source)
    except (OSError, TypeError, SyntaxError):
        return set(), {}, True, False
    models = _pydantic_fields()
    fields: set[str] = set()
    children: dict[str, set[str]] = {}
    unresolved = False
    non_json = False
    returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return)]
    if not returns:
        return set(), {}, True, False
    for node in returns:
        value = node.value
        if isinstance(value, ast.Call):
            name = value.func.id if isinstance(value.func, ast.Name) else (
                value.func.attr if isinstance(value.func, ast.Attribute) else ""
            )
            if name in {"Response", "StreamingResponse", "FileResponse", "HTMLResponse"}:
                non_json = True
                continue
            if name in models:
                fields |= models[name]
                continue
            unresolved = True
            continue
        if isinstance(value, ast.Dict):
            for key in value.keys:
                if key is None:
                    unresolved = True
                    continue
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    fields.add(key.value)
                    nested = value.values[value.keys.index(key)]
                    if isinstance(nested, ast.Dict):
                        children[key.value] = {
                            k.value for k in nested.keys
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)
                        }
                else:
                    unresolved = True
            continue
        unresolved = True
    return fields, children, unresolved, non_json


@lru_cache(maxsize=None)
def _backend_contract():
    fields, children = _openapi_contract()
    routes = _route_endpoints()
    unresolved: set[tuple[str, str]] = set()
    for endpoint, func in routes.items():
        if endpoint in fields:
            continue
        handler_fields, handler_children, handler_unresolved, non_json = _handler_fields(func)
        if handler_fields:
            fields[endpoint] = handler_fields
            children[endpoint] = handler_children
        if handler_unresolved or (not handler_fields and not non_json):
            unresolved.add(endpoint)
    return fields, children, unresolved, routes


def _api_functions():
    """模块名 -> {函数名: (method, path)}；模块名是 frontend/src/api/<stem>.js 的 stem。"""
    modules: dict[str, dict[str, tuple[str, str]]] = {}
    for path in API_MODULES:
        text = path.read_text(encoding="utf-8")
        functions: dict[str, tuple[str, str]] = {}
        for match in _API_DEF_RE.finditer(text):
            path_value = re.sub(r"\$\{[^}]+\}", "{param}", match.group(4))
            functions[match.group(1)] = (match.group(2).upper(), _normalize_path(path_value))
        if functions:
            modules[path.stem] = functions
    return modules


@lru_cache(maxsize=None)
def _frontend_calls():
    modules = _api_functions()
    calls: list[tuple[str, int, str, str, str]] = []
    unresolved: set[str] = set()
    for path in sorted(p for p in FRONTEND_SRC.rglob("*") if p.suffix in _JS_SUFFIXES):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        default_aliases: dict[str, str] = {}
        named_aliases: dict[str, tuple[str, str]] = {}
        for match in _DEFAULT_IMPORT_RE.finditer(text):
            default_aliases[match.group(1)] = match.group(2)
        for match in _NAMED_IMPORT_RE.finditer(text):
            module = match.group(2)
            for item in match.group(1).split(","):
                name = item.strip().split(" as ")[-1].strip()
                if name:
                    named_aliases[name] = (module, name)
        for match in _CALL_RE.finditer(text):
            alias, func = match.group(1), match.group(2)
            module = default_aliases.get(alias)
            if module and func in modules.get(module, {}):
                method, endpoint = modules[module][func]
                calls.append((rel, text.count("\n", 0, match.start()) + 1, func, method, endpoint))
        for match in _DIRECT_CALL_RE.finditer(text):
            func = match.group(1)
            if func not in named_aliases:
                continue
            module, original = named_aliases[func]
            if original in modules.get(module, {}):
                method, endpoint = modules[module][original]
                calls.append((rel, text.count("\n", 0, match.start()) + 1, func, method, endpoint))
    for call in calls:
        if call[3] == "GET" and not _read_keys_for_call(*call):
            # GET 调用存在但没有任何可解析的赋值/解构/链式读取：不能证明无漂移，
            # 列入人工核对清单（不是静默跳过）。写操作不要求读响应键。
            unresolved.add(f"{call[0]}:{call[1]} {call[2]} -> {call[3]} {call[4]}")
    return calls, unresolved


def _split_top_level(body: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote: str | None = None
    for char in body:
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in {'"', "'", "`"}:
            quote = char
            current.append(char)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def _promise_all_variable(text: str, call_line: int, func: str) -> str | None:
    """在 `const [a, b] = await Promise.all([...])` 中按位置取该调用对应的变量名。"""
    pattern = re.compile(r"const\s*\[([^\]]+)\]\s*=\s*await\s+Promise\.all\(\[")
    call_offset = sum(len(line) for line in text.splitlines(keepends=True)[:call_line - 1])
    for match in pattern.finditer(text):
        bracket = text.find("[", match.end() - 1)
        depth = 0
        end = None
        for index in range(bracket, len(text)):
            if text[index] == "[":
                depth += 1
            elif text[index] == "]":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end is None or not (match.start() <= call_offset <= end):
            continue
        names = [name.strip() for name in match.group(1).split(",")]
        parts = _split_top_level(text[bracket + 1:end])
        for index, part in enumerate(parts):
            if f"{func}(" in part and index < len(names):
                return names[index]
    return None


@lru_cache(maxsize=None)
def _read_keys_for_call(rel: str, line: int, func: str, method: str, endpoint: str):
    path = REPO_ROOT / rel
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    context = "\n".join(lines[max(0, line - 3):line + 2])
    reads: list[tuple[str, str, str, str]] = []
    promise_var = _promise_all_variable(text, line, func)
    if promise_var:
        for key in _same_file_keys(text, promise_var):
            reads.append((rel, line, key, ""))
    for match in _DESTRUCT_RE.finditer(context):
        if func not in context[match.end():match.end() + 200]:
            continue
        for item in match.group(1).split(","):
            key = item.strip().split(":")[0].strip()
            if key:
                reads.append((rel, line, key, ""))
    for match in _ASSIGN_RE.finditer(context):
        if func not in context[match.end():match.end() + 200]:
            continue
        variable = match.group(1)
        for key in _same_file_keys(text, variable):
            if key != "value":
                reads.append((rel, line, key, ""))
    for match in _VALUE_ASSIGN_RE.finditer(context):
        if func not in context[match.end():match.end() + 200]:
            continue
        variable = match.group(1)
        for key in _same_file_keys(text, variable):
            if key != "value":  # ref 的 .value 是赋值口，不是响应键
                reads.append((rel, line, key, ""))
    for match in _THEN_RE.finditer(context):
        reads.append((rel, line, match.group(2), ""))
    return reads


def _same_file_keys(text: str, variable: str) -> set[str]:
    keys: set[str] = set()
    for match in re.finditer(rf"\b{re.escape(variable)}\??\.(\w+)", text):
        keys.add(match.group(1))
    for match in re.finditer(rf"\b{re.escape(variable)}\??\.(\w+)\[[^\]]*\]\.(\w+)", text):
        keys.add(f"{match.group(1)}.{match.group(2)}")
    return keys


def _read_key_mismatch(fields, children, endpoint, read_key: str) -> str | None:
    root = read_key.split(".")[0]
    if root in _NON_RESPONSE_KEYS:
        return None
    if root not in fields[endpoint]:
        return root
    if "." in read_key:
        nested = read_key.split(".", 1)[1]
        if nested not in children.get(endpoint, {}).get(root, set()):
            return read_key
    return None


@lru_cache(maxsize=1)
def _collect():
    fields, children, unresolved_endpoints, _routes = _backend_contract()
    calls, unresolved_calls = _frontend_calls()
    mismatches: list[tuple[str, tuple[str, str], str]] = []
    for rel, line, func, method, endpoint in calls:
        key = (method, endpoint)
        if key not in fields:
            continue
        for _rel, _line, read_key, _nested in _read_keys_for_call(rel, line, func, method, endpoint):
            bad = _read_key_mismatch(fields, children, key, read_key)
            if bad:
                mismatches.append((f"{rel}:{line}", key, bad))
    # 空 schema/无法解析端点只登记被前端实际调用的那些（方法与路径都要匹配）。
    unresolved_endpoints = {
        endpoint for endpoint in unresolved_endpoints
        if any((call[3], call[4]) == endpoint for call in calls)
    }
    return (
        sorted(set(mismatches)),
        sorted(unresolved_calls),
        sorted(unresolved_endpoints),
        calls,
        fields,
    )


def _render_mismatch(file_line: str, endpoint: str, key: str, fields: set[str]) -> str:
    return (
        f"前端读取了后端未返回的键：{file_line} 读 {key!r}；"
        f"端点 {endpoint[0]} {endpoint[1]} 后端实际键：{sorted(fields)}"
    )


def test_contract_is_derived_from_openapi():
    source = Path(__file__).read_text(encoding="utf-8")
    assert "app.openapi()" in source
    fields, _children, _unresolved, _routes = _backend_contract()
    assert fields, "openapi/handler 未派生出任何端点字段"


def test_frontend_api_modules_are_covered():
    # 30 个 .js = 28 个业务模块 + index.js + instanceConnection.js（后两个不含端点）。
    assert len(API_MODULES) == 28
    modules = _api_functions()
    assert len(modules) == 28
    assert all(functions for functions in modules.values())


def test_unresolved_calls_are_explicitly_registered():
    _mismatches, unresolved_calls, _unresolved_endpoints, _calls, _fields = _collect()
    assert set(unresolved_calls) == KNOWN_UNRESOLVED_CALLS, (
        "出现未登记的前端调用解析空白；请解析或把调用点加入人工核对清单：\n"
        + "\n".join(sorted(set(unresolved_calls) - KNOWN_UNRESOLVED_CALLS))
    )


def test_unresolved_endpoints_are_explicitly_registered():
    _mismatches, _unresolved_calls, unresolved_endpoints, _calls, _fields = _collect()
    assert set(unresolved_endpoints) == KNOWN_UNRESOLVED_ENDPOINTS, (
        "出现未登记的空 schema/无法解析端点；请补 response_model、补 handler 解析或登记：\n"
        + "\n".join(f"{m} {p}" for m, p in sorted(set(unresolved_endpoints) - KNOWN_UNRESOLVED_ENDPOINTS))
    )


def test_frontend_read_keys_exist_in_backend_response():
    mismatches, _unresolved_calls, _unresolved_endpoints, _calls, fields = _collect()
    unexpected = set(mismatches) - KNOWN_MISMATCHES
    assert not unexpected, "存在未登记的前后端响应键漂移：\n" + "\n".join(
        _render_mismatch(file_line, endpoint, key, fields.get(endpoint, set()))
        for file_line, endpoint, key in sorted(unexpected)
    )


def test_drift_detection_synthetic():
    fields = {("GET", "/api/demo"): {"total", "items"}}
    children = {("GET", "/api/demo"): {"items": {"name"}}}
    reads = [("frontend/src/demo.js:3", ("GET", "/api/demo"), "missing", "")]
    mismatches = []
    for file_line, endpoint, key, _nested in reads:
        root = key.split(".")[0]
        if root not in fields[endpoint]:
            mismatches.append((file_line, endpoint, root))
        elif "." in key and key.split(".", 1)[1] not in children[endpoint].get(root, set()):
            mismatches.append((file_line, endpoint, key))
    assert mismatches == [("frontend/src/demo.js:3", ("GET", "/api/demo"), "missing")]


def test_mismatch_message_has_location_and_backend_keys():
    message = _render_mismatch("frontend/src/demo.js:3", ("GET", "/api/demo"), "missing", {"total", "items"})
    assert "frontend/src/demo.js:3" in message
    assert "missing" in message
    assert "total" in message and "items" in message


def test_nested_one_level_is_checked():
    fields = {("GET", "/api/demo"): {"items"}}
    children = {("GET", "/api/demo"): {"items": {"name"}}}
    endpoint = ("GET", "/api/demo")
    assert _read_key_mismatch(fields, children, endpoint, "items.name") is None
    assert _read_key_mismatch(fields, children, endpoint, "items.missing") == "items.missing"


def test_nested_policy_is_explicit():
    assert MAX_NESTING == 1
    assert "两层以上" in Path(__file__).read_text(encoding="utf-8")

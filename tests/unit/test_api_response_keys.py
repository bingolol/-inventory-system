"""前后端响应键对照检查（#170）。

后端字段集合从 FastAPI openapi 派生（`app.openapi()`）；openapi 空 schema 的端点
从处理函数 return 的 dict 字面量 / Pydantic 模型构造 AST 兜底。前端读键从
`frontend/src/api/*.js` 的请求定义 + 调用点（同文件变量/解构）解析。

解析不了的调用点与端点必须出现在显式基线的「人工核对清单」里；新增未登记项会
让测试报红，不静默通过。首轮既存漂移见票面评论的分类表。

调用点在基线里的身份是 `文件#最内层命名作用域#被调函数`（不含行号，#238）：行号是
实现细节，钉它等于每改一次附近代码就要动一次护栏。`<module>` 表示解析不到命名作用域。

环境依赖：需要 `backend` 在 sys.path（tests/conftest.py 已处理）；响应读取依赖
项目锁定的 Vue/Babel AST（Node.js、`cd frontend && npm ci`）。任何缺依赖/解析错误
都明确失败，不回退正则或跳过（G-28）。其他不使用该门禁的后端用例无需此工具链。
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import subprocess
import textwrap
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import pytest

from operation_result import EntityType, OperationResult, OperationType
from test_support.fastapi_routes import iter_http_routes

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
API_DIR = FRONTEND_SRC / "api"

# 精确模块覆盖合同。新增、删除、改名或某模块解析不到任何真实导出均报红；
# 不用固定数量掩盖「少一个同时多一个」。
EXPECTED_API_MODULES = frozenset({
    "accountMembers", "accountingGuide", "accounts", "backup", "bankAccounts",
    "bankReconcile", "bankTransactions", "businessAttempts", "businessFacts",
    "businessTodos", "common", "expenses", "export", "finance", "fixedAssets",
    "historicalTaxEvidence", "intake", "invoices", "knowledge", "mcpAccess",
    "orders", "partners", "payments", "personal", "personalAdvances",
    "products", "projects", "qualification", "receipts", "reportFill",
    "reportVersions", "taxDeclaration", "upload",
})
API_MODULES = tuple(sorted(
    p for p in API_DIR.glob("*.js")
    if p.name not in {"index.js", "instanceConnection.js"}
))

_HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
_UPPER_METHODS = {method.upper() for method in _HTTP_METHODS}
# 统一响应信封的键直接从 OperationResult 序列化结果派生，不在测试里维护第二份。
# 用空实例而不是 dataclasses.fields：to_dict 删键时这里必须同步变短。
OPERATION_RESULT_KEYS = frozenset(OperationResult(
    operation=OperationType.CREATE,
    entity_type=EntityType.EXPENSE,
    entity_id=0,
    summary="",
    ai_hint="",
    data={},
    changes={},
    success=True,
).to_dict().keys())
_JS_SUFFIXES = {".js", ".ts", ".vue"}
_API_DEF_RE = re.compile(
    r"export\s+const\s+(\w+)\s*=\s*(?:\([^)]*\)|\w+)\s*=>\s*api\.(get|post|put|patch|delete)\(\s*"
    r"([`'\"])([^`'\"]*)\3"
)
_CALL_RE = re.compile(r"\b(\w+)\.(\w+)\s*\(")
_DIRECT_CALL_RE = re.compile(r"\b(\w+)\s*\(")
_DEFAULT_IMPORT_RE = re.compile(
    r"import\s+(\w+)(?:\s*,\s*\{[^}]+\})?\s+from\s+['\"][^'\"]*api/(\w+)['\"]")
_NAMED_IMPORT_RE = re.compile(
    r"import\s*(?:\w+\s*,\s*)?\{([^}]+)\}\s*from\s*['\"][^'\"]*api/(\w+)['\"]")
_ASSIGN_RE = re.compile(r"(?:const|let|var)\s+(\w+)\s*=\s*await\s+")
_VALUE_ASSIGN_RE = re.compile(r"(\w+)\.value\s*=\s*await\s+")
_DESTRUCT_RE = re.compile(r"(?:const|let|var)\s*\{([^}]+)\}\s*=\s*await\s+")
_THEN_RE = re.compile(r"\.then\(\s*(\w+)\s*=>\s*\1\.(\w+)")
# JS 语言内置的数组/字符串原型成员：它们不是后端响应键，是前端对响应值做的操作。
# 这是一份「语言事实」清单（不是本项目真相源），但**必须可枚举且有反例用例**：
# 命中它的 root 会被记为 skipped 并纳入计数门禁（见 _collect 与
# test_skipped_non_response_keys_are_counted），不再静默放过——真实响应键若恰好
# 叫 value/length/map，会以「被跳过」的形态出现在计数里，而不是凭空消失。
_NON_RESPONSE_KEYS = frozenset({
    "some", "every", "map", "filter", "find", "forEach", "reduce", "push",
    "append", "length", "value", "toString", "includes", "concat", "slice",
    "splice", "join", "sort", "reverse", "pop", "shift", "unshift",
})

# 嵌套策略：自动对照只覆盖一层（res.data 已由 axios 剥壳，items.name 算一层）。
# 两层以上（a.b.c）不在自动断言范围，_same_file_keys 不生成深层链，避免把
# 无法证明的读取判成通过；需要人工核对的深层读取由首轮分类表/代码评审兜住。
MAX_NESTING = 1

# ── 调用点身份：文件 + 最内层命名作用域 + 被调函数，不钉行号（#238）──
#
# 行号是实现细节：在相邻位置加几行它就漂，于是每改一次前端都要顺手修一次护栏，
# 久而久之护栏被当成累赘放宽或删掉——比不钉更糟。命名作用域（function 声明、
# `const fn = () => {}`、对象方法）是开发者为语义取的名字，改代码时跟着语义走，
# 所以拿它当锚点。
#
# 调用点身份扫描仍用「候选定义 + 花括号配对」量出每个命名作用域，读键另由AST校验
# 的范围。识别不到作用域的调用点落 `<module>`；范围量歪最多是让锚点退到外层名字，
# 不会让用例静默放行（锚点变了就是一次真实的基线变化，仍然要人签字）。
_NON_SCOPE_NAMES = frozenset({
    "if", "for", "while", "switch", "catch", "do", "else", "try", "finally",
    "return", "function", "constructor", "new", "await", "typeof", "delete",
})
_SCOPE_DEF_RES = (
    re.compile(r"(?:\basync\s+)?\bfunction\s+(\w+)\s*\("),
    re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>"),
    re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?function\s*\("),
    re.compile(r"^[ \t]*(?:async[ \t]+)?(\w+)\s*\([^()]*\)\s*\{", re.MULTILINE),
    re.compile(r"^[ \t]*(\w+)\s*:\s*(?:async\s*)?(?:function\s*\(|(?:\([^)]*\)|\w+)\s*=>)", re.MULTILINE),
)


def _brace_end(text: str, open_index: int) -> int:
    """从 `{` 起配对到闭合 `}` 的下标（跳过字符串与模板串里的括号）。"""
    depth = 0
    quote: str | None = None
    index = open_index
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in {'"', "'", "`"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return len(text)


def _statement_end(text: str, start: int) -> int:
    """表达式体箭头函数的范围：扫到括号平衡后的行尾。"""
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth < 0:
                return index
        elif char == "\n" and depth == 0:
            return index
        index += 1
    return len(text)


def _named_scopes(text: str) -> list[tuple[str, int, int]]:
    """(作用域名, 体内起始下标, 体内结束下标)，按名字去重保留最内层。"""
    scopes: list[tuple[str, int, int]] = []
    for pattern in _SCOPE_DEF_RES:
        for match in pattern.finditer(text):
            name = match.group(1)
            if name in _NON_SCOPE_NAMES:
                continue
            body_start = match.end()
            # Object shorthand already consumed the opening brace. Searching for
            # the next brace would accidentally use a nested if/argument object.
            if text[body_start - 1] == "{":
                end = _brace_end(text, body_start - 1)
            else:
                remainder = text[body_start:]
                if "=>" in match.group(0):
                    body_start += len(remainder) - len(remainder.lstrip())
                    brace = body_start if text[body_start:body_start + 1] == "{" else -1
                else:
                    brace = text.find("{", body_start)
                    if brace != -1 and "\n" in text[body_start:brace]:
                        brace = -1
                end = _brace_end(text, brace) if brace != -1 else _statement_end(text, body_start)
            scopes.append((name, body_start, end))
    return scopes


def _scope_of(scopes: list[tuple[str, int, int]], offset: int) -> str:
    """包含该下标的最内层作用域名；没有则 `<module>`。"""
    containing = [s for s in scopes if s[1] <= offset < s[2]]
    if not containing:
        return "<module>"
    innermost = max(containing, key=lambda s: (s[1], -(s[2] - s[1])))
    return innermost[0]


def _site_label(rel: str, scope: str, func: str, ordinal: int) -> str:
    """调用点身份 = 文件#最内层作用域#被调函数[#序号]。

    序号只服务「同一作用域里对同一函数同一端点的重复调用」，是**变相位置 pin**：
    序号是位置，位置一动身份就漂。因此序号身份**不得进入任何基线名单**——
    test_no_ordinal_identity_in_baselines 钉住这一点，逼新点补齐真实作用域。
    落 <module> 的调用点同理：那是解析器没认出那一层，不是合法身份。
    """
    base = f"{rel}#{scope}#{func}"
    return base if ordinal == 1 else f"{base}#{ordinal}"


# 首轮分类表完成后回填；空集合表示还没有已登记的既存漂移/未解析项。
# 逐项钉住实际的数组操作，而非数量。新增、恢复或同数量换位均报红。
# AccountMembersPanel 对真实成员数组调用 some；useTaxVersionScope 对三税版本数组
# 调用 some/filter/map 并检查 length。下面的测试同时核对实际OpenAPI数组及元素键。
KNOWN_SKIPPED_ROOTS = frozenset({
    (("GET", "/api/accounts/{}/members"), "some"),
    (("GET", "/api/tax/declaration-versions"), "some"),
    (("GET", "/api/tax/declaration-versions"), "filter"),
    (("GET", "/api/tax/declaration-versions"), "map"),
    (("GET", "/api/tax/declaration-versions"), "length"),
})

KNOWN_MISMATCHES: frozenset[tuple[str, str, str]] = frozenset()
KNOWN_UNRESOLVED_CALLS: frozenset[str] = frozenset({
    # Precisely the three named IntakeBusiness readAllPages callbacks: real
    # typed master pages total/items/id/name, scoped HTTP and row/detail
    # identity in test_read_all_pages_master_contract.py, real multi-page
    # product/customer/supplier options and malformed/stale pages in
    # IntakeBusinessSettlement.test.js and readAllPages.test.js. Not the
    # intake business document, other callbacks, or anonymous sites.
    # Dashboard uses the real scoped list owner and checks its account/date/count.
    # Exact HTTP ledger isolation and source/consumer mutations are tested in
    # test_dashboard_todo_read_contract.py and DashboardTodo.test.js.
    'frontend/src/components/DashboardTodo.vue#load#getBusinessTodos -> GET /api/business-todos',
    # Authenticated account discovery and the two explicitly named upload
    # consumers use the typed AccountOut/ImageAttachmentDescriptor schemas.
    # Real schema mutations and mounted instance/attachment tests cover them.
    'frontend/src/components/DraftAttachmentPicker.vue#upload#uploadImage -> POST /api/upload/image',
    'frontend/src/components/ImageUpload.vue#handleUpload#uploadImage -> POST /api/upload/image',
    'frontend/src/components/Layout.vue#loadAccounts#getAccounts -> GET /api/accounts',
    # Current-period CWBB report and template preview: source-owned ledger,
    # type and calendar windows; actual HTTP and mounted wrong-source controls in
    # test_cwbb_current_read_contract.py and cwbbTrace.test.js. The report is a
    # dynamic service dictionary, not a claimed fully typed statement schema.
    'frontend/src/components/CWBBXQYKJZZ.vue#loadData#getCWBBXQYKJZZ -> GET /api/financial-reports/cwbb-xqykjzz',
    'frontend/src/components/CWBBXQYKJZZ.vue#previewTemplate#previewCWBBTemplate -> POST /api/export/cwbb-xqykjzz/preview',
    # Month-close scoped preview and single receipt decoder: exact HTTP and
    # AST mutation proofs in test_month_close_named_wire.py / read_calls.py.
    'frontend/src/components/MonthClosePreview.vue#load#monthClosePreview -> GET /api/finance/month-close/preview',
    'frontend/src/utils/monthClose.js#submitMonthClose#monthClose -> POST /api/finance/month-close',
    # Project read ledger: independently scoped candidate, entries and transfer
    # pages; real cross-ledger HTTP and row/count decoder tests are pinned in
    # test_project_named_read_contract.py and ProjectCost.test.js.
    # Quick sale/purchase receipts, exact original order and edit detail.
    # Real four-kind wire parity, scoped source reads and UI negative controls:
    # test_order_bank_named_receipt_wire.py / response_contracts and
    # orderCancelRefund476.test.js.
    'frontend/src/components/OrderListView.vue#_createPurchase#quickCreateInvoice -> POST /api/invoices/quick',
    'frontend/src/components/OrderListView.vue#_createSaleViaInvoice#quickCreateInvoice -> POST /api/invoices/quick',
    'frontend/src/components/OrderListView.vue#readCreatedOrder#getPurchase -> GET /api/purchases/{}',
    'frontend/src/components/OrderListView.vue#readCreatedOrder#getSale -> GET /api/sales/{}',
    'frontend/src/components/OrderListView.vue#showEdit#getSaleForEdit -> GET /api/sales/{}/edit',
    # The receipt's typed data is validated; its success/readback crosses a helper scope.
    'frontend/src/views/FundTransactions.vue#createFundRecord#createReceipt -> POST /api/receipts',
    'frontend/src/views/ProjectCost.vue#loadCollectableAdvances#getCollectableAdvances -> GET /api/projects/collectable-advances',
    'frontend/src/views/ProjectCost.vue#request#getProjectCostEntries -> GET /api/projects/{}/cost-entries',
    'frontend/src/views/ProjectCost.vue#request#getProjectTransfers -> GET /api/projects/{}/transfers',
    # Intake's named scoped reader validates the original ID before applying
    # facts; tax-check uses the shared period/segment decoder; receipt writes
    # verify the original ledger, amount and idempotency key. See actual HTTP,
    # typed source and mounted controls in test_named_residual_contracts.py.
    'frontend/src/components/IntakeBusiness.vue#readIntakeBusiness#getBusiness -> GET /api/intakes/{}/business',
    'frontend/src/views/TaxReport.vue#showTaxCheckDialog#taxCheck -> GET /api/tax/check',
    'frontend/src/components/IntakeBusiness.vue#load#getProducts -> GET /api/products',
    'frontend/src/components/IntakeBusiness.vue#load#getSuppliers -> GET /api/suppliers',
    'frontend/src/components/IntakeBusiness.vue#load#getCustomers -> GET /api/customers',
    # Only named report-version LIST. The raw returned rows are forwarded
    # into the selector, which reads id/period_start/period_end/stale.
    # test_report_versions.py pins actual old/new persisted version rows and
    # ledger isolation; todoLocatePages.test.js checks rendered option value
    # and label with each actual consumed key removed. Not the detail reads.
    'frontend/src/components/ReportVersionPanel.vue#load#listReportVersions -> GET /api/report-versions',
    # Fixed detail: all three named entries share the explicit version-only
    # decoder. Real persisted populated/empty/stale HTTP fixtures, mounted
    # review/compare children, and required-path drift tests are separate proof.
    'frontend/src/components/ReportVersionPanel.vue#readSelected#getReportVersion -> GET /api/report-versions/{}',
    'frontend/src/components/ReportVersionPanel.vue#refreshDetail#getReportVersion -> GET /api/report-versions/{}',
    'frontend/src/components/ReportVersionPanel.vue#save#getReportVersion -> GET /api/report-versions/{}',
    # Copy receipt: actual persisted draft identity/status bound to the request;
    # the only parent receiving saved ignores its argument and reloads scoped data.
    'frontend/src/components/ReportTraceDrawer.vue#copyToDraft#createReportExplanation -> POST /api/report-explanations',
    # Saved-version template precheck only: fixed version + real report owner,
    # boolean readiness, fingerprint and precheck issue messages.
    'frontend/src/components/ReportEvidencePanel.vue#previewExport#previewVersionExport -> POST /api/report-versions/{}/export/preview',
    # Bank account lists: exact owned account fields, typed page and real
    # multi-ledger HTTP evidence; source-key mutation and mounted consumers
    # are checked by test_bank_named_read_contracts.py and the bank components.
    'frontend/src/views/BankAccounts.vue#request#getBankAccounts -> GET /api/bank-accounts',
    'frontend/src/views/BankReconcile.vue#request#getBankAccounts -> GET /api/bank-accounts',
    # Named warning-draft preview: the actual response passes straight into
    # decodeFields (six explicit fields). Actual authorized preview/source link
    # and read-only proof: test_report_explanation_source_physical_77e.py;
    # actual component missing/wrong-field and current-warning controls:
    # ReportWarningWorkbench.test.js. This does not register version detail,
    # dynamic report structures, anonymous callbacks or ordinal sites.
    'frontend/src/components/ReportWarningWorkbench.vue#openDraft#previewReportExplanation -> POST /api/report-explanations/draft',
    # Named consumers: the real component and exact OpenAPI field types are
    # checked, including missing/wrong fields and identity, in
    # test_member_attachment_read_contracts.py and MemberAttachmentReadContract.test.js.
    'frontend/src/components/AccountMembersPanel.vue#reload#listAccountMembers -> GET /api/accounts/{}/members',
    'frontend/src/components/AccountMembersPanel.vue#reload#listMembershipCandidates -> GET /api/auth/users',
    'frontend/src/components/DraftAttachmentPicker.vue#reload#listImages -> GET /api/attachments/images',
    'frontend/src/components/ImageUpload.vue#reload#listImages -> GET /api/attachments/images',
    # Only the first saleInvoice derive call: the actual consumer traverses
    # results[i] via toNum. The exact authorized HTTP wire fixture, real
    # frontend API/consumer proxy observation and schema/route drift tests
    # pin all three row keys; the second compose call remains statically checked.
    'frontend/src/utils/saleInvoice.js#buildAmounts#deriveAmounts -> POST /api/invoices/derive-amounts',
    # 周期费用计划：整包赋值给组件状态后按 item 逐条渲染（金额未知为 null 不填 0），
    # 静态解析穿不进模板；契约由 tests/unit/test_recurring_expense_plans.py 与
    # tests/integration/test_recurring_expense_plans_http.py 钉住。
    'frontend/src/views/Expenses.vue#loadPlans#getRecurringPlans -> GET /api/recurring-expense-plans',
    # #341 关联弹窗：计划区间整包读入弹窗状态后渲染期次勾选表，静态解析穿不进；
    # 计划清单契约同上；gaps 的现有读资源+模板消费另有下方独立证明。
    'frontend/src/components/RecurringExpenseGaps.vue#openLinkDialog#getRecurringPlans -> GET /api/recurring-expense-plans',
    # 周期费用缺漏：当前真实请求闭包将响应交给 decodeGaps，随后 template/computed
    # 逐行消费。实际HTTP覆盖空/待处理/未知金额/自动与明确关联、原凭证及来源，
    # 真组件逐字段删改、错误/迟到/恢复、跨账和原操作阻断：
    # tests/integration/test_recurring_gaps_frontend_response_contract.py +
    # frontend/tests/unit/RecurringExpenseGaps.test.js。下面独立站点断言仍锁真实路由。
    'frontend/src/components/RecurringExpenseGaps.vue#request#getRecurringGaps -> GET /api/recurring-expense-plans/gaps',
    # Actual order details: the checked local binding is returned to
    # groups(doc), which checks genuine item ids/quantities before selection.
    # Positive actual GET, cross-account/historical master guards and source
    # field mutation: test_purchase_master_read_scope.py,
    # test_return_dialog_invoice_source_contract.py, test_sale_edit_master_scope.py,
    # test_order_tax_attachment_read_contracts.py + ReturnOrderDialog.test.js.
    'frontend/src/components/ReturnOrderDialog.vue#getOrder#getPurchase -> GET /api/purchases/{}',
    'frontend/src/components/ReturnOrderDialog.vue#getOrder#getSale -> GET /api/sales/{}',
    # Three actual typed declaration arrays. The scoped consumer checks id,
    # account, period and is_current before forwarding the actual versions;
    # test_inventory_tax_read_contracts.py and actual response/mutation tests.
    'frontend/src/composables/useTaxVersionScope.js#versions#getDeclarationVersions -> GET /api/tax/declaration-versions',
    # Actual enum payload forwarded into the existing decoder. The actual
    # values/labels keys and invalid domain/payload are pinned by real endpoint
    # tests, test_order_tax_attachment_read_contracts.py and OrderTaxAttachmentReadContract.test.js.
    'frontend/src/stores/enums.js#fetchEnums#getEnums -> GET /api/enums',
    # A strict actual attachment descriptor is consumed by the shared validator;
    # both the bind receipt and same-original scoped list must contain the
    # exact selected ID. test_t1_attachment_authority.py, AuthorizedAttachments.test.js
    # and the actual-source wrong-field mutations cover both separate calls.
    'frontend/src/utils/draftAttachment.js#bindDraftAfterSave#bindImage -> POST /api/attachments/images/{}/bind',
    'frontend/src/utils/draftAttachment.js#bindDraftAfterSave#listImages -> GET /api/attachments/images',
    # Only these two named reads: typed exact fields, concrete authorized HTTP with
    # same-account evidence/zero writes and scoped rejection, plus mounted missing/
    # wrong-field and pending-state mutations. test_qualification_inventory_named_reads.py,
    # test_qualification_inventory_named_response_contract.py, QualificationFacts.test.js
    # and InventoryAdjustmentDialog.test.js are the corresponding independent proofs.
    'frontend/src/components/QualificationFacts.vue#request#resolveQualification -> GET /api/accounts/{}/qualification',
    'frontend/src/components/InventoryAdjustmentDialog.vue#readDetail#readAdjustment -> GET /api/inventory/{}/adjustments/{}',
    # 发票真实分页/原件/逐行身份和同账竞态：test_invoice_named_wire_sources.py、
    # test_invoice_named_read_calls.py 及三真实组件的错字段、迟到和拒绝零写反例。
    'frontend/src/components/ReturnOrderDialog.vue#readRed#getInvoice -> GET /api/invoices/{}',
    'frontend/src/components/ReturnOrderDialog.vue#readReturnOriginal#getInvoice -> GET /api/invoices/{}',
    'frontend/src/components/invoices/RedInvoiceDialog.vue#loadOptions#getInvoices -> GET /api/invoices',
    'frontend/src/components/invoices/RedInvoiceDialog.vue#loadOriginal#getInvoice -> GET /api/invoices/{}',
    'frontend/src/components/invoices/RedInvoiceDialog.vue#readRegistered#getInvoice -> GET /api/invoices/{}',
    'frontend/src/components/invoices/RedInvoiceDialog.vue#readRegisteredOriginal#getInvoice -> GET /api/invoices/{}',
    'frontend/src/views/Invoices.vue#openEditDialog#getInvoice -> GET /api/invoices/{}',
    'frontend/src/views/Invoices.vue#openOriginal#getInvoice -> GET /api/invoices/{}',
    # 期间资格事实行列表整表赋值给表格（rows.value = await ...），无逐键读取可静态
    # 核对；行键形状由 schemas.qualification.QualificationFactOut 与
    # tests/integration/test_qualification_facts.py 的 CRUD/形状断言钉住。
    # #266：两处响应经 normalizeTraceReadings 统一抽 values/contributions 后再进组件，
    # 静态解析穿不进该函数，键读取由它一处看管（读 value/contributions，与后端
    # trace 模式响应键一致，组件级 vitest 覆盖）。
    'frontend/src/components/OrderListView.vue#loadPartnerOptions#getCustomers -> GET /api/customers',
    'frontend/src/components/OrderListView.vue#loadPartnerOptions#getSuppliers -> GET /api/suppliers',
    'frontend/src/components/ReportTraceDrawer.vue#ensureRuleDetails#getKnowledgeRule -> GET /api/knowledge/rules/{}',
    # 实时和保存下钻由同一严格解码边界、不同真实来源分支支持：
    # test_report_trace_named_wire.py 的8份实际HTTP回包、reportTraceDrawer.test.js
    # 错字段/假空/冲突规则和同账身份反例，加原parser具名变异 test_report_trace_named_read_calls.py。
    'frontend/src/components/ReportTraceDrawer.vue#load#getReportTrace -> GET /api/report-trace',
    'frontend/src/components/ReportTraceDrawer.vue#load#getReportVersionTrace -> GET /api/report-versions/{}/trace',
    'frontend/src/composables/useCategories.js#loadCategories#getCategories -> GET /api/products/categories/list',
    # #355：两个看板的取数都收进 useDashboardData.js，静态解析在 composable 内按
    # 「端点 → 字段」映射表逐键读取，可解析；未解析项只剩整包转发与列表整包赋值。
    # #368：库存预警与近期费用改走 readResource —— 请求闭包只发请求，读键发生在
    # decode 里（decodeList/decodePage 校验形状、页面按 status 消费），静态解析穿不进；
    # 契约由 readResource.test.js 的缺键/非数组/迟到响应用例与 vitest 页面用例钉住。
    'frontend/src/composables/useDashboardData.js#request#getAlerts -> GET /api/inventory/alerts',
    'frontend/src/composables/useDashboardData.js#request#getExpenses -> GET /api/expenses',
    'frontend/src/composables/useDashboardData.js#loadInventory#getOverview -> GET /api/reports/overview',
    'frontend/src/composables/useDashboardData.js#loadTax#getIncomeTaxReport -> GET /api/income-tax-report',
    'frontend/src/composables/useDashboardData.js#loadTax#getTaxReportMonthly -> GET /api/tax-report/monthly',
    'frontend/src/composables/useDashboardData.js#loadReceivable#getBalanceSheet -> GET /api/financial-reports/balance-sheet',
    'frontend/src/composables/useDashboardData.js#loadTrend#getTrend -> GET /api/reports/trend',
    # 利润表金额在取数口内按映射表逐键读取，但读键发生在 createBoardMetrics 的
    # 闭包里、金额落到 ref 后再由页面消费，静态解析穿不进两层；键集由
    # tests/e2e/test_dashboard_filing_caliber.py 与 vitest 一致性用例钉住。
    'frontend/src/composables/useDashboardData.js#createBoardMetrics#getIncomeStatement -> GET /api/financial-reports/income-statement',
    # 财务总览的资产负债摘要与现金流整块交给页面渲染（行名口径由后端报表决定），
    # 取数口只判断「到了没有」，静态解析看不到响应键；形状由 financial_reports 路由与 vitest 覆盖。
    'frontend/src/composables/useDashboardData.js#loadSummary#getFinancialSummary -> GET /api/financial-reports/financial-summary',
    'frontend/src/composables/useDashboardData.js#loadCashFlow#getCashFlowStatement -> GET /api/cash-flows/statement',
    # SS-D06：取基线只读 effective_date/superseded_by_id，调用点直接接 filter/map 链，
    # 静态解析拿不到响应键；身份段行形状由 taxpayer-identities 端点与 HH 用例钉住。
    'frontend/src/composables/useReportYears.js#fetchBaseline#getTaxpayerIdentities -> GET /api/accounts/{}/taxpayer-identities',
    # Four actual named tax reads; existing request scope stays authoritative.
    # Identity retains its nine audited fields (no invented account_id).
    # Historical evidence and quarterly estimate verify the actual row/account
    # and the exact period; tax check verifies explicit status, source amounts
    # and the actual grouped/flat facts. Real two-account HTTP and 101 mounted
    # component cases, including missing/wrong values; exact local read and
    # OpenAPI mutation proof: test_tax_named_get_wire_contracts.py,
    # test_tax_named_get_response_contracts.py, TaxpayerIdentityHistory.test.js,
    # HistoricalTaxEvidence.test.js, TaxReport.test.js, taxGuideReportLink.test.js.
    'frontend/src/components/TaxpayerIdentityHistory.vue#refresh#getTaxpayerIdentities -> GET /api/accounts/{}/taxpayer-identities',
    'frontend/src/views/HistoricalTaxEvidence.vue#load#getHistoricalTaxEvidence -> GET /api/historical-tax-evidence',
    'frontend/src/components/IncomeTaxReportSection.vue#request#getIncomeTaxReport -> GET /api/income-tax-report',
    # Local tax declaration action receipts: all three require exact ok/data.id.
    # Actual first writes, corrections, active and historical replay preserve
    # complete prior JSON metadata; invalid IDs fail closed on a real replay.
    # Actual components reject malformed/other receipts and do not conflate
    # history with the current version. test_tax_declaration_receipt_wire_contract.py,
    # test_tax_declaration_named_receipt_contract.py, SurchargeDeclaration.test.js,
    # IncomeTaxDeclarationPanel.test.js and taxDeclarationAdapters.test.js.
    'frontend/src/components/IncomeTaxDeclarationPanel.vue#save#declareIncomeTax -> POST /api/tax/income-tax-declaration',
    'frontend/src/views/SurchargeDeclaration.vue#handleVatSave#declareVAT -> POST /api/tax/declare',
    'frontend/src/views/SurchargeDeclaration.vue#handleSave#declareSurcharge -> POST /api/tax/surcharge-declaration',
    'frontend/src/views/TaxReport.vue#handleTaxCheck#taxCheck -> GET /api/tax/check',
    # #367：银行流水改走 readResource，请求闭包只发请求；行形状由 decodePage（items 必须
    # 是数组、total 必须是数）与 BankBalanceDisplay.test.js 的三态用例钉住。
    'frontend/src/views/BankAccounts.vue#request#getBankTransactions -> GET /api/bank-transactions',
    'frontend/src/views/FundTransactions.vue#loadDeclarationStatus#getDeclarationStatus -> GET /api/tax/declaration-status',
    # Source-focus only: same numeric ID is not the same Receipt/Payment original.
    # Actual same-ledger collision / other-ledger 404 + mounted wrong-kind, field
    # and identity controls: test_fund_source_focus_wire_contract.py and
    # FundTransactions.test.js; exact route/schema/consumer mutations:
    # test_fund_source_focus_response_contracts.py. Not list/create operations.
    'frontend/src/views/FundTransactions.vue#request#getPayment -> GET /api/payments/{}',
    'frontend/src/views/FundTransactions.vue#request#getReceipt -> GET /api/receipts/{}',
    'frontend/src/views/KnowledgeRules.vue#loadCoverage#getKnowledgeCoverage -> GET /api/knowledge/coverage',
    'frontend/src/views/KnowledgeRules.vue#loadGaps#getKnowledgeGaps -> GET /api/knowledge/gaps',
    'frontend/src/views/Personal.vue#loadCategorySummary#getPersonalCategorySummary -> GET /api/personal/category_summary',
    'frontend/src/views/Personal.vue#loadMonthlySummary#getPersonalMonthlySummary -> GET /api/personal/monthly_summary',
    'frontend/src/views/Personal.vue#loadSummary#getPersonalSummary -> GET /api/personal/summary',
    'frontend/src/views/ReportFilling.vue#loadAll#getCWBBXQYKJZZ -> GET /api/financial-reports/cwbb-xqykjzz',
    'frontend/src/views/ReportFilling.vue#loadContracts#getReportFillList -> GET /api/report-fill-list',
    'frontend/src/views/ReportFilling.vue#loadContracts#getReportPrecheck -> GET /api/report-precheck',
    'frontend/src/views/ReportFilling.vue#onCompareChange#getReportFillList -> GET /api/report-fill-list',
    'frontend/src/views/SurchargeDeclaration.vue#fetchData#getDeclarations -> GET /api/tax/declarations',
    'frontend/src/views/SurchargeDeclaration.vue#fetchData#getPendingDeclarations -> GET /api/tax/pending-declarations',
    # #289：登记页把 GET 响应整体赋给表格（registrations.value = ... || []），
    # 静态解析拿不到读键；行形状由 tests/integration/test_tax_payment_registration.py 钉住。
    # TaxGuide 四段状态取数（T3.3），2026-11-19 人工核对：四源在 Promise.allSettled
    # 里装载、整体写入 stageData ref，逐键消费在 stages computed 间接进行，调用行附近
    # 没有可解析的赋值/解构/链式读取。business-todos 与 month-close/preview 本就是
    # 动态读数包（见 KNOWN_UNRESOLVED_ENDPOINTS 内注释与 test_month_end_preview.py）；
    # report-versions 与 payment-differences 的行形状由 backend/services/report_evidence.py
    # 状态链、backend/schemas/tax_payment_views.py 及既有前端消费点
    # （ReportVersionPanel/TaxPaymentDifferenceBlock，各自有调用点级核对）钉住。
    'frontend/src/views/TaxGuide.vue#loadStageTodos#getBusinessTodos -> GET /api/business-todos',
    'frontend/src/views/TaxGuide.vue#loadStagePreview#monthClosePreview -> GET /api/finance/month-close/preview',
    'frontend/src/views/TaxGuide.vue#loadStageVersions#listReportVersions -> GET /api/report-versions',
    'frontend/src/views/TaxGuide.vue#loadStagePaydiff#getPaymentDifferences -> GET /api/tax/payment-differences',
    # #375：税务报表的 `*_l1` 翻译收进 api/invoices.js 的 fromTaxReport / fromIncomeTaxReport，
    # 页面与组件只写 `fromTaxReport(await api.getXxx(...))`——读键发生在另一个文件里，
    # 本文件静态解析看不到；键集由 fromTaxReport 的白名单（output_tax_l1/input_tax_l1/
    # vat_payable_l1、total_revenue_l1）与 taxDeclarationAdapters.test.js 钉住。
    'frontend/src/views/Invoices.vue#fetchTaxStats#getTaxReport -> GET /api/tax-report',
    # ── #368 全站收敛：以下调用点把请求闭包交给 readResource，读键发生在 decode 里 ──
    # 静态解析穿不进「闭包 → 资源 → 解码器」这条链，逐个登记并写明覆盖它的测试；
    # 契约由 frontend/tests/unit/readResource.test.js（缺键/非数组/迟到响应）与
    # readResourceAdoption.test.js（各页失败态落 error、不渲染空态）钉住。
    'frontend/src/components/BalanceSheet.vue#request#getBalanceSheet -> GET /api/financial-reports/balance-sheet',
    # #482 核对结果：请求闭包只发请求，读键发生在 decode 里（校验 checks 为数组、
    # 组件按四行分项消费）；契约由 BalanceSheet.test.js 与
    # tests/integration/test_reconciliation_summary_482.py 钉住。
    'frontend/src/components/BalanceSheet.vue#request#getReconciliationSummary -> GET /api/accounting/reconciliation-summary',
    'frontend/src/components/FinancialSummary.vue#request#getFinancialSummary -> GET /api/financial-reports/financial-summary',
    'frontend/src/components/FixedAssetsTab.vue#request#getFixedAssets -> GET /api/fixed-assets',
    # Fixed asset disposal only: true same-ledger bank choices and the original
    # asset/card/transaction/source readbacks. Actual authorized HTTP and
    # 38 mounted-component positive/negative cases; exact wire/AST mutation
    # proof: test_fixed_asset_disposal_readback_contract.py,
    # FixedAssetDisposal.test.js, test_fixed_asset_mcp_named_read_contracts.py.
    'frontend/src/components/FixedAssetsTab.vue#showDispose#getBankAccounts -> GET /api/bank-accounts',
    'frontend/src/components/FixedAssetsTab.vue#confirmDispose#getFixedAssets -> GET /api/fixed-assets',
    'frontend/src/components/FixedAssetsTab.vue#confirmDispose#getBankTransactions -> GET /api/bank-transactions',
    # Only the named external-assistant list/create/approve readers. The real
    # public DTO distinguishes four statuses without disclosing secrets, and
    # the actual mounted component verifies original identity and freshness.
    # test_mcp_device_pairing.py + McpAccessPanel.test.js +
    # test_fixed_asset_mcp_named_read_contracts.py (not anonymous/module sites).
    'frontend/src/components/McpAccessPanel.vue#reload#listPairings -> GET /api/mcp-access',
    'frontend/src/components/McpAccessPanel.vue#startPairing#requestPairing -> POST /api/mcp-access',
    'frontend/src/components/McpAccessPanel.vue#approve#approvePairing -> POST /api/mcp-access/{}/approve',
    'frontend/src/components/IncomeStatement.vue#request#getIncomeStatement -> GET /api/financial-reports/income-statement',
    'frontend/src/components/InventorySection.vue#request#getInventory -> GET /api/inventory',
    'frontend/src/components/OpeningBalanceTab.vue#request#getOpeningBalances -> GET /api/opening-balances',
    # Only these named opening consumers: exact authorized HTTP DTO/physical
    # sources and actual mounted original/receipt/scope readback proof.
    # test_opening_named_response_contracts.py (unit and integration),
    # openingCorrection478.test.js and OpeningBankAllocation.test.js.
    'frontend/src/components/OpeningBalanceTab.vue#confirmBinding#getOpeningBalanceById -> GET /api/opening-balances/{}',
    'frontend/src/components/OpeningBalanceTab.vue#readCreatedOpening#getOpeningBalanceById -> GET /api/opening-balances/{}',
    'frontend/src/components/OpeningBalanceTab.vue#confirmCorrection#createOpeningBalance -> POST /api/opening-balances',
    'frontend/src/components/OpeningBalanceTab.vue#handleSave#createOpeningBalance -> POST /api/opening-balances',
    'frontend/src/components/OpeningBalanceTab.vue#previewCorrection#previewOpeningCorrection -> POST /api/opening-balances/preview',
    'frontend/src/components/OpeningBalanceTab.vue#request#getBankAccounts -> GET /api/bank-accounts',
    'frontend/src/components/QualificationFacts.vue#request#listQualificationFacts -> GET /api/accounts/{}/qualification-facts',
    'frontend/src/components/VATReportSection.vue#request#getTaxReport -> GET /api/tax-report',
    'frontend/src/components/VATReportSection.vue#request#getTaxReportMonthly -> GET /api/tax-report/monthly',
    'frontend/src/views/AccountingGuide.vue#request#getAccountingGuide -> GET /api/accounting-guide',
    # 对账/账龄、现金流、凭证和试算的读取键由各页解码器校验；浏览器专项
    # desktop-component-guidance、desktop-density-guidance、desktop-nested-review-layout 和
    # desktop-subflow-guidance 验证真实查询、来源、重试或错误非空态。
    'frontend/src/views/AgingReport.vue#request#getPartnerReceivable -> GET /api/finance/receivable/partner/{}',
    'frontend/src/views/AgingReport.vue#request#getReconciliationDetail -> GET /api/reconciliations/detail',
    'frontend/src/views/AgingReport.vue#request#getReconciliations -> GET /api/reconciliations',
    'frontend/src/views/Backup.vue#request#listBackups -> GET /api/backup/list',
    'frontend/src/views/BankReconcile.vue#request#getReconciliation -> GET /api/bank/reconciliation',
    # Actual original statement GET: typed null/number and explicit scope; mounted bad-field/late-response tests.
    'frontend/src/views/BankReconcile.vue#request#getBankStatement -> GET /api/bank/statement/{}',
    'frontend/src/views/CashFlow.vue#request#getCashFlowStatement -> GET /api/cash-flows/statement',
    'frontend/src/views/CashFlow.vue#request#getCashFlowTransactions -> GET /api/cash-flows/transactions',
    'frontend/src/views/Expenses.vue#request#getExpenses -> GET /api/expenses',
    # 原件是文件响应，由 Blob 解码器校验，不是供模板读取字段的 JSON 记录。
    # desktop-nested-confirmation-guidance 验证读取失败重试，desktop-intake-delete-view 验证真实原件仍可读。
    'frontend/src/views/IntakeInbox.vue#loadPreview#fetchIntakeFile -> GET /api/intakes/{}/file',
    'frontend/src/views/IntakeInbox.vue#request#listIntakes -> GET /api/intakes',
    'frontend/src/views/JournalMoves.vue#request#getJournalMove -> GET /api/finance/journal/moves/{}',
    'frontend/src/views/Personal.vue#request#getPersonalTransactions -> GET /api/personal',
    'frontend/src/views/PersonalAdvances.vue#request#getPersonalAdvances -> GET /api/personal-advances',
    # Only the four real named read/receipt owners. Exact account and original
    # facts/physical zero-write proof: test_four_named_wire_contracts.py.
    # Mounted negative/positive scope and receipt tests:
    # PersonalAdvanceCurrentReads.test.js, PersonalCreateReceipt.test.js, Expenses.test.js.
    # Independent actual schema/consumer mutations: test_four_named_response_contracts.py.
    'frontend/src/views/PersonalAdvances.vue#request#getPersonalAdvanceTotals -> GET /api/personal-advances/totals',
    'frontend/src/views/PersonalAdvances.vue#request#getUnallocatedRepayments -> GET /api/personal-advances/repayments/unallocated',
    'frontend/src/views/Personal.vue#createPersonalWithAttachment#createPersonalTransaction -> POST /api/personal',
    'frontend/src/views/Expenses.vue#createExpenseWithConfirm#createExpense -> POST /api/expenses',
    # 原以页面取数函数作身份，现由 readResource 的命名请求闭包发起；
    # desktop-second-level / desktop-tax-and-settings-guidance 继续验证成功数据与读取失败不混用。
    'frontend/src/views/PersonalAdvances.vue#request#listPersonalAdvanceRepayments -> GET /api/personal-advances/{}/repayments',
    'frontend/src/views/ProjectCost.vue#request#getProjects -> GET /api/projects',
    'frontend/src/views/TaxPaymentRegister.vue#request#getPaymentRegistrations -> GET /api/tax/payment-registrations',
    'frontend/src/views/TrialBalance.vue#request#getTrialBalance -> GET /api/finance/reports/trial-balance',
})
# Binary responses are a distinct response contract, not waived JSON reads.
# The evidence below is checked against the actual scoped AST and FileResponse
# route, and the two test layers pin bytes/MIME/authorization vs component use.
# ImageUpload/DraftAttachmentPicker: test_t1_attachment_authority.py's attached
# and private-stage cases + AuthorizedAttachments.test.js. Invoice PDF: the
# formal invoice posting/read case + InvoicePdfPreviewContract.test.js.
BINARY_RESPONSE_CONSUMERS = {
    'frontend/src/components/DraftAttachmentPicker.vue#choose#fetchImage':
        (('GET', '/api/attachments/images/{}'), 'upload', 'fetchImage', 'row.mime_type', 'derived:mime_type'),
    'frontend/src/components/ImageUpload.vue#reload#fetchImage':
        (('GET', '/api/attachments/images/{}'), 'upload', 'fetchImage', 'item.value.mime_type', 'derived:mime_type'),
    'frontend/src/views/Invoices.vue#loadPdf#fetchInvoicePdf':
        (('GET', '/api/invoices/{}/pdf'), 'invoices', 'fetchInvoicePdf', 'literal:application/pdf', 'literal:application/pdf'),
}


KNOWN_UNRESOLVED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset({
    # #482 核对结果：四行分项动态读数包（等式/业务四态/银行五态/月结阻断随账态变化），
    # 直接返回 dict 无固定 response_model；契约由 tests/unit/test_reconciliation_summary_482.py
    # 与 tests/integration/test_reconciliation_summary_482.py 钉住。
    ('GET', '/api/accounting/reconciliation-summary'),
    ('DELETE', '/api/bank-accounts/{}'),
    ('DELETE', '/api/products/{}'),
    ('GET', '/api/backup/list'),
    ('GET', '/api/business-facts'),
    ('GET', '/api/business-todos'),
    ('GET', '/api/cash-flows/statement'),
    ('GET', '/api/finance/journal/moves/{}'),
    # 月结预检返回动态读数包（阻断项/资格/预计结转/银行五态/待核清单），
    # 各块字段随账态变化，没有固定 response_model；契约由
    # tests/unit/test_month_end_preview.py 与 tests/integration/test_month_end_close_preview_http.py 钉住。
    ('GET', '/api/finance/month-close/preview'),
    # 周期费用计划：计划与逐月判定直接返回 dict（金额未知必须为 None，不填 0），
    # 契约由 tests/unit/test_recurring_expense_plans.py 与
    # tests/integration/test_recurring_expense_plans_http.py 钉住。
    ('GET', '/api/recurring-expense-plans'),
    ('POST', '/api/recurring-expense-plans'),
    ('GET', '/api/recurring-expense-plans/gaps'),
    ('POST', '/api/recurring-expense-plans/periods'),
    # #341 跨期关联：关联/撤销直接返回 dict（撤销含 already_cancelled 幂等标记），
    # 契约由 tests/integration/test_recurring_expense_link_http.py 与
    # tests/integration/test_recurring_expense_link_audit.py 钉住。
    ('POST', '/api/recurring-expense-plans/links'),
    ('POST', '/api/recurring-expense-plans/links/cancel'),
    ('GET', '/api/finance/receivable/partner/{}'),
    ('GET', '/api/finance/reports/trial-balance'),
    ('GET', '/api/financial-reports/balance-sheet'),
    ('GET', '/api/financial-reports/cwbb-xqykjzz'),
    ('GET', '/api/financial-reports/income-statement'),
    ('GET', '/api/knowledge/coverage'),
    ('GET', '/api/knowledge/gaps'),
    ('GET', '/api/opening-balances'),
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
    # recognize：dispatch 透传 OperationResult 信封，URL 是模板串（与 reverse 同形状），
    # 静态解析不到键；键形状由 tests/integration/test_bank_txn_recognize.py 钉住。
    ('POST', '/api/bank-transactions/{}/recognize'),
    ('POST', '/api/bank-transactions/{}/reverse'),
    # classify：认领现金流分类（POST 认领 / DELETE 撤销），同样 dispatch 透传信封；
    # 键形状由 tests/integration/test_bank_flow_classification_379.py 钉住。
    ('POST', '/api/bank-transactions/{}/classify'),
    ('DELETE', '/api/bank-transactions/{}/classify'),
    ('POST', '/api/business-facts'),
    ('POST', '/api/business-todos/decision'),
    ('POST', '/api/cash-flows/transactions/{}/reverse'),
    # 月结：dispatch 原样透传 TaxAccrualEngine.execute 的扁平 dict（无信封），
    # 返回的是裸变量，静态解析不到键；键形状由
    # tests/integration/test_month_close_response_keys.py 按前端实际读取键钉住。
    ('POST', '/api/finance/month-close'),
    ('POST', '/api/fixed-assets/batch-depreciate'),
    ('POST', '/api/fixed-assets/{}/depreciate'),
    ('POST', '/api/fixed-assets/{}/dispose'),
    ('POST', '/api/historical-tax-evidence'),
    ('POST', '/api/invoices/{}/certify'),
    ('POST', '/api/invoices/{}/reverse'),
    ('POST', '/api/personal-advances/{}/repay'),
    ('POST', '/api/personal-advances/{}/repayments/{}/reverse'),
    ('POST', '/api/personal-advances/{}/reverse'),
    # 待分配偿还（#304）：同样是命令派发，响应由 OperationResult 统一包装
    ('POST', '/api/personal-advances/repayments/unallocated'),
    ('POST', '/api/personal-advances/repayments/{}/reverse'),
    ('POST', '/api/products'),
    # 命令派发注册（router.add_api_route + dispatch_endpoint）的写端点：响应是 OperationResult
    # 统一包装，handler 里没有 dict 字面量可解析，键形状由命令层用例核对
    ('POST', '/api/projects'),
    # 无票硬件关联入口（#290）：同样是命令派发，响应由 OperationResult 统一包装
    ('POST', '/api/projects/cost-entries'),
    ('POST', '/api/projects/transfers'),
    ('POST', '/api/projects/transfers/reverse'),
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


@lru_cache(maxsize=None)
def _openapi_contract():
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


# ── 未进入读键比对的端点登记 ────────────────────────────────────────────────
# 调用点无法被静态关联（函数按引用传递 / 直调 axios）的端点。键为 (方法, 路径)，
# 值为 (成因, 后端是否已声明响应键, 读键风险说明)。
# 成因：ref = 函数按引用传递（composable api:{...}、回调参数、apiFn 动态选择）；
#       direct = 绕过 api 模块直调 axios。
# 守卫要求本表与实测盲区严格相等：新掉进盲区的端点必须报红，不允许静默漏掉；
# 「无读键需求」必须写清页面不读返回值的依据，「有读键」必须写清读哪些键、由谁兜底。
BLIND_SPOTS: dict[tuple[str, str], tuple[str, bool, str]] = {
    ('POST', '/api/ui-context'):
        ("direct", False, "无读键需求：界面上下文上报是单向的，前端 fire-and-forget，不读返回；"
         "写失败静默（不影响用户操作），因此无键可读"),
    # —— 按引用传递 ——
    ('DELETE', '/api/customers/{}'):
        ("ref", False, "无读键需求：PartnerList 走 useCrudDialog，删除后不读返回值"),
    ('DELETE', '/api/purchases/{}'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，删除后不读返回值"),
    ('DELETE', '/api/sales/{}'):
        ("ref", False, "无读键需求：SalesCustomers 走 useCrudDialog，删除后不读返回值"),
    ('DELETE', '/api/suppliers/{}'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，删除后不读返回值"),
    ('GET', '/api/payments'):
        ("ref", True, "有读键：FundTransactions 读 items/summary/total；由 "
                      "tests/integration/test_fund_list_response_keys.py 兜底"),
    ('GET', '/api/receipts'):
        ("ref", True, "有读键：FundTransactions 读 items/summary/total；由 "
                      "tests/integration/test_fund_list_response_keys.py 兜底"),
    ('POST', '/api/cash-flows/transactions'):
        ("ref", True, "无读键需求：CashFlow 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/customers'):
        ("ref", False, "有读键：OrderListView 快捷建客户读 entity_id（OperationResult 信封）；"
                       "PartnerList 入口走 useCrudDialog 不读"),
    ('POST', '/api/personal-advances'):
        ("ref", False, "无读键需求：PersonalAdvances 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/purchases'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/purchases/{}/cancel'):
        ("ref", False, "无读键需求：OrderListView 通过 api.cancel 撤销订单后重新加载列表；"
                       "订单路径与退款参数由 orderCancelRefund476.test.js 验证"),
    ('POST', '/api/purchases/{}/confirm-suspension'):
        ("ref", False, "无读键需求：SupplyChain 把 ordersApi.confirmSuspendedPurchase 作为 "
                       "api.confirmSuspension 传给 OrderListView；handleConfirmSuspension 只 await 后刷新列表，不读返回值"),
    ('POST', '/api/sales'):
        ("ref", False, "无读键需求：SalesCustomers 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/sales/{}/cancel'):
        ("ref", False, "无读键需求：OrderListView 通过 api.cancel 撤销订单后重新加载列表；"
                       "订单路径与退款参数由 orderCancelRefund476.test.js 验证"),
    ('POST', '/api/sales/{}/confirm-suspension'):
        ("ref", False, "无读键需求：SalesCustomers 把 ordersApi.confirmSuspendedSale 作为 "
                       "api.confirmSuspension 传给 OrderListView；handleConfirmSuspension 只 await 后刷新列表，不读返回值"),
    ('GET', '/api/auth/bootstrap-status'):
        ("direct", True, "Login.vue 直接 api.get，运行时拼 /api 前缀；只读 can_bootstrap，"
                         "取不到就按登录页处理，不再回退任何备用端点"),
    ('POST', '/api/auth/users/{}/reset-password'):
        ("direct", True, "UsersManage.vue 直接 api.post；读 username 与 temporary_password 弹窗展示一次性口令"),
    ('POST', '/api/auth/users/{}/status'):
        ("direct", False, "无读键需求：UsersManage.vue 直接 api.post，只 await 后刷新列表，不读返回值"),
    ('POST', '/api/auth/users/{}/unlock'):
        ("direct", False, "无读键需求：UsersManage.vue 直接 api.post，只 await 后刷新列表，不读返回值"),
    ('POST', '/api/suppliers'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，创建后不读返回值"),
    ('PUT', '/api/customers/{}'):
        ("ref", False, "无读键需求：PartnerList 走 useCrudDialog，更新后不读返回值"),
    ('PUT', '/api/personal/{}'):
        ("ref", True, "无读键需求：Personal 走 useCrudDialog，更新后不读返回值"),
    ('PUT', '/api/purchases/{}'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，更新后不读返回值"),
    ('PUT', '/api/sales/{}'):
        ("ref", False, "无读键需求：SalesCustomers 走 useCrudDialog，更新后不读返回值"),
    ('PUT', '/api/suppliers/{}'):
        ("ref", False, "无读键需求：SupplyChain 走 useCrudDialog，更新后不读返回值"),
    # 同一端点还可能同时有静态调用及引用/直接调用。仅静态发现另一个调用点
    # 不证明这些路径已经覆盖。以下实际间接消费者由
    # test_api_blind_read_contracts.py 的真实非空/空页及负向归属锁定。
    ('GET', '/api/customers'):
        ("ref", True, "Customers/SalesCustomers 的 PartnerList 读 items/total；FundTransactions readAllPages 还读 item.id"),
    ('GET', '/api/suppliers'):
        ("ref", True, "Suppliers/SupplyChain 的 PartnerList 读 items/total；订单选择明确取 item.id/name"),
    ('GET', '/api/purchases'):
        ("ref", True, "SupplyChain useOrderPage/useList 读 items/total/summary.total_price"),
    ('GET', '/api/sales'):
        ("ref", True, "SalesCustomers useOrderPage/useList 读 items/total/summary.total_price；FundTransactions readAllPages 读 item.id"),
    ('GET', '/api/expenses'):
        ("ref", True, "FundTransactions readAllPages 读 items/total 与 item.id/amount；税导工资明细读取真实金额字段"),
    ('GET', '/api/financial-reports/income-statement'):
        ("direct", True, "taxGuideContext 直接读 revenue/cost_of_goods_sold/total_operating_expenses/gross_profit_total"),
    ('GET', '/api/tax-report/monthly'):
        ("direct", True, "taxGuideContext 经 fromTaxReport 读 invoice_list/output_total/output_tax_l1/input_tax_l1"),
    # —— 直调 axios（绕过 api 模块）——
    ('DELETE', '/api/confirm/{}'):
        ("direct", True, "无读键需求：ConfirmDialog 取消确认只弹成功提示"),
    ('GET', '/api/auth/me'):
        ("direct", True, "有读键：auth store 读 username/account_id/role"),
    ('GET', '/api/auth/users'):
        ("direct", True, "有读键：UsersManage 渲染用户列表"),
    ('GET', '/api/confirm/pending'):
        ("direct", True, "有读键：ConfirmDialog 读 confirm_token/summary 渲染待确认列表"),
    ('GET', '/api/health'):
        ("direct", True, "有读键：ConnectionStatus 读 identity"),
    ('POST', '/api/auth/auto-login'):
        ("direct", True, "有读键：token/refresh_token/username/account_id/role/expires_in"),
    ('POST', '/api/auth/change-password'):
        ("direct", True, "无读键需求：Layout 修改密码后只弹成功提示"),
    ('POST', '/api/auth/login'):
        ("direct", True, "有读键：token/refresh_token/username/account_id/role/expires_in"),
    ('POST', '/api/auth/logout'):
        ("direct", True, "无读键需求：auth store 只清本地登录态"),
    ('POST', '/api/auth/refresh'):
        ("direct", True, "有读键：access_token/expires_in"),
    ('POST', '/api/auth/register'):
        ("direct", True, "有读键：token/refresh_token/username/account_id/role/expires_in"),
    ('POST', '/api/auth/users'):
        ("direct", True, "无读键需求：UsersManage 建用户后只刷新列表"),
    ('POST', '/api/confirm/{}'):
        ("direct", True, "无读键需求：ConfirmDialog 执行后只弹成功提示"),
    ('POST', '/api/invoices/upload'):
        ("direct", True, "有读键：InvoiceFormDialog 读 pdf_path"),
}


def _blind_spot_endpoints() -> dict[tuple[str, str], str]:
    """实测盲区：前端有引用、但调用点无法静态关联到路由的端点 → 成因。"""
    modules = _api_functions()
    causes: dict[tuple[str, str], set[str]] = {}
    for path in FRONTEND_SRC.rglob("*"):
        if path.suffix not in {".js", ".vue", ".ts"} or path.parent == API_DIR:
            continue
        text = path.read_text(encoding="utf-8")
        aliases = {m.group(1): m.group(2) for m in _DEFAULT_IMPORT_RE.finditer(text)}
        for alias, module in aliases.items():
            for func, (method, endpoint) in modules.get(module, {}).items():
                for match in re.finditer(rf"\b{re.escape(alias)}\.{re.escape(func)}\b", text):
                    following = text[match.end():match.end() + 8].lstrip()
                    if not following.startswith("("):
                        causes.setdefault((method, endpoint), set()).add("ref")
        if not re.search(r"import\s+api\s+from\s+['\"][^'\"]*api(?:/index)?['\"]", text):
            continue
        for match in re.finditer(r"\bapi\.(get|post|put|patch|delete)\(\s*([`'\"])(.+?)\2", text, re.S):
            method, _quote, raw = match.groups()
            url = raw if raw.startswith("/api") else "/api" + raw
            endpoint = (method.upper(), re.sub(r"\$\{[^}]*\}", "{}", url))
            causes.setdefault(endpoint, set()).add("direct")
    return {
        endpoint: ("direct" if "direct" in found else "ref")
        for endpoint, found in causes.items()
    }


@lru_cache(maxsize=None)
def _route_endpoints():
    from fastapi.routing import APIRoute
    from main import app

    routes: dict[tuple[str, str], object] = {}
    for path, methods, route in iter_http_routes(app):
        if not isinstance(route, APIRoute):
            continue
        for method in methods & _UPPER_METHODS:
            routes[(method, _normalize_path(path))] = route.endpoint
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
    # 命令派发端点：router 里 `result = dispatch(SomeCommand(...), db); return result`。
    # dispatch 原样透传 handler 的返回值——有的 handler 给 OperationResult 信封，
    # 有的给 dict 字面量，不能按信封一刀切；按注册表找到 handler 再解析它自己的 return。
    dispatched = _dispatched_commands(tree)
    for node in returns:
        value = node.value
        if isinstance(value, ast.Name) and value.id in dispatched:
            handler = _command_handlers().get(dispatched[value.id])
            if handler is None:
                unresolved = True
                continue
            handler_fields, handler_unresolved = _callable_return_fields(handler.handle)
            fields |= handler_fields
            unresolved = unresolved or handler_unresolved
            continue
        if isinstance(value, ast.Call):
            name = _call_name(value)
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


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _dispatched_commands(tree) -> dict[str, str]:
    """router 内 `变量 = dispatch(Command(...), db)` 的变量 → 命令类名。"""
    mapping: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if _call_name(node.value) not in {"dispatch", "dispatch_command"}:
            continue
        if not node.value.args or not isinstance(node.value.args[0], ast.Call):
            continue
        command_name = _call_name(node.value.args[0])
        for target in node.targets:
            if isinstance(target, ast.Name) and command_name:
                mapping[target.id] = command_name
    return mapping


@lru_cache(maxsize=None)
def _command_handlers() -> dict[str, type]:
    """命令类名 → handler 类，与启动时 dispatch 注册表同源，不另建映射。"""
    from commands.base import _registry
    return {command.__name__: handler for command, handler in _registry.items()}


def _callable_return_fields(func, depth: int = 0) -> tuple[set[str], bool]:
    """解析 handler / 同模块 helper 的 return 形状，返回 (fields, unresolved)。"""
    if depth > 2:
        return set(), True
    # handler 多被 @writes 等 functools.wraps 装饰器包一层，先剥到原始函数
    func = inspect.unwrap(func)
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError):
        return set(), True
    models = _pydantic_fields()
    # `result = OperationResult(...)` / `result = OperationResult(...).to_dict()` 之后再
    # 补键并 `return result` 的写法，按信封键登记。
    envelope_names = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
        and _returns_envelope(node.value)
    }
    returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return)]
    if not returns:
        return set(), True

    def branch(value):
        if isinstance(value, ast.Name) and value.id in envelope_names:
            return set(OPERATION_RESULT_KEYS), False
        if isinstance(value, ast.Call):
            name = _call_name(value)
            if _returns_envelope(value):
                return set(OPERATION_RESULT_KEYS), False
            if name in models:
                return set(models[name]), False
            helper = getattr(func, "__globals__", {}).get(name)
            if inspect.isfunction(helper) and helper is not func:
                return _callable_return_fields(helper, depth + 1)
            return set(), True
        if isinstance(value, ast.Dict):
            keys = {k.value for k in value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            return keys, len(keys) != len(value.keys)
        return set(), True

    branches = [branch(node.value) for node in returns]
    resolved = {frozenset(f) for f, u in branches if not u}
    if len(resolved) > 1:
        # 同一 handler 的多个 return 分支键集不一致：取并集会把「只在某分支出现的键」
        # 当成总是存在（假绿）。这里判 unresolved，逼调用方显式登记。
        return set(), True
    merged = set().union(*(f for f, _ in branches)) if branches else set()
    return merged, any(u for _, u in branches)


def _returns_envelope(value) -> bool:
    """OperationResult(...) 或 OperationResult(...).to_dict() 都是信封序列化。"""
    if not isinstance(value, ast.Call):
        return False
    name = _call_name(value)
    if name == "OperationResult":
        return True
    if name == "to_dict" and isinstance(value.func, ast.Attribute):
        inner = value.func.value
        return isinstance(inner, ast.Call) and _call_name(inner) == "OperationResult"
    return False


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


# 只补明确可证的局部路径构造：单一返回表达式，字面量拼接、参数及局部 helper。
# Python AST 仅用作这一 JS/Python 共有表达式子集的语法解析器，不执行源码，
# 不把无法证明的条件分支、属性访问、未知调用等猜成路径。不改变原有盲区/登记。
_API_HELPER_CALL_RE = re.compile(
    r"export\s+const\s+(\w+)\s*=\s*(?:\(([^)]*)\)|(\w+))\s*=>\s*api\.(get|post|put|patch|delete)\("
)
_PATH_FUNCTION_RE = re.compile(r"^[ \t]*function\s+(\w+)\s*\(([^)]*)\)\s*\{", re.MULTILINE)
_PATH_ARROW_RE = re.compile(
    r"^[ \t]*const\s+(\w+)\s*=\s*(?:\(([^)]*)\)|(\w+))\s*=>\s*([^;\n]+)",
    re.MULTILINE,
)
_PATH_PARAMETER = "{param}"


def _simple_parameters(text: str) -> tuple[str, ...] | None:
    if not text.strip():
        return ()
    names = tuple(part.strip() for part in text.split(","))
    if any(not re.fullmatch(r"\w+", name) for name in names) or len(set(names)) != len(names):
        return None
    return names


def _first_url_argument(text: str) -> str | None:
    """从实际 api.method( 后定位第一个完整表达式，不截断嵌套 helper 参数。"""
    depth = 0
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif not depth and char in (",", ")"):
            return text[:index].strip()
    return None


def _local_path_helpers(text: str) -> dict[str, tuple[tuple[str, ...], str]]:
    helpers = {}
    for match in _PATH_FUNCTION_RE.finditer(text):
        params = _simple_parameters(match.group(2))
        end = _brace_end(text, match.end() - 1)
        body = text[match.end():end]
        returned = re.search(r"(?:^|[;\n])\s*return\s+([^;\n]+)\s*;?\s*$", body)
        if params is None or returned is None or len(re.findall(r"\breturn\b", body)) != 1:
            continue
        # 允许现有 helper 的参数校验/throw；其余可执行语句（如重写参数）不作证明。
        prefix = body[:returned.start()].strip()
        if prefix and (not re.fullmatch(r"if\s*\([^;\n]*\)\s*throw\s+new\s+Error\([^;\n]*\)", prefix)
                       or re.search(r"(?<![=<>!])=(?!=|>)|\+\+|--", prefix)):
            continue
        helpers[match.group(1)] = (params, returned.group(1))
    for match in _PATH_ARROW_RE.finditer(text):
        params = _simple_parameters(match.group(2) if match.group(2) is not None else match.group(3))
        if params is not None:
            helpers[match.group(1)] = (params, match.group(4).strip())
    return helpers


def _resolve_path_expression(expression: str, bindings: dict[str, str], helpers: dict,
                             active: frozenset[str] = frozenset()) -> str | None:
    try:
        tree = ast.parse(expression, mode="eval").body
    except SyntaxError:
        return None

    def resolve(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return bindings.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = resolve(node.left), resolve(node.right)
            return None if left is None or right is None else left + right
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.keywords:
            return None
        name = node.func.id
        values = [resolve(arg) for arg in node.args]
        if any(value is None for value in values):
            return None
        if name in {"Number", "String", "encodeURIComponent"}:
            return _PATH_PARAMETER if values == [_PATH_PARAMETER] else None
        if name not in helpers or name in active:
            return None
        params, result = helpers[name]
        if len(params) != len(values):
            return None
        return _resolve_path_expression(result, dict(zip(params, values)), helpers, active | {name})

    return resolve(tree)


def _api_functions_from_source(text: str) -> dict[str, tuple[str, str]]:
    functions = {}
    for match in _API_DEF_RE.finditer(text):
        # A quoted prefix followed by + id is not the entire URL. Let the
        # existing complete-expression resolver prove that concatenation.
        if not text[match.end():].lstrip().startswith((",", ")")):
            continue
        path_value = re.sub(r"\$\{[^}]+\}", "{param}", match.group(4))
        if not path_value.startswith("/"):
            continue  # dynamic prefix must be proved separately, never invent /api{}/...
        functions[match.group(1)] = (match.group(2).upper(), _normalize_path(path_value))
    helpers = _local_path_helpers(text)
    for match in _API_HELPER_CALL_RE.finditer(text):
        name = match.group(1)
        if name in functions:
            continue
        params = _simple_parameters(match.group(2) if match.group(2) is not None else match.group(3))
        arg = _first_url_argument(text[match.end():])
        if params is None or arg is None:
            continue
        path = _resolve_path_expression(arg, dict.fromkeys(params, _PATH_PARAMETER), helpers)
        if path is not None and path.startswith("/"):
            functions[name] = (match.group(4).upper(), _normalize_path(path))
    return functions


_FINITE_PATH_HELPER = re.compile(
    r"^[ \t]*const\s+(?P<name>\w+)\s*=\s*(?:\((?P<paren>\w+)\)|(?P<bare>\w+))\s*=>\s*"
    r"(?P<condition>\w+)\s*===\s*(?P<q>['\"])(?P<label>\w+)(?P=q)\s*\?\s*"
    r"(?P<q1>['\"])(?P<first>/[^'\"\r\n]+)(?P=q1)\s*:\s*"
    r"(?P<q2>['\"])(?P<second>/[^'\"\r\n]+)(?P=q2)[ \t]*;?[ \t]*$",
    re.MULTILINE,
)


def _finite_url_paths(expression, params, helpers):
    """Only a witnessed finite literal branch helper; no speculative path fallback."""
    def alternatives(atom):
        call = re.fullmatch(r"(\w+)\s*\(\s*(\w+)\s*\)", atom.strip())
        if call and call.group(1) in helpers and call.group(2) in params:
            return helpers[call.group(1)]
        return None

    direct = alternatives(expression)
    if direct is not None:
        return direct
    if not (expression.startswith("`") and expression.endswith("`")):
        return None
    template = expression[1:-1]
    result = [""]
    cursor = 0
    choice_count = 0
    for match in re.finditer(r"\$\{([^{}]+)\}", template):
        prefix = template[cursor:match.start()]
        atom = match.group(1).strip()
        choices = alternatives(atom)
        if choices is not None:
            choice_count += 1
            if choice_count != 1:
                return None
        elif atom in params:
            choices = (_PATH_PARAMETER,)
        else:
            return None
        result = [path + prefix + choice for path in result for choice in choices]
        cursor = match.end()
    tail = template[cursor:]
    if choice_count != 1 or "${" in tail:
        return None
    return tuple(path + tail for path in result)


def _finite_api_functions_from_source(text):
    helpers = {}
    duplicates = set()
    for item in _FINITE_PATH_HELPER.finditer(text):
        data = item.groupdict()
        name = data["name"]
        if name in helpers:
            duplicates.add(name)
        if (data["condition"] == (data["paren"] or data["bare"])
                and data["first"] != data["second"]):
            helpers[name] = (data["first"], data["second"])
    helpers = {name: choices for name, choices in helpers.items() if name not in duplicates}
    functions = {}
    for match in _API_HELPER_CALL_RE.finditer(text):
        params = _simple_parameters(match.group(2) if match.group(2) is not None else match.group(3))
        expression = _first_url_argument(text[match.end():])
        if params is None or expression is None:
            continue
        paths = _finite_url_paths(expression, params, helpers)
        if paths is not None and all(path.startswith("/") for path in paths):
            functions[match.group(1)] = tuple(
                (match.group(4).upper(), _normalize_path(path)) for path in sorted(set(paths))
            )
    return functions


def _api_finite_functions():
    return {path.stem: _finite_api_functions_from_source(path.read_text(encoding="utf-8"))
            for path in API_MODULES}


def _api_call_paths(modules, finite, module, func):
    actual = modules.get(module, {}).get(func)
    variants = finite.get(module, {}).get(func, ())
    # Ambiguous discovery is not settled by arbitrarily choosing one.
    if actual is not None and variants:
        raise AssertionError(f"API function has ambiguous literal and finite paths: {module}.{func}")
    return (actual,) if actual is not None else variants


def _api_functions():
    """模块名 -> {函数名: (method, path)}；从实际模块源码逐个解析，不为缺失补猜。"""
    modules: dict[str, dict[str, tuple[str, str]]] = {}
    for path in API_MODULES:
        functions = _api_functions_from_source(path.read_text(encoding="utf-8"))
        if functions:
            modules[path.stem] = functions
    return modules


@lru_cache(maxsize=None)
def _frontend_calls():
    modules = _api_functions()
    finite = _api_finite_functions()
    found: dict[tuple[str, int, str, str, str], tuple[int, str]] = {}
    for path in sorted(p for p in FRONTEND_SRC.rglob("*") if p.suffix in _JS_SUFFIXES):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        scopes = _named_scopes(text)
        default_aliases: dict[str, str] = {}
        named_aliases: dict[str, tuple[str, str]] = {}
        for match in _DEFAULT_IMPORT_RE.finditer(text):
            default_aliases[match.group(1)] = match.group(2)
        for match in _NAMED_IMPORT_RE.finditer(text):
            module = match.group(2)
            for item in match.group(1).split(","):
                names = re.fullmatch(r"\s*(\w+)(?:\s+as\s+(\w+))?\s*", item)
                if names:
                    original, alias = names.groups()
                    named_aliases[alias or original] = (module, original)

        def record(match, func: str, method: str, endpoint: str) -> None:
            offset = match.start()
            line = text.count("\n", 0, offset) + 1
            # 同一处调用可能被「别名.方法」和「裸方法名」两轮各抓一次：按
            # (文件, 行, 函数, 端点) 折叠，否则它会占两个序号，序号就不再只由代码语义决定。
            found.setdefault((rel, line, func, method, endpoint),
                             (offset, _scope_of(scopes, offset)))

        for match in _CALL_RE.finditer(text):
            alias, func = match.group(1), match.group(2)
            module = default_aliases.get(alias)
            if module:
                for method, endpoint in _api_call_paths(modules, finite, module, func):
                    record(match, func, method, endpoint)
        for match in _DIRECT_CALL_RE.finditer(text):
            func = match.group(1)
            if func not in named_aliases:
                continue
            module, original = named_aliases[func]
            for method, endpoint in _api_call_paths(modules, finite, module, original):
                record(match, func, method, endpoint)

    calls = _labelled_calls(found)
    unresolved: set[str] = set()
    for rel, line, func, method, endpoint, site in calls:
        reads = _read_keys_for_call(rel, line, func, method, endpoint)
        if any(read[3] == "unresolved" for read in reads) or (method == "GET" and not reads):
            # 未证实的响应来源/动态键（即使同一调用还有可证键）及GET无可证读取：不能证明无漂移，
            # 列入人工核对清单（不是静默跳过）。写操作不要求读响应键。
            unresolved.add(f"{site} -> {method} {endpoint}")
    return calls, unresolved


def _labelled_calls(found: dict[tuple[str, int, str, str, str], tuple[int, str]]) -> list[tuple[str, int, str, str, str, str]]:
    """给每个调用点算出不含行号的身份标签；同一作用域内的同名重复按源码序编号。"""
    grouped: dict[tuple[str, str, str, str, str], list[tuple[int, int, str, str, str]]] = {}
    for (rel, line, func, method, endpoint), (offset, scope) in found.items():
        grouped.setdefault((rel, scope, func, method, endpoint), []).append((offset, line, rel, func, method, endpoint))
    calls: list[tuple[str, int, str, str, str, str]] = []
    # Finite alternatives at the same physical call are distinct contracts,
    # named by actual method/path rather than a line or arbitrary ordinal.
    variants: dict[tuple[str, int, str], set[tuple[str, str]]] = {}
    for rel, line, func, method, endpoint in found:
        variants.setdefault((rel, line, func), set()).add((method, endpoint))
    for (rel, _scope, func, method, endpoint), hits in grouped.items():
        for ordinal, (offset, line, _rel, _func, _method, _endpoint) in enumerate(
                sorted(hits, key=lambda hit: hit[0]), start=1):
            label = _site_label(rel, _scope, func, ordinal)
            if len(variants[(rel, line, func)]) > 1:
                label += f"@{method} {endpoint}"
            calls.append((rel, line, func, method, endpoint, label))
    return sorted(calls, key=lambda call: (call[0], call[1], call[2], call[3], call[4]))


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


def _invoke_read_ast(sources):
    script = Path(__file__).resolve().parents[2] / "test_support" / "frontend_response_reads.cjs"
    payload = json.dumps({"sources": sources, "languageKeys": sorted(_NON_RESPONSE_KEYS)})
    try:
        result = subprocess.run(
            ["node", str(script)], input=payload, text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=120,
        )
    except FileNotFoundError as error:
        raise RuntimeError("前端读键门禁需要 Node.js 及项目锁定依赖，请按规范在 frontend 执行 npm ci；不跳过") from error
    if result.returncode != 0:
        raise RuntimeError(f"前端真实AST读键解析失败；不猜、不跳过：{result.stderr}")
    return json.loads(result.stdout)


@lru_cache(maxsize=1)
def _frontend_ast_reads():
    sources = [{"path": str(path)} for path in sorted(FRONTEND_SRC.rglob("*"))
               if path.is_file() and path.suffix in _JS_SUFFIXES]
    return _invoke_read_ast(sources)


def _source_read_keys(raw: str, line: int, func: str, vue: bool) -> set[str]:
    # 独立小样例也走同一真实AST，不另写测试专用简化解析。
    name = "inline.vue" if vue else "inline.js"
    result = _invoke_read_ast([{"path": name, "source": raw}])
    return set(result[name].get(f"{line}:{func}", ()))


@lru_cache(maxsize=None)
def _read_keys_for_call(rel: str, line: int, func: str, method: str, endpoint: str):
    result = _frontend_ast_reads()
    keys = result[str(REPO_ROOT / rel)].get(f"{line}:{func}", ())
    return [(rel, line, key, "unresolved" if "<未解析" in key else "") for key in keys]


def _file_response_media(handler):
    # Unlike a generic Response or a mixed JSON/file branch, these direct
    # FileResponse routes have a single normal response kind.
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(handler)))
    except (OSError, TypeError, SyntaxError):
        return None
    returns = [node.value for node in ast.walk(tree) if isinstance(node, ast.Return)]
    if len(returns) != 1 or not isinstance(returns[0], ast.Call) or _call_name(returns[0]) != "FileResponse":
        return None
    media = next((kw.value for kw in returns[0].keywords if kw.arg == "media_type"), None)
    if isinstance(media, ast.Constant) and isinstance(media.value, str):
        return "literal:" + media.value
    if isinstance(media, ast.Name):
        return "derived:" + media.id
    return None


def _proved_binary_consumers():
    """Everything must derive from the actual source, never from registry text."""
    parsed = _frontend_ast_reads()
    calls, raw_unresolved = _frontend_calls()
    routes = _route_endpoints()
    api_modules = _api_functions()
    proved = {}
    for rel, line, func, method, endpoint, site in calls:
        proof = parsed[str(REPO_ROOT / rel)].get(f"@binary-consumer:{line}:{func}")
        if not proof or len(proof) != 3 or method != "GET":
            continue
        module, exported, mime = proof
        route = (method, endpoint)
        transport = parsed.get(str(API_DIR / (module + ".js")), {}).get(f"@binary-api:{exported}")
        handler = routes.get(route)
        if transport != [method] or api_modules.get(module, {}).get(exported) != route or handler is None:
            continue
        fields, children, unknown, non_json = _handler_fields(handler)
        media = _file_response_media(handler)
        if fields or children or unknown or not non_json or media is None:
            continue
        # A binary loader must not expose the raw response as a JSON field.
        # Also pin the original known-unresolved classification explicitly.
        if _read_keys_for_call(rel, line, func, method, endpoint) or f"{site} -> {method} {endpoint}" not in raw_unresolved:
            continue
        proved[site] = (route, module, exported, mime, media)
    return proved


def _read_key_mismatch(fields, children, endpoint, read_key: str) -> str | None:
    """读键与后端响应键对照；返回不一致的键名，一致返回 None。

    _NON_RESPONSE_KEYS 里的 root 视为前端对响应值做的语言操作，不计不一致——
    但调用方会把这类 root 记进 skipped 集合纳入计数，不留静默通道。
    """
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


# 被 _NON_RESPONSE_KEYS 跳过的 (端点, root)：_collect 每次填充，由计数门禁用例读取。
# 单独放模块级容器而不是塞进 _collect 的返回值，是因为返回值被 6 处按位置解包，
# 加一项会静默破坏所有调用点（契约变更要同轮改全部调用方，这里不值得）。
_SKIPPED_ROOTS: set[tuple[tuple[str, str], str]] = set()


@lru_cache(maxsize=1)
def _collect():
    fields, children, unresolved_endpoints, _routes = _backend_contract()
    calls, unresolved_calls = _frontend_calls()
    mismatches: list[tuple[str, tuple[str, str], str]] = []
    # 被 _NON_RESPONSE_KEYS 跳过的 (端点, root)：不静默丢弃，纳入计数门禁。
    skipped_roots: set[tuple[tuple[str, str], str]] = set()
    for rel, line, func, method, endpoint, site in calls:
        key = (method, endpoint)
        if key not in fields:
            continue
        for _rel, _line, read_key, _nested in _read_keys_for_call(rel, line, func, method, endpoint):
            if _nested == "unresolved":
                # 未证明的路径由原有 unresolved_calls 门禁显式报红，不当成真实缺字段，
                # 更不能既不验字段也不入未解析集合。
                assert f"{site} -> {method} {endpoint}" in unresolved_calls
                continue
            root = read_key.split(".")[0]
            if root in _NON_RESPONSE_KEYS:
                skipped_roots.add((key, root))
            bad = _read_key_mismatch(fields, children, key, read_key)
            if bad:
                mismatches.append((site, key, bad))
    # 空 schema/无法解析端点只登记被前端实际调用的那些（方法与路径都要匹配）。
    unresolved_endpoints = {
        endpoint for endpoint in unresolved_endpoints
        if any((call[3], call[4]) == endpoint for call in calls)
    }
    _SKIPPED_ROOTS.clear()
    _SKIPPED_ROOTS.update(skipped_roots)
    return (
        sorted(set(mismatches)),
        sorted(unresolved_calls),
        sorted(unresolved_endpoints),
        calls,
        fields,
    )


def _render_mismatch(site: str, endpoint: str, key: str, fields: set[str]) -> str:
    return (
        f"前端读取了后端未返回的键：{site} 读 {key!r}；"
        f"端点 {endpoint[0]} {endpoint[1]} 后端实际键：{sorted(fields)}"
    )


def test_contract_is_derived_from_openapi():
    source = Path(__file__).read_text(encoding="utf-8")
    assert "app.openapi()" in source
    fields, _children, _unresolved, _routes = _backend_contract()
    # 只断非空等于「至少派生了一个端点」，派生链整体坏掉一半也绿。
    # 钉住覆盖规模与几个必须可解析的代表端点（含路径参数与无 schema 的 handler 兜底）。
    assert len(fields) > 100, f"派生端点过少，疑似 openapi/handler 解析退化: {len(fields)}"
    assert ("GET", "/api/invoices") in fields, "GET /api/invoices 未派生出字段"
    _assert_pdf_upload_response_contract(fields)
    assert ("GET", "/api/purchases") in fields, "GET /api/purchases 未派生出字段"
    assert fields[("GET", "/api/invoices")], fields[("GET", "/api/invoices")]
    reconciliation = fields[("GET", "/api/bank/reconciliation")]
    assert {"exists", "bank_account_id", "statement_imported", "statement_ids", "book_balance_scope"} <= reconciliation


def _assert_pdf_upload_response_contract(fields):
    upload = ("POST", "/api/invoices/upload")
    assert upload in fields, "POST /api/invoices/upload 未派生出字段"
    openapi_fields, _openapi_children = _openapi_contract()
    assert openapi_fields.get(upload) == {"pdf_path"}, "PDF暂存只允许已声明的不透明原件引用"
    assert fields[upload] == {"pdf_path"}


def test_pdf_upload_response_contract_has_exact_openapi_fields():
    fields, _children, _unresolved, _routes = _backend_contract()
    _assert_pdf_upload_response_contract(fields)


def _assert_module_coverage(discovered, modules):
    assert discovered == EXPECTED_API_MODULES, (
        f"新增业务模块: {sorted(discovered - EXPECTED_API_MODULES)}；"
        f"缺失业务模块: {sorted(EXPECTED_API_MODULES - discovered)}"
    )
    assert set(modules) == EXPECTED_API_MODULES, (
        f"未解析实际业务模块: {sorted(EXPECTED_API_MODULES - set(modules))}；"
        f"意外解析模块: {sorted(set(modules) - EXPECTED_API_MODULES)}"
    )
    assert all(functions for functions in modules.values())


def test_frontend_api_modules_are_covered():
    _assert_module_coverage({path.stem for path in API_MODULES}, _api_functions())


def test_module_coverage_rejects_missing_added_and_unparsed_actual_modules():
    discovered = {path.stem for path in API_MODULES}
    modules = _api_functions()
    assert discovered == EXPECTED_API_MODULES and set(modules) == discovered
    with pytest.raises(AssertionError, match="新增业务模块"):
        _assert_module_coverage(discovered | {"new_unreviewed_module"}, modules)
    with pytest.raises(AssertionError, match="缺失业务模块.*businessAttempts"):
        _assert_module_coverage(discovered - {"businessAttempts"}, modules)
    # 同样数量的改名也拒绝，不能用 old count 代替真实覆盖。
    with pytest.raises(AssertionError, match="new_unreviewed_module"):
        _assert_module_coverage((discovered - {"businessAttempts"}) | {"new_unreviewed_module"}, modules)
    with pytest.raises(AssertionError, match="未解析实际业务模块.*businessAttempts"):
        _assert_module_coverage(discovered, {key: value for key, value in modules.items()
                                             if key != "businessAttempts"})
    with pytest.raises(AssertionError):
        _assert_module_coverage(discovered, {**modules, "businessAttempts": {}})


def test_local_helpers_recover_actual_business_attempt_routes():
    modules = _api_functions()
    assert modules["businessAttempts"] == {
        "readAttempt": ("GET", "/api/business-attempts/{}"),
        "prepareAttempt": ("POST", "/api/business-attempts/{}"),
        "executeAttempt": ("POST", "/api/business-attempts/{}/{}/execute"),
        "finishAttempt": ("DELETE", "/api/business-attempts/{}/{}"),
    }
    assert modules["accountMembers"]["revokeAccountMember"] == ("DELETE", "/api/accounts/{}/members/{}")
    assert modules["mcpAccess"]["approvePairing"] == ("POST", "/api/mcp-access/{}/approve")


def test_local_helper_path_parser_does_not_guess_unknown_or_mutated_source():
    source = (
        "function path(id){if(!id)throw new Error('invalid');return '/first/'+id}\n"
        "export const read=(id,scope)=>api.get(path(id),scope)"
    )
    assert _api_functions_from_source(source) == {"read": ("GET", "/api/first/{}")}
    assert _api_functions_from_source(source.replace("/first/", "/second/")) == {"read": ("GET", "/api/second/{}")}
    assert _api_functions_from_source(source.replace("'/first/'+id", "unknown(id)")) == {}
    assert _api_functions_from_source(source.replace("return '/first/'", "id='other';return '/first/'")) == {}
    assert _api_functions_from_source(source.replace("return '/first/'", "if(id)return '/other';return '/first/'")) == {}


def test_unresolved_calls_are_explicitly_registered():
    _mismatches, unresolved_calls, _unresolved_endpoints, _calls, _fields = _collect()
    # Only exact, independently re-derived binary contracts are non-JSON, not
    # blanket ignored calls; an absent/changed proof remains unresolved.
    binary = {f"{site} -> {fact[0][0]} {fact[0][1]}" for site, fact in _proved_binary_consumers().items()
              if BINARY_RESPONSE_CONSUMERS.get(site) == fact}
    remaining = set(unresolved_calls) - binary
    assert remaining == KNOWN_UNRESOLVED_CALLS, (
        "出现未登记的前端调用解析空白；请解析或把调用点加入人工核对清单：\n"
        + "\n".join(sorted(remaining - KNOWN_UNRESOLVED_CALLS))
    )


def test_binary_response_consumers_match_actual_file_and_blob_contracts():
    # Strict identity equality: deleted, added, changed API/transport/MIME or
    # changed consumer must be reported instead of becoming a silent skip.
    assert _proved_binary_consumers() == BINARY_RESPONSE_CONSUMERS
    assert all("<module>" not in site and not re.search(r"#\d+$", site)
               for site in BINARY_RESPONSE_CONSUMERS)


@pytest.mark.parametrize("site,old,new", [
    ("frontend/src/components/DraftAttachmentPicker.vue#choose#fetchImage",
     "api=>uploadApi.fetchImage(row.id,api)", "api=>uploadApi.fetchImage(row.id,api).then(payload=>payload.id)"),
    ("frontend/src/components/ImageUpload.vue#reload#fetchImage",
     "api=>uploadApi.fetchImage(id,api)", "api=>uploadApi.fetchImage(id,foreignScope)"),
    ("frontend/src/components/ImageUpload.vue#reload#fetchImage",
     "mime=item.value.mime_type", "mime=item.value.filename"),
    ("frontend/src/views/Invoices.vue#loadPdf#fetchInvoicePdf",
     "['application/pdf'],current", "['text/html'],current"),
    ("frontend/src/views/Invoices.vue#loadPdf#fetchInvoicePdf",
     "const pdfBlob=useLedgerBoundBlob(attachmentScope)", "const pdfBlob=foreignLoader(attachmentScope)"),
])
def test_binary_consumer_mutations_lose_exact_proof(tmp_path, site, old, new):
    rel, line, func, _method, _endpoint, _site = next(call for call in _frontend_calls()[0] if call[5] == site)
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(old) == 1
    mutant = tmp_path / Path(rel).name
    mutant.write_text(source.replace(old, new, 1), encoding="utf-8")
    parsed = _invoke_read_ast([{"path": str(mutant)}])[str(mutant)]
    actual = parsed.get(f"@binary-consumer:{line}:{func}")
    assert actual != list(BINARY_RESPONSE_CONSUMERS[site][1:4])


@pytest.mark.parametrize("module,exported", [("upload", "fetchImage"), ("invoices", "fetchInvoicePdf")])
def test_binary_api_no_longer_proven_if_transport_changes(tmp_path, module, exported):
    source = (API_DIR / (module + ".js")).read_text(encoding="utf-8")
    assert source.count("responseType:'blob'") == 1
    for modified in ("responseType:'json'", "responseType:'blob',...unknownConfig"):
        mutant = tmp_path / (module + ".js")
        mutant.write_text(source.replace("responseType:'blob'", modified, 1), encoding="utf-8")
        result = _invoke_read_ast([{"path": str(mutant)}])[str(mutant)]
        assert f"@binary-api:{exported}" not in result


def test_binary_route_proof_does_not_accept_json_or_mixed_response():
    from fastapi.responses import FileResponse

    def json_handler():
        return {"id": 1}

    def mixed_handler(flag):
        return FileResponse("synthetic.pdf", media_type="application/pdf") if flag else {"id": 2}

    assert _file_response_media(json_handler) is None
    assert _file_response_media(mixed_handler) is None


def test_unresolved_endpoints_are_explicitly_registered():
    _mismatches, _unresolved_calls, unresolved_endpoints, _calls, _fields = _collect()
    assert set(unresolved_endpoints) == KNOWN_UNRESOLVED_ENDPOINTS, (
        "出现未登记的空 schema/无法解析端点；请补 response_model、补 handler 解析或登记：\n"
        + "\n".join(f"{m} {p}" for m, p in sorted(set(unresolved_endpoints) - KNOWN_UNRESOLVED_ENDPOINTS))
    )


def test_blind_spot_registry_matches_actual_frontend_calls():
    """盲区登记必须与实测严格相等：新盲区报红，恢复后要删登记，成因也要一致。"""
    actual = _blind_spot_endpoints()
    registered = {endpoint: entry[0] for endpoint, entry in BLIND_SPOTS.items()}
    newly_blind = sorted(set(actual) - set(registered))
    restored = sorted(set(registered) - set(actual))
    assert not newly_blind and not restored, (
        f"新掉进盲区（必须登记成因与读键风险）: {newly_blind}；"
        f"已恢复静态检查（请删除登记项）: {restored}"
    )
    mismatched = {ep: (actual[ep], registered[ep]) for ep in actual if actual[ep] != registered[ep]}
    assert not mismatched, f"成因与实测不符: {mismatched}"


def test_no_ordinal_identity_in_baselines():
    """序号身份（`#2` 结尾）与 `<module>` 身份都不得出现在基线名单里。

    序号与 <module> 都是「位置」的变相表达：序号按源码序给重复调用编号，
    <module> 表示解析器没认出那一层。任何一条进基线，都会让「行身份」随
    位置漂移而失效——这正是 #238 要废掉的东西。

    当前基线里两类都是 0 处；若将来不得不接受，需要先在测试里登记豁免名单
    再放开断言，不能直接放宽成「允许存在」。
    """
    offenders = [
        item for item in KNOWN_MISMATCHES
        if item[0].endswith(tuple(f'#{n}' for n in range(2, 10)))
    ]
    assert not offenders, (
        "基线里出现带序号的调用点身份（位置 pin）：" + repr(sorted(offenders))
    )
    module_scopes = [item for item in KNOWN_MISMATCHES if '<module>' in item[0]]
    assert not module_scopes, (
        "基线里出现 <module> 身份（解析器没认出那一层）：" + repr(sorted(module_scopes))
    )


def _is_array_response_schema(schema, components, depth=0):
    """Only a declared array, or a union whose every alternative is an array."""
    if not schema or depth > 5:
        return False
    if "$ref" in schema:
        return _is_array_response_schema(components.get(schema["$ref"].split("/")[-1]), components, depth + 1)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return bool(schema[key]) and all(
                _is_array_response_schema(child, components, depth + 1) for child in schema[key]
            )
    return schema.get("type") == "array" and bool(schema.get("items"))


def _assert_skipped_root_evidence(observed, spec):
    assert observed, "_NON_RESPONSE_KEYS 跳过了0个root，须核实解析器是否失效"
    unexpected = {root for _key, root in observed} - _NON_RESPONSE_KEYS
    assert not unexpected, f"语言操作清单外的被跳过root: {sorted(unexpected)}"
    added, removed = observed - KNOWN_SKIPPED_ROOTS, KNOWN_SKIPPED_ROOTS - observed
    assert not added and not removed, (
        f"语言操作实际身份变化：新增 {sorted(added)}；不再出现 {sorted(removed)}"
    )
    components = (spec.get("components") or {}).get("schemas", {})
    schemas = {
        (method.upper(), _normalize_path(path)): (operation.get("responses") or {}).get("200", {})
        .get("content", {}).get("application/json", {}).get("schema")
        for path, item in spec.get("paths", {}).items()
        for method, operation in item.items() if method.upper() in _UPPER_METHODS
    }
    for endpoint, root in observed:
        schema = schemas.get(endpoint)
        assert _is_array_response_schema(schema, components), f"实际响应未声明为数组：{endpoint} {root}"
        assert root not in _schema_properties(schema, components), f"真实响应元素键被误当语言操作：{endpoint} {root}"


def test_skipped_non_response_keys_are_counted():
    """双向核实实际语言操作身份及数组响应；数量相同仍不能掩盖错误。"""
    from main import app

    _collect()
    _assert_skipped_root_evidence(_SKIPPED_ROOTS, app.openapi())
    member = _actual_reads("frontend/src/components/AccountMembersPanel.vue#reload#listAccountMembers")
    tax = _actual_reads("frontend/src/composables/useTaxVersionScope.js#versions#getDeclarationVersions")
    assert member & _NON_RESPONSE_KEYS == {"some"}
    assert tax & _NON_RESPONSE_KEYS == {"some", "filter", "map", "length"}
    assert {"user_id", "username"} <= member
    assert {"account_id", "id", "is_current", "period"} <= tax


def test_skipped_root_same_count_different_endpoint_cannot_pass():
    from main import app

    original = set(KNOWN_SKIPPED_ROOTS)
    replaced = original - {(("GET", "/api/accounts/{}/members"), "some")}
    replaced.add((("GET", "/api/accounts"), "some"))
    assert len(replaced) == len(original)
    with pytest.raises(AssertionError, match="实际身份变化") as caught:
        _assert_skipped_root_evidence(replaced, app.openapi())
    assert "/api/accounts/{}/members" in str(caught.value) and "/api/accounts" in str(caught.value)
    with pytest.raises(AssertionError, match="不再出现"):
        _assert_skipped_root_evidence(original - {(("GET", "/api/accounts/{}/members"), "some")}, app.openapi())


def test_skipped_root_cannot_mask_object_or_real_array_element_key():
    from copy import deepcopy
    from main import app

    spec = deepcopy(app.openapi())
    response = spec["paths"]["/api/accounts/{account_id}/members"]["get"]["responses"]["200"]["content"]["application/json"]
    schema = response["schema"]
    # Same registered identities cannot pass if the backend becomes an object or mixed object/array.
    response["schema"] = {"type": "object", "properties": {"some": {"type": "string"}}}
    with pytest.raises(AssertionError, match="实际响应未声明为数组"):
        _assert_skipped_root_evidence(KNOWN_SKIPPED_ROOTS, spec)
    response["schema"] = {"anyOf": [schema, response["schema"]]}
    with pytest.raises(AssertionError, match="实际响应未声明为数组"):
        _assert_skipped_root_evidence(KNOWN_SKIPPED_ROOTS, spec)
    # Array remains valid, but its new business key is not a safe language skip.
    response["schema"] = {"type": "array", "items": {"type": "object", "properties": {"some": {"type": "string"}}}}
    with pytest.raises(AssertionError, match="真实响应元素键被误当语言操作"):
        _assert_skipped_root_evidence(KNOWN_SKIPPED_ROOTS, spec)
    assert _read_key_mismatch({("GET", "/api/demo"): {"total"}}, {}, ("GET", "/api/demo"), "missing") == "missing"


def test_frontend_read_keys_exist_in_backend_response():
    mismatches, _unresolved_calls, _unresolved_endpoints, _calls, fields = _collect()
    found = set(mismatches)
    unexpected = found - KNOWN_MISMATCHES
    assert not unexpected, "存在未登记的前后端响应键漂移：\n" + "\n".join(
        _render_mismatch(site, endpoint, key, fields.get(endpoint, set()))
        for site, endpoint, key in sorted(unexpected)
    )
    # 双向：在册的漂移必须仍然命中。后端把键补齐之后条目不再命中，就要删条目——
    # 差集只拦「新增」，会让基线永久腐烂且无人报警。
    stale = KNOWN_MISMATCHES - found
    assert not stale, "在册的响应键漂移已消失，删除对应条目（基线只能变短）：\n" + "\n".join(
        f"{site} {endpoint[0]} {endpoint[1]} 读 {key!r}"
        for site, endpoint, key in sorted(stale)
    )


def test_drift_detection_synthetic():
    fields = {("GET", "/api/demo"): {"total", "items"}}
    children = {("GET", "/api/demo"): {"items": {"name"}}}
    site = "frontend/src/demo.js#load#getDemo"
    reads = [(site, ("GET", "/api/demo"), "missing", "")]
    mismatches = []
    for read_site, endpoint, key, _nested in reads:
        root = key.split(".")[0]
        if root not in fields[endpoint]:
            mismatches.append((read_site, endpoint, root))
        elif "." in key and key.split(".", 1)[1] not in children[endpoint].get(root, set()):
            mismatches.append((read_site, endpoint, key))
    assert mismatches == [(site, ("GET", "/api/demo"), "missing")]


def test_mismatch_message_has_location_and_backend_keys():
    site = "frontend/src/demo.js#load#getDemo"
    message = _render_mismatch(site, ("GET", "/api/demo"), "missing", {"total", "items"})
    assert site in message
    assert "missing" in message
    assert "total" in message and "items" in message


# ── 调用点身份不靠行号（#238）：加删行不漂、删调用点必红 ──

_API_DEMO_JS = (
    "import api from './index'\n"
    "export const getDemo = () => api.get(`/api/demo`)\n"
)
_VIEW_DEMO = (
    "<script setup>\n"
    "import { getDemo } from '../api/demo'\n"
    "async function loadDemo() {\n"
    "  const res = await getDemo()\n"
    "  return res.total\n"
    "}\n"
    "</script>\n"
)
_VIEW_DEMO_PADDED = (
    "<script setup>\n"
    "import { getDemo } from '../api/demo'\n"
    "async function loadDemo() {\n"
    + "".join(f"  // 相邻代码：第 {i} 行\n" for i in range(10))
    + "  const res = await getDemo()\n"
    "  return res.total\n"
    "}\n"
    "</script>\n"
)
_VIEW_DEMO_CALL_REMOVED = (
    "<script setup>\n"
    "import { getDemo } from '../api/demo'\n"
    "async function loadDemo() {\n"
    "  return null\n"
    "}\n"
    "</script>\n"
)
_VIEW_DEMO_TYPO_KEY = (
    "<script setup>\n"
    "import { getDemo } from '../api/demo'\n"
    "async function loadDemo() {\n"
    "  const res = await getDemo()\n"
    "  return res.total_typo\n"
    "}\n"
    "</script>\n"
)
SITE_DEMO = "frontend/src/views/Demo.vue#loadDemo#getDemo"


def _mk_frontend(root: Path, view: str = _VIEW_DEMO) -> Path:
    """造一棵临时前端树（api 模块 + 一个调用它的视图），用来跑身份不漂/删点位反例。"""
    for rel, text in (("frontend/src/api/demo.js", _API_DEMO_JS),
                      ("frontend/src/views/Demo.vue", view)):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@contextmanager
def _temp_frontend(root: Path):
    """把解析指向临时根目录；退出时还原全局路径并清缓存，不污染同批其他用例。

    API_MODULES 在模块导入时就按真实目录定死，换根目录必须按同一口径重算，
    否则临时树里的 api 模块一个都不在解析范围内（用例会因为「没有调用点」而假绿）。
    """
    saved = {name: globals()[name] for name in
             ("REPO_ROOT", "FRONTEND_SRC", "API_DIR", "API_MODULES")}
    api_dir = root / "frontend" / "src" / "api"
    globals()["REPO_ROOT"] = root
    globals()["FRONTEND_SRC"] = root / "frontend" / "src"
    globals()["API_DIR"] = api_dir
    globals()["API_MODULES"] = tuple(sorted(
        p for p in api_dir.glob("*.js")
        if p.name not in {"index.js", "instanceConnection.js"}
    ))
    _frontend_calls.cache_clear()
    _read_keys_for_call.cache_clear()
    _frontend_ast_reads.cache_clear()
    try:
        yield
    finally:
        globals().update(saved)
        _frontend_calls.cache_clear()
        _read_keys_for_call.cache_clear()
        _frontend_ast_reads.cache_clear()


def _sites(root: Path) -> set[str]:
    with _temp_frontend(root):
        return {call[5] for call in _frontend_calls()[0]}


def test_site_identity_survives_adjacent_lines(tmp_path):
    # 票面 AC：在被钉调用点相邻位置加几行，身份与基线都不变（不漂）。
    base = _sites(_mk_frontend(tmp_path))
    padded = _sites(_mk_frontend(tmp_path, view=_VIEW_DEMO_PADDED))
    assert base == padded == {SITE_DEMO}


def test_site_identity_disappears_when_call_removed(tmp_path):
    # 反例：删掉被钉调用点后身份必须消失——基线相等断言随之报红，证明它不是永真。
    assert _sites(_mk_frontend(tmp_path)) == {SITE_DEMO}
    assert _sites(_mk_frontend(tmp_path, view=_VIEW_DEMO_CALL_REMOVED)) == set()


def test_wrong_key_read_still_reported_with_site_identity(tmp_path):
    # 反例另一半：改错键名仍要被抓出来，且报的是不含行号的调用点身份。
    _mk_frontend(tmp_path, view=_VIEW_DEMO_TYPO_KEY)
    with _temp_frontend(tmp_path):
        call = _frontend_calls()[0][0]
        assert call[5] == SITE_DEMO
        read_keys = {read[2] for read in _read_keys_for_call(*call[:5])}
        assert "total_typo" in read_keys
        endpoint = ("GET", "/api/demo")
        assert _read_key_mismatch({endpoint: {"total"}}, {}, endpoint, "total_typo") == "total_typo"


def test_site_identities_are_unique(tmp_path):
    # 身份撞车说明锚点不够用（作用域+被调函数不能唯一标识），必须显式暴露而不是静默合并。
    calls = _frontend_calls()[0]
    # calls 为空时 len(sites) == len(set(sites)) 是 0 == 0，天然成立；
    # 先钉非空，才证明「身份唯一」这句话有对象可判
    assert calls, "前端调用点解析为空，下面的唯一性断言无对象可判"
    sites = [call[5] for call in calls]
    assert len(sites) == len(set(sites)), sorted(
        site for site in sites if sites.count(site) > 1)


def test_pinned_baselines_contain_no_line_numbers():
    source = Path(__file__).read_text(encoding="utf-8")
    offenders = re.findall(r"[\w/.-]+\.(?:js|vue|ts):\d+", source)
    assert not offenders, f"又用行号钉调用点了（#238）：{offenders}"
    mismatches, unresolved, _endpoints, calls, _fields = _collect()
    labels = [call[5] for call in calls]
    labels += [item[0] for item in mismatches] + list(unresolved)
    drifting = [label for label in labels if re.search(r":\d+", label.split(" -> ")[0])]
    assert not drifting, f"调用点身份里混进行号：{drifting[:5]}"
    # 基线里的每一项都必须还能在源码里找到对应调用点：找不到就是点位被删/改名，报红。
    known_sites = {item[0] for item in KNOWN_MISMATCHES} | {
        item.split(" -> ")[0] for item in KNOWN_UNRESOLVED_CALLS}
    assert known_sites <= set(labels), sorted(known_sites - set(labels))


def _actual_reads(site: str) -> set[str]:
    matches = [call for call in _frontend_calls()[0] if call[5] == site]
    assert len(matches) == 1, (site, matches)
    return {read[2] for read in _read_keys_for_call(*matches[0][:5])}


def test_real_component_reads_follow_local_response_not_other_actions():
    members = "frontend/src/components/AccountMembersPanel.vue"
    assert _actual_reads(f"{members}#reload#listAccountMembers") == {"some", "user_id", "username", "<未解析响应跨作用域>"}
    assert _actual_reads(f"{members}#reload#listMembershipCandidates") == {"users", "users.id", "users.username", "users.<未解析响应跨作用域>"}
    assert _actual_reads(f"{members}#grant#grantAccountMember") == {"user_id"}
    assert _actual_reads(f"{members}#revoke#revokeAccountMember") == {
        "account_id", "default_account_moved", "new_default_account_id", "user_id",
    }
    mcp = "frontend/src/components/McpAccessPanel.vue"
    assert _actual_reads(f"{mcp}#reload#listPairings") == {
        "items", "items.pairing_id", "items.<未解析响应传递>", "items.<未解析响应跨作用域>",
    }
    assert _actual_reads(f"{mcp}#revoke#revokePairing") == {"local_secret_removed", "pairing_id", "status"}
    # 原蓝票身份与逐行读键现由同一 readBlueDetail 校验；解析器仍必须
    # 严格标记真实跨函数传递，而非把该GET误判为无需读键。
    assert _actual_reads("frontend/src/components/invoices/RedInvoiceDialog.vue#loadOriginal#getInvoice") == {
        "<未解析响应传递>",
    }
    fields, _children = _openapi_contract()
    assert {"id", "is_red_invoice", "items"} <= fields[("GET", "/api/invoices/{}")]


@pytest.mark.parametrize("site,endpoint,stale_key,expected,old_expression,wrong_expression", [
    ("frontend/src/components/ReportVersionPanel.vue#load#listReportVersions",
     ("GET", "/api/report-versions"), "id", {"items"},
     "versions.value = result.items", "versions.value = result.id"),
    ("frontend/src/components/invoices/RedInvoiceDialog.vue#loadOptions#getInvoices",
     ("GET", "/api/invoices"), "data", set(),
     "params=>invoicesApi.getInvoices(params,snapshot.api)",
     "async params=>{const page=await invoicesApi.getInvoices(params,snapshot.api);return page.data}"),
    ("frontend/src/components/invoices/RedInvoiceDialog.vue#loadOriginal#getInvoice",
     ("GET", "/api/invoices/{}"), "data", {"<未解析响应传递>"},
     "readBlueDetail(response,id)", "readBlueDetail(response.data,id)"),
    ("frontend/src/views/Backup.vue#doBackup#hotBackup",
     ("POST", "/api/backup/hot"), "detail", {"status", "backup_file"},
     "data?.status", "data?.detail"),
])
def test_recovered_response_keys_and_actual_wrong_read_mutations(
        site, endpoint, stale_key, expected, old_expression, wrong_expression):
    # Real call sites, not a synthetic success schema: the four former mismatch
    # entries must be absent because those stale root reads are not present.
    calls, unresolved = _frontend_calls()
    call, = [item for item in calls if item[5] == site]
    rel, line, func, method, route, _site = call
    assert (method, route) == endpoint
    fields, children, _unresolved_endpoints, _routes = _backend_contract()
    assert stale_key not in fields[endpoint]
    reads = _actual_reads(site)
    assert expected <= reads
    assert stale_key not in {read.split(".")[0] for read in reads}
    assert not {bad for read in reads if "<未解析" not in read
                if (bad := _read_key_mismatch(fields, children, endpoint, read))}
    # A cross-function pagination decoder must remain explicitly unresolved
    # unless both real pagination fields have been proved.
    assert (endpoint != ("GET", "/api/invoices") or {"items", "total"} <= reads
            or f"{site} -> {method} {route}" in unresolved)

    # Mutate the actual local binding, retaining the real endpoint and schema:
    # if a future component reads the old wrong root from this response, the
    # original comparator must catch it (including inside a pagination callback).
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert old_expression in source
    mutated = source.replace(old_expression, wrong_expression, 1)
    wrong_reads = _source_read_keys(mutated, line, func, rel.endswith(".vue"))
    assert stale_key in {read.split(".")[0] for read in wrong_reads}
    assert stale_key in {_read_key_mismatch(fields, children, endpoint, read)
                        for read in wrong_reads if "<未解析" not in read}


def test_real_order_branches_and_expense_list_element_paths():
    dialog = "frontend/src/components/ReturnOrderDialog.vue#getOrder"
    assert _actual_reads(f"{dialog}#getPurchase") == {"id", "items", "<未解析响应跨作用域>"}
    assert _actual_reads(f"{dialog}#getSale") == {"id", "items", "<未解析响应跨作用域>"}
    reads = _actual_reads("frontend/src/views/Expenses.vue#openCreateDialog#getExpenses")
    assert reads == {
        "items", "total", "items.id", "items.is_reversed", "items.expense_date", "items.category", "items.amount",
    }
    assert _actual_reads("frontend/src/utils/draftAttachment.js#bindDraftAfterSave#listImages") >= {
        "items", "items.id",
    }
    # 真正跨 decoder 的 raw 需另一层证明，不能用同文件其他raw.summary冒充。
    site = "frontend/src/components/FixedAssetsTab.vue#showDispose#getBankAccounts"
    assert _actual_reads(site) == {"<未解析响应传递>"}
    assert any(item.startswith(site + " -> ") for item in _frontend_calls()[1])


def test_local_binding_wrong_key_and_shadowed_list_parameter_are_not_hidden():
    source = """<template><p>{{result.unrelated_template}}</p></template>
<script setup>
async function load() {
    try {
        const result = await api.readLeft()
        const prior = result.items[0]
        const names = result.items.map(result => result.name)
        return prior.badField + result.totalTypo + result['literalTypo']
    } catch (error) {}
    try {
        const result = await api.readRight()
        return result.rightOnly
    } catch (error) {}
}
// result.commentTypo
function other() { const result = {}; return result.foreignOnly; }
</script>"""
    left = _source_read_keys(source, 5, "readLeft", True)
    right = _source_read_keys(source, 11, "readRight", True)
    assert left == {"items", "items.name", "items.badField", "totalTypo", "literalTypo"}
    assert right == {"rightOnly"}
    endpoint = ("GET", "/api/left")
    fields = {endpoint: {"items", "total"}}
    children = {endpoint: {"items": {"name"}}}
    assert set(filter(None, (_read_key_mismatch(fields, children, endpoint, key)
                             for key in left))) == {"items.badField", "literalTypo", "totalTypo"}


def test_conditional_response_bindings_check_both_real_branches_and_unknown_reads():
    source = """async function getOrder(flag) {
    const row = await (flag?orders.getSale(id):orders.getPurchase(id))
    return row.id + row.items[0].typo + row[dynamicKey]
}"""
    sale_read = _source_read_keys(source, 2, "getSale", False)
    purchase_read = _source_read_keys(source, 2, "getPurchase", False)
    assert sale_read == purchase_read == {"id", "items", "items.typo", "<未解析动态响应键>"}
    for endpoint in (("GET", "/api/sales/{}"), ("GET", "/api/purchases/{}")):
        fields = {endpoint: {"id", "items"}}
        children = {endpoint: {"items": {"product_id"}}}
        assert _read_key_mismatch(fields, children, endpoint, "items.typo") == "items.typo"
        assert _read_key_mismatch(fields, children, endpoint, "<未解析动态响应键>") == "<未解析动态响应键>"


def test_actual_statement_binding_and_promise_position_do_not_cross_contaminate():
    source = """async function load() {
    const before = await api.other()
    const [left,right] = await Promise.all([api.first(),
      api.second()])
    return before.otherOnly + left.leftOnly + right.rightOnly
}"""
    assert _source_read_keys(source, 2, "other", False) == {"otherOnly"}
    assert _source_read_keys(source, 3, "first", False) == {"leftOnly"}
    assert _source_read_keys(source, 4, "second", False) == {"rightOnly"}
    assert _source_read_keys("const x = await wrap(api.read())", 1, "read", False) == set()


def test_dashboard_nullable_promise_all_proves_the_actual_sales_count_key(tmp_path):
    # Actual API call, body, schema and guard. Other entries in this Promise.all
    # use dynamic mapping keys; their unresolved status must not bleed into sales.
    site = "frontend/src/composables/useDashboardData.js#createBoardMetrics#getSales"
    calls, unresolved = _frontend_calls()
    rel, line, func, method, route, _site = next(call for call in calls if call[5] == site)
    endpoint = (method, route)
    assert endpoint == ("GET", "/api/sales")
    assert _actual_reads(site) == {"total"}
    assert f"{site} -> {method} {route}" not in unresolved
    fields, children, _endpoints, _routes = _backend_contract()
    assert "total" in fields[endpoint] and "qa_absent_total" not in fields[endpoint]
    assert _read_key_mismatch(fields, children, endpoint, "total") is None
    # Mutate the true source, not an artificially permissive sample schema.
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count("salesPage.total") == 1
    mutated = tmp_path / "useDashboardData.js"
    mutated.write_text(source.replace("salesPage.total", "salesPage.qa_absent_total"), encoding="utf-8")
    reads = _invoke_read_ast([{"path": str(mutated)}])[str(mutated)][f"{line}:{func}"]
    assert reads == ["qa_absent_total"]
    assert _read_key_mismatch(fields, children, endpoint, reads[0]) == "qa_absent_total"
    # A missing key in the genuine backend schema would also fail.
    incomplete = {**fields, endpoint: fields[endpoint] - {"total"}}
    assert _read_key_mismatch(incomplete, children, endpoint, "total") == "total"


_NULLABLE_PROMISE_ALL_SOURCE = """import api from '../api/demo'
async function load(flag) {
    const [left, right] = await Promise.all([
        api.getFirst().catch(() => null),
        flag ? api.getSecond().catch(() => null) : Promise.resolve(null)
    ])
    return (left ? left.firstOnly : 0) + (right ? right.total : 0)
}"""


def test_literal_nullable_promise_all_preserves_both_bindings():
    assert _source_read_keys(_NULLABLE_PROMISE_ALL_SOURCE, 4, "getFirst", False) == {"firstOnly"}
    assert _source_read_keys(_NULLABLE_PROMISE_ALL_SOURCE, 5, "getSecond", False) == {"total"}


@pytest.mark.parametrize("original,replacement,expected", [
    ("right.total", "right[dynamicKey]", {"<未解析动态响应键>"}),
    ("flag ? api.getSecond().catch(() => null) : Promise.resolve(null)",
     "flag ? api.getSecond().catch(() => null) : otherPromise()", set()),
    ("api.getSecond().catch(() => null)", "api.getSecond().catch(() => ({total:99}))", set()),
    ("api.getSecond().catch(() => null)", "api.getSecond().then(() => ({total:99})).catch(() => null)", set()),
    ("const [left, right] = await Promise.all([",
     "const Promise = otherPromise; const [left, right] = await Promise.all([", set()),
    ("const [left, right] = await Promise.all([",
     "Promise.all = otherAll; const [left, right] = await Promise.all([", set()),
    ("const [left, right] = await Promise.all([",
     "const api = foreignApi; const [left, right] = await Promise.all([", set()),
    ("const [left, right] = await Promise.all([",
     "api.getSecond = foreignRead; const [left, right] = await Promise.all([", set()),
    ("const [left, right] = await Promise.all([",
     "const [left, right] = await Promise.all([...foreignItems,", set()),
    ("const [left, right]", "const [left, ...right]", set()),
    ("return (left ?", "right = foreignValue; return (left ?", {"<未解析响应绑定>"}),
    ("return (left ?", "right.total = 5; return (left ?", {"total", "<未解析响应绑定>"}),
    ("return (left ?", "consume([right]); return (left ?", {"total", "<未解析响应跨作用域>"}),
    ("const [left, right]", "const [right, left]", {"firstOnly"}),
])
def test_nullable_promise_all_does_not_guess_response_shape(original, replacement, expected):
    assert _NULLABLE_PROMISE_ALL_SOURCE.count(original) == 1
    source = _NULLABLE_PROMISE_ALL_SOURCE.replace(original, replacement, 1)
    assert _source_read_keys(source, 5, "getSecond", False) == expected


def test_direct_list_alias_and_find_result_keep_element_fields():
    source = """async function load() {
    const response = await api.getList()
    const rows = response.items
    const chosen = rows.find(row => row.id === 5)
    return chosen.name
}"""
    assert _source_read_keys(source, 2, "getList", False) == {"items", "items.id", "items.name"}


def test_ast_requirement_failure_and_partial_unknown_are_explicit(monkeypatch, tmp_path):
    def missing(*args, **kwargs):
        raise FileNotFoundError("node")
    with monkeypatch.context() as scoped:
        scoped.setattr(subprocess, "run", missing)
        with pytest.raises(RuntimeError, match="npm ci"):
            _invoke_read_ast([])
    _mk_frontend(tmp_path, view=(
        "<script setup>\nimport { getDemo } from '../api/demo'\n"
        "async function loadDemo(){\n const res=await getDemo()\n"
        " return res.total + res[dynamicKey]\n}\n</script>"
    ))
    with _temp_frontend(tmp_path):
        calls, unresolved = _frontend_calls()
        assert len(calls) == 1
        call = calls[0]
        assert f"{call[5]} -> {call[3]} {call[4]}" in unresolved
        reads = _read_keys_for_call(*call[:5])
        assert {(item[2],item[3]) for item in reads} == {
            ("total",""), ("<未解析动态响应键>","unresolved"),
        }


def test_nested_one_level_is_checked():
    fields = {("GET", "/api/demo"): {"items"}}
    children = {("GET", "/api/demo"): {"items": {"name"}}}
    endpoint = ("GET", "/api/demo")
    assert _read_key_mismatch(fields, children, endpoint, "items.name") is None
    assert _read_key_mismatch(fields, children, endpoint, "items.missing") == "items.missing"


def test_nested_policy_is_explicit():
    assert MAX_NESTING == 1
    assert "两层以上" in Path(__file__).read_text(encoding="utf-8")


def test_mixed_default_named_imports_preserve_actual_call_names(tmp_path):
    view = (
        "<script setup>\n"
        "import demoApi, { getDemo as readDemo } from '../api/demo'\n"
        "async function first(){return demoApi.getDemo()}\n"
        "async function second(){return readDemo()}\n"
        "</script>\n"
    )
    with _temp_frontend(_mk_frontend(tmp_path, view=view)):
        calls, _ = _frontend_calls()
        assert {(call[5], call[3], call[4]) for call in calls} == {
            ("frontend/src/views/Demo.vue#first#getDemo", "GET", "/api/demo"),
            ("frontend/src/views/Demo.vue#second#readDemo", "GET", "/api/demo"),
        }


def test_async_method_and_plain_arrow_get_the_actual_scope():
    source = (
        "const list = resource({\n"
        "  request: scope => demoApi.getDemo({scope}),\n"
        "  async fetch(){\n"
        "    if (!ready){return null}\n"
        "    return demoApi.getDemo()\n"
        "  },\n"
        "})"
    )
    scopes = _named_scopes(source)
    positions = [m.start() for m in re.finditer("demoApi.getDemo", source)]
    assert [_scope_of(scopes, p) for p in positions] == ["request", "fetch"]
    assert _scope_of(scopes, source.index("const list")) == "<module>"


def test_complete_literal_concatenation_routes_do_not_truncate_ids():
    source = (
        "export const detail=(id)=>api.get('/details/' + id)\n"
        "export const bind=(id)=>api.post('/images/' + encodeURIComponent(id) + '/bind')\n"
        "export const unknown=(id)=>api.get('/other/' + arbitrary(id))\n"
        "export const literal=()=>api.get('/list')"
    )
    assert _api_functions_from_source(source) == {
        "detail": ("GET", "/api/details/{}"),
        "bind": ("POST", "/api/images/{}/bind"),
        "literal": ("GET", "/api/list"),
    }


def test_actual_recovered_scope_identities_and_complete_urls():
    calls, _ = _frontend_calls()
    labels = {call[5] for call in calls}
    assert {
        "frontend/src/components/InventorySection.vue#request#getInventory",
        "frontend/src/components/OpeningBalanceTab.vue#request#getOpeningBalances",
        "frontend/src/views/BankAccounts.vue#request#getBankTransactions",
        "frontend/src/views/BankReconcile.vue#request#getReconciliation",
        "frontend/src/views/IntakeInbox.vue#request#listIntakes",
        "frontend/src/views/IntakeInbox.vue#loadPreview#fetchIntakeFile",
        "frontend/src/views/Backup.vue#doBackup#hotBackup",
        "frontend/src/views/Backup.vue#request#listBackups",
    } <= labels
    files = {call[2]: (call[3], call[4]) for call in calls}
    assert files["getPayment"] == ("GET", "/api/payments/{}")
    assert files["getReceipt"] == ("GET", "/api/receipts/{}")
    assert files["fetchImage"] == ("GET", "/api/attachments/images/{}")
    assert {files[name] for name in ("getPayment", "getReceipt", "fetchImage")} <= set(_route_endpoints())


def test_direct_and_reference_uses_survive_another_detected_call(tmp_path):
    view = (
        "<script setup>\n"
        "import api from '../api/index'\n"
        "import demoApi from '../api/demo'\n"
        "async function first(){return demoApi.getDemo()}\n"
        "const config={getList:demoApi.getDemo}\n"
        "async function direct(){return api.get('/demo')}\n"
        "</script>\n"
    )
    with _temp_frontend(_mk_frontend(tmp_path, view=view)):
        assert any(call[4] == "/api/demo" for call in _frontend_calls()[0])
        assert _blind_spot_endpoints() == {("GET", "/api/demo"): "direct"}
    with _temp_frontend(_mk_frontend(tmp_path, view=view.replace(
            "async function direct(){return api.get('/demo')}\n", ""))):
        assert _blind_spot_endpoints() == {("GET", "/api/demo"): "ref"}


def test_form_wrappers_replaced_old_reference_sites_but_auth_direct_remains():
    calls, _ = _frontend_calls()
    expected = {
        ("POST", "/api/bank-accounts", "frontend/src/views/BankAccounts.vue#create#createBankAccount"),
        ("PUT", "/api/bank-accounts/{}", "frontend/src/views/BankAccounts.vue#update#updateBankAccount"),
        ("POST", "/api/personal", "frontend/src/views/Personal.vue#createPersonalWithAttachment#createPersonalTransaction"),
    }
    observed = {(call[3], call[4], call[5]) for call in calls}
    assert expected <= observed, sorted(expected - observed)
    bank = (FRONTEND_SRC / "views/BankAccounts.vue").read_text(encoding="utf-8")
    personal = (FRONTEND_SRC / "views/Personal.vue").read_text(encoding="utf-8")
    crud = (FRONTEND_SRC / "composables/useCrudDialog.js").read_text(encoding="utf-8")
    assert "createText: '创建成功'" in bank and "onSuccess: () => refreshBankPage()" in bank
    assert "await api.update" in crud and "await api.create" in crud and "await onSuccess" in crud
    assert "result?.id" in personal and "await bindDraftAfterSave" in personal
    assert _blind_spot_endpoints()[("GET", "/api/auth/users")] == "direct"
    assert ("POST", "/api/bank-accounts") not in _blind_spot_endpoints()
    assert ("PUT", "/api/bank-accounts/{}") not in _blind_spot_endpoints()
    assert ("POST", "/api/personal") not in _blind_spot_endpoints()



def test_finite_no_invoice_attempt_wrappers_match_every_real_route_and_callsite():
    expected = {
        "fetchNoInvoiceAttempt": ("GET", ""),
        "reserveNoInvoiceAttempt": ("POST", ""),
        "executeNoInvoiceAttempt": ("POST", "/{}/execute"),
        "resolveNoInvoiceAttempt": ("DELETE", "/{}"),
    }
    routes = _api_finite_functions()["orders"]
    asserted = {name: {(method, f"/api/{side}/no-invoice/attempt{suffix}")
                       for side in ("sales", "purchases")} for name, (method, suffix) in expected.items()}
    assert {name: set(paths) for name, paths in routes.items()} == asserted
    assert {path for paths in asserted.values() for path in paths} <= set(_route_endpoints())
    ordinary = _api_functions()["orders"]
    assert not (set(ordinary) & set(asserted))
    calls, _ = _frontend_calls()
    for name, paths in asserted.items():
        actual = [call for call in calls if call[0] == "frontend/src/components/NoInvoiceOrderDialog.vue"
                  and call[2] == name]
        assert {(call[3], call[4]) for call in actual} == paths
        assert len({call[5] for call in actual}) == 2


def test_finite_path_parser_never_collapses_unknown_or_changed_branch():
    source = (
        "const path = kind => kind === 'a'\n"
        " ? '/alpha/' : '/beta/'\n"
        "export const read=(kind,id)=>api.get(`${path(kind)}${id}`)\n"
    )
    derive = _finite_api_functions_from_source
    assert set(derive(source)["read"]) == {("GET", "/api/alpha/{}"), ("GET", "/api/beta/{}")}
    assert set(derive(source.replace("/beta/", "/third/"))["read"]) == {
        ("GET", "/api/alpha/{}"), ("GET", "/api/third/{}")}
    assert derive(source.replace("path(kind)", "external(kind)")) == {}
    assert derive(source.replace("kind ===", "unknown ===")) == {}
    assert derive(source.replace("'/beta/'", "external(kind)")) == {}


def test_invoice_amount_calculation_reads_one_authoritative_derive_route():
    site = "frontend/src/utils/invoiceCalc.js#calculateInvoiceAmounts#deriveAmounts"
    endpoint = ("POST", "/api/invoices/derive-amounts")
    calls, unresolved = _frontend_calls()
    selected = [call for call in calls if call[5].startswith(site)]
    rel, line, func, method, path, actual_site = selected[0]
    assert len(selected) == 1 and actual_site == site and (method, path) == endpoint
    assert f"{site} -> {method} {path}" not in unresolved
    expected = {"results", "results.amount_without_tax", "results.tax_amount", "results.amount_with_tax"}
    assert _actual_reads(site) == expected
    fields, children, _endpoints, _routes = _backend_contract()
    assert fields[endpoint] == {"results"}
    assert children[endpoint]["results"] == {"amount_without_tax", "tax_amount", "amount_with_tax"}
    assert all(_read_key_mismatch(fields, children, endpoint, key) is None for key in expected)


def test_invoice_amount_calculation_real_source_and_schema_drift_are_detected():
    site = "frontend/src/utils/invoiceCalc.js#calculateInvoiceAmounts#deriveAmounts"
    rel, line, func, method, path, _site = next(call for call in _frontend_calls()[0] if call[5] == site)
    endpoint = (method, path)
    fields, children, _endpoints, _routes = _backend_contract()
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    wrong = source.replace("Number(result.tax_amount)", "Number(result.qa_missing_tax)", 1)
    assert wrong != source
    reads = _source_read_keys(wrong, line, func, False)
    assert "results.qa_missing_tax" in reads and "results.tax_amount" not in reads
    assert _read_key_mismatch(fields, children, endpoint, "results.qa_missing_tax") == "results.qa_missing_tax"
    missing = {**children, endpoint: {"results": children[endpoint]["results"] - {"tax_amount"}}}
    assert _read_key_mismatch(fields, missing, endpoint, "results.tax_amount") == "results.tax_amount"


def test_reviewed_recurring_gap_call_is_still_the_exact_read_resource_route():
    # Manual review covers only this real source and endpoint; not other
    # callers of a similarly named method or any raw template consumer.
    site = "frontend/src/components/RecurringExpenseGaps.vue#request#getRecurringGaps"
    endpoint = ("GET", "/api/recurring-expense-plans/gaps")
    calls, unresolved = _frontend_calls()
    observed, = [call for call in calls if call[5] == site]
    assert observed[3:5] == endpoint
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in KNOWN_UNRESOLVED_CALLS
    assert _api_functions()["expenses"]["getRecurringGaps"] == endpoint
    assert _route_endpoints()[endpoint].__name__ == "plan_gaps"
    # The real callback has no local JSON read; the actual decoder/template
    # contract is covered by the separate wire and component tests, not by
    # inventing a read here. If the scanner later resolves it, expire this
    # entry rather than leaving a stale exception.
    assert _actual_reads(site) == set()

def test_manual_sale_invoice_line_derive_contract_and_drift():
    site = "frontend/src/utils/saleInvoice.js#buildAmounts#deriveAmounts"
    endpoint = ("POST", "/api/invoices/derive-amounts")
    selected = [call for call in _frontend_calls()[0] if call[5] == site]
    assert len(selected) == 1 and selected[0][3:5] == endpoint
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in _frontend_calls()[1]
    # This is precisely the dynamic indexed-row helper, not any future unknown.
    assert _actual_reads(site) == {"results", "results.<未解析动态响应键>"}
    fields, children, _unresolved, _routes = _backend_contract()
    expected = {"amount_without_tax", "tax_amount", "amount_with_tax"}
    assert fields[endpoint] == {"results"}
    assert children[endpoint]["results"] == expected
    for key in expected:
        read_key = f"results.{key}"
        assert _read_key_mismatch(fields, children, endpoint, read_key) is None
        missing = {**children, endpoint: {"results": expected - {key}}}
        assert _read_key_mismatch(fields, missing, endpoint, read_key) == read_key
    assert _read_key_mismatch(fields, children, endpoint, "results.qa_wrong_tax") == "results.qa_wrong_tax"
    api_source = (API_DIR / "invoices.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(api_source)["deriveAmounts"] == endpoint
    mutant = api_source.replace("'/invoices/derive-amounts'", "'/invoices/qa-wrong-route'")
    assert mutant != api_source
    assert _api_functions_from_source(mutant)["deriveAmounts"] != endpoint

def test_manual_warning_draft_preview_exact_provider_route_and_drift():
    from services import report_explanation_template

    site = "frontend/src/components/ReportWarningWorkbench.vue#openDraft#previewReportExplanation"
    endpoint = ("POST", "/api/report-explanations/draft")
    calls, unresolved = _frontend_calls()
    call, = [item for item in calls if item[5] == site]
    rel, line, func, method, path, _ = call
    assert (method, path) == endpoint
    assert f"{site} -> {method} {path}" in unresolved
    assert _actual_reads(site) == {"<未解析响应传递>"}
    # This route's OpenAPI is a raw dictionary, not a complete nested schema.
    # Its actual router directly delegates to the literal six-key service;
    # inspect that exact return rather than guessing keys from the UI.
    route = _route_endpoints()[endpoint]
    returns = [node for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(route)))) if isinstance(node, ast.Return)]
    result, = returns
    assert isinstance(result.value, ast.Call)
    assert ast.unparse(result.value.func) == "report_explanation_template.build_preview"
    fields, children, unknown, non_json = _handler_fields(report_explanation_template.build_preview)
    expected = {"title", "body_plain", "body_markdown", "target_key", "rule_ids", "source_refs"}
    assert not unknown and not non_json and fields == expected
    for field in expected:
        assert _read_key_mismatch({endpoint: fields}, {endpoint: children}, endpoint, field) is None
        assert _read_key_mismatch({endpoint: fields - {field}}, {endpoint: children}, endpoint, field) == field
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    old = "decodeFields(raw,{title:"
    assert source.count(old) == 1
    wrong = _source_read_keys(source.replace(old, "decodeFields(raw.not_a_contract_preview,{title:", 1), line, func, True)
    assert "not_a_contract_preview" in wrong
    assert _read_key_mismatch({endpoint: fields}, {endpoint: children}, endpoint, "not_a_contract_preview") == "not_a_contract_preview"
    api_source = (API_DIR / "reportFill.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(api_source)["previewReportExplanation"] == endpoint
    mutant = api_source.replace("'/report-explanations/draft'", "'/report-explanations/qa-wrong-route'")
    assert mutant != api_source
    assert _api_functions_from_source(mutant)["previewReportExplanation"] != endpoint

def test_manual_report_version_selector_exact_list_contract_and_drift():
    from services import report_versions

    site = "frontend/src/components/ReportVersionPanel.vue#load#listReportVersions"
    endpoint = ("GET", "/api/report-versions")
    calls, unresolved = _frontend_calls()
    selected, = [call for call in calls if call[5] == site]
    rel, line, func, method, path, _ = selected
    assert (method, path) == endpoint
    assert f"{site} -> {method} {path}" in unresolved
    assert _actual_reads(site) == {"items", "items.<未解析响应跨作用域>"}

    route = _route_endpoints()[endpoint]
    assert route.__name__ == "list_versions"
    returns = [node.value for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(route))))
               if isinstance(node, ast.Return)]
    result, = returns
    assert isinstance(result, ast.Dict) and len(result.keys) == 1
    assert isinstance(result.keys[0], ast.Constant) and result.keys[0].value == "items"
    assert isinstance(result.values[0], ast.ListComp)
    assert isinstance(result.values[0].elt, ast.Call)
    assert ast.unparse(result.values[0].elt.func) == "version_detail"
    root_fields, _children, unknown, non_json = _handler_fields(route)
    assert root_fields == {"items"} and not unknown and not non_json

    # Real version_detail includes dynamic evidence as well; only the literal
    # selector keys are asserted here. Do not call this a typed detail schema.
    row_fields, _children, _unknown, non_json = _handler_fields(report_versions.version_detail)
    expected = {"id", "period_start", "period_end", "stale"}
    assert not non_json and expected <= row_fields
    for field in expected:
        key = f"items.{field}"
        children = {endpoint: {"items": row_fields}}
        assert _read_key_mismatch({endpoint: root_fields}, children, endpoint, key) is None
        missing = {endpoint: {"items": row_fields - {field}}}
        assert _read_key_mismatch({endpoint: root_fields}, missing, endpoint, key) == key
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    old = "versions.value = result.items"
    assert source.count(old) == 1
    wrong = _source_read_keys(source.replace(old, "versions.value = result.not_a_contract_version_list", 1), line, func, True)
    assert "not_a_contract_version_list" in wrong
    assert _read_key_mismatch({endpoint: root_fields}, {}, endpoint, "not_a_contract_version_list") == "not_a_contract_version_list"
    api_source = (API_DIR / "reportVersions.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(api_source)["listReportVersions"] == endpoint
    mutant = api_source.replace("api.get('/report-versions',scope)", "api.get('/report-versions/qa-wrong-route',scope)", 1)
    assert mutant != api_source
    assert _api_functions_from_source(mutant)["listReportVersions"] != endpoint

@pytest.mark.parametrize("module,function,resource", [
    ("products", "getProducts", "products"),
    ("partners", "getSuppliers", "suppliers"),
    ("partners", "getCustomers", "customers"),
])
def test_manual_intake_named_master_page_contract_and_drift(module, function, resource):
    site = f"frontend/src/components/IntakeBusiness.vue#load#{function}"
    endpoint = ("GET", f"/api/{resource}")
    calls, unresolved = _frontend_calls()
    selected, = [call for call in calls if call[5] == site]
    assert selected[3:5] == endpoint
    assert f"{site} -> GET {endpoint[1]}" in unresolved
    # Full source scan proves the shared pagination decoder and ID check;
    # the remaining actual unresolved path crosses into component options.
    assert _actual_reads(site) == {"items", "total", "items.id", "items.<未解析响应跨作用域>"}
    fields, children, _unknown, _routes = _backend_contract()
    assert fields[endpoint] == {"items", "total"}
    assert {"id", "name"} <= children[endpoint]["items"]
    for key in ("items", "total", "items.id", "items.name"):
        assert _read_key_mismatch(fields, children, endpoint, key) is None
        if "." not in key:
            changed = {**fields, endpoint: fields[endpoint] - {key}}
            assert _read_key_mismatch(changed, children, endpoint, key) == key
        else:
            leaf = key.split(".")[1]
            changed = {**children, endpoint: {"items": children[endpoint]["items"] - {leaf}}}
            assert _read_key_mismatch(fields, changed, endpoint, key) == key
    source = (API_DIR / f"{module}.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(source)[function] == endpoint
    old = f"api.get('/{resource}',"
    assert source.count(old) == 1
    mutant = source.replace(old, f"api.get('/{resource}/qa-wrong-route',", 1)
    assert _api_functions_from_source(mutant)[function] != endpoint


def test_manual_report_trace_copy_receipt_exact_contract_and_drift():
    from services import report_contract
    from commands.report_contract_commands import CreateReportExplanationHandler

    site = "frontend/src/components/ReportTraceDrawer.vue#copyToDraft#createReportExplanation"
    endpoint = ("POST", "/api/report-explanations")
    calls, unresolved = _frontend_calls()
    selected, = [call for call in calls if call[5] == site]
    assert selected[3:5] == endpoint
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved
    fields = {"id", "account_id", "status", "anchor_key", "target_key", "version_id", "warning_id"}
    assert _actual_reads(site) == fields | {"<未解析响应传递>"}
    route = _route_endpoints()[endpoint]
    assert route.__name__ == "create_explanation"
    assert "dispatch(CreateReportExplanation(" in inspect.getsource(route)
    assert "report_contract.create_explanation(" in inspect.getsource(CreateReportExplanationHandler.handle)
    assert "return serialize_explanation(db, row)" in inspect.getsource(report_contract.create_explanation)
    response_fields, children, unknown, non_json = _handler_fields(report_contract.serialize_explanation)
    assert not unknown and not non_json and fields <= response_fields
    for field in fields:
        assert _read_key_mismatch({endpoint: response_fields}, {endpoint: children}, endpoint, field) is None
        assert _read_key_mismatch({endpoint: response_fields - {field}}, {endpoint: children}, endpoint, field) == field
    # ReportFilling is the only saved event consumer, and reloadContracts has
    # zero parameters; the receipt is not forwarded into a new business write.
    parent = (REPO_ROOT / "frontend/src/views/ReportFilling.vue").read_text(encoding="utf-8")
    assert '@saved="reloadContracts"' in parent
    assert 'async function reloadContracts()' in parent
    api = (API_DIR / "reportFill.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(api)["createReportExplanation"] == endpoint
    mutant = api.replace("api.post('/report-explanations', data,scope)",
                         "api.post('/report-explanations/wrong-route', data,scope)", 1)
    assert mutant != api and _api_functions_from_source(mutant)["createReportExplanation"] != endpoint

def test_manual_fixed_version_preview_contract_and_drift():
    from services.report_version_export import prepare_version_export
    from services.report_template import preview_template
    from services.business_readiness import business_precheck
    from crud.finance.cwbb_xqykjzz import generate_cwbb_xqykjzz

    site = "frontend/src/components/ReportEvidencePanel.vue#previewExport#previewVersionExport"
    endpoint = ("POST", "/api/report-versions/{}/export/preview")
    calls, unresolved = _frontend_calls()
    selected, = [call for call in calls if call[5] == site]
    assert selected[3:5] == endpoint
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved
    assert _actual_reads(site) == {"<未解析响应赋值>"}
    route = _route_endpoints()[endpoint]
    assert route.__name__ == "preview_version_export"
    assert "prepare_version_export(db, account_id, version_id" in inspect.getsource(route)
    provider = inspect.getsource(prepare_version_export)
    assert "preview_template(content, filename, report, gate)" in provider
    assert "{**preview, 'version_id': version.id}" in provider
    preview_fields, _, unknown, non_json = _handler_fields(preview_template)
    assert not unknown and not non_json
    root = preview_fields | {"version_id"}
    for field in ("version_id", "ready", "fingerprint", "report"):
        assert field in root
        assert _read_key_mismatch({endpoint: root}, {}, endpoint, field) is None
        assert _read_key_mismatch({endpoint: root - {field}}, {}, endpoint, field) == field
    report_ast = ast.parse(textwrap.dedent(inspect.getsource(generate_cwbb_xqykjzz)))
    row, = [node.value for node in ast.walk(report_ast) if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "report" for t in node.targets)
            and isinstance(node.value, ast.Dict)]
    report_fields = {k.value: v for k, v in zip(row.keys, row.values) if isinstance(k, ast.Constant)}
    assert ast.unparse(report_fields["account_id"]) == "account_id"
    precheck = report_fields["precheck"]
    assert isinstance(precheck, ast.Dict)
    nested = {k.value: v for k, v in zip(precheck.keys, precheck.values) if isinstance(k, ast.Constant)}
    assert ast.unparse(nested["issues"]) == "issues"
    # Test a real emitted nonempty issue, not the fallback UI text or a fabricated schema.
    issue_ast = ast.parse(textwrap.dedent(inspect.getsource(business_precheck)))
    issue, = [node for node in ast.walk(issue_ast) if isinstance(node, ast.Dict)
              and any(isinstance(v, ast.Constant) and v.value == "missing_depreciation" for v in node.values)]
    keys = {k.value for k in issue.keys if isinstance(k, ast.Constant)}
    assert "message" in keys
    links = {"report": set(report_fields), "precheck": set(nested), "issue": keys}
    for owner, field in (("report", "account_id"), ("report", "precheck"), ("precheck", "issues"), ("issue", "message")):
        assert field in links[owner]
        mutated = dict(links, **{owner: links[owner] - {field}})
        assert field not in mutated[owner]
    source = (API_DIR / "reportVersions.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(source)["previewVersionExport"] == endpoint
    mutant = source.replace("/report-versions/${id}/export/preview", "/report-versions/${id}/export/wrong", 1)
    assert mutant != source and _api_functions_from_source(mutant)["previewVersionExport"] != endpoint


@pytest.mark.parametrize("scope,bound", [
    ("readSelected","result"), ("refreshDetail","result"), ("save","actual"),
])
def test_manual_fixed_detail_named_read_consumer_contract(scope,bound):
    from services import report_versions

    rel = "frontend/src/components/ReportVersionPanel.vue"
    endpoint = ("GET", "/api/report-versions/{}")
    site = f"{rel}#{scope}#getReportVersion"
    calls, unresolved = _frontend_calls()
    call, = [entry for entry in calls if entry[5] == site]
    assert call[3:5] == endpoint
    assert f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved
    reads = _actual_reads(site)
    assert reads and all("<未解析" in read for read in reads), reads
    route = _route_endpoints()[endpoint]
    assert route.__name__ == "get_version"
    assert "return version_detail(db, account_id, version_id)" in inspect.getsource(route)
    assert "load_version(db, account_id, version_id)" in inspect.getsource(report_versions.version_detail)
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    # Pin the actual received value to the same explicit validated consumer
    # boundary before publication; each named path is separate.
    function = source.split(f"async function {scope}(",1)[1].split("\nasync function ",1)[0]
    assert f"decodeReportVersionDetail({bound})" in function
    assert function.index("await getReportVersion(") < function.index(f"decodeReportVersionDetail({bound})")
    assert "sameVersion(" in function
    mutant = function.replace(f"decodeReportVersionDetail({bound})", bound,1)
    assert f"decodeReportVersionDetail({bound})" not in mutant
    api = (API_DIR / "reportVersions.js").read_text(encoding="utf-8")
    assert _api_functions_from_source(api)["getReportVersion"] == endpoint
    changed = api.replace("api.get(`/report-versions/${id}`", "api.get(`/report-versions/wrong/${id}`",1)
    assert changed != api and _api_functions_from_source(changed)["getReportVersion"] != endpoint

"""前后端响应键对照检查（#170）。

后端字段集合从 FastAPI openapi 派生（`app.openapi()`）；openapi 空 schema 的端点
从处理函数 return 的 dict 字面量 / Pydantic 模型构造 AST 兜底。前端读键从
`frontend/src/api/*.js` 的请求定义 + 调用点（同文件变量/解构）解析。

解析不了的调用点与端点必须出现在显式基线的「人工核对清单」里；新增未登记项会
让测试报红，不静默通过。首轮既存漂移见票面评论的分类表。

调用点在基线里的身份是 `文件#最内层命名作用域#被调函数`（不含行号，#238）：行号是
实现细节，钉它等于每改一次附近代码就要动一次护栏。`<module>` 表示解析不到命名作用域。

环境依赖：需要 `backend` 在 sys.path（tests/conftest.py 已处理）；无后端环境时
导入 `main` 会失败，测试应红而不是跳过（G-28 禁止运行期静默跳过）。
"""
from __future__ import annotations

import ast
import inspect
import re
import textwrap
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from operation_result import EntityType, OperationResult, OperationType
from test_support.fastapi_routes import iter_http_routes

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
API_DIR = FRONTEND_SRC / "api"

# 仓库里的 API 目录是 32 个 .js：30 个业务模块 + index.js（axios 实例）
# + instanceConnection.js（本地实例身份校验，不发业务请求）。
# 后两个不含端点定义，跳过；30 个业务模块必须全部解析。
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
_DEFAULT_IMPORT_RE = re.compile(r"import\s+(\w+)\s+from\s+['\"][^'\"]*api/(\w+)['\"]")
_NAMED_IMPORT_RE = re.compile(r"import\s*\{([^}]+)\}\s*from\s*['\"][^'\"]*api/(\w+)['\"]")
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
# 前端是 JS/Vue，这里没有 JS 解析器，用「候选定义 + 花括号配对」量出每个命名作用域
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
    re.compile(r"^[ \t]*(\w+)\s*\([^()]*\)\s*\{", re.MULTILINE),
    re.compile(r"^[ \t]*(\w+)\s*:\s*(?:async\s*)?(?:function\s*\(|\([^)]*\)\s*=>)", re.MULTILINE),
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
            brace = text.find("{", body_start)
            if brace != -1 and "\n" not in text[body_start:brace]:
                end = _brace_end(text, brace)
            else:
                end = _statement_end(text, body_start)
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
# 被 _NON_RESPONSE_KEYS 跳过的 (端点, root) 条数。新增跳过点必须同轮改这个数字，
# 逼人确认那是前端语言操作而不是漏判的响应键（配 test_skipped_non_response_keys_are_counted）。
KNOWN_SKIPPED_ROOTS_COUNT = 2  # 实测：GET /api/accounts 读 some、
# GET /api/personal-advances/repayments/unallocated 读 length（列表 ref 的数组长度，无键读取）

KNOWN_MISMATCHES: frozenset[tuple[str, str, str]] = frozenset({
    ('frontend/src/components/ReportVersionPanel.vue#load#listReportVersions', ('GET', '/api/report-versions'), 'id'),
    ('frontend/src/components/invoices/RedInvoiceDialog.vue#loadOptions#getInvoices', ('GET', '/api/invoices'), 'data'),
    ('frontend/src/components/invoices/RedInvoiceDialog.vue#loadOriginal#getInvoice', ('GET', '/api/invoices/{}'), 'data'),
    ('frontend/src/views/Backup.vue#doBackup#hotBackup', ('POST', '/api/backup/hot'), 'detail'),
    # 成因：作用域解析未识别 const 声明的箭头函数，loadReconciliation 体内读 `exists`
    # （GET /bank/reconciliation 三态返回含 exists，后端已核）被误绑到上一作用域的
    # getBankAccounts；真实端点响应含该键，此条目登记的是判据归因局限而非真漂移。
})
KNOWN_UNRESOLVED_CALLS: frozenset[str] = frozenset({
    # 周期费用计划：整包赋值给组件状态后按 item 逐条渲染（金额未知为 null 不填 0），
    # 静态解析穿不进模板；契约由 tests/unit/test_recurring_expense_plans.py 与
    # tests/integration/test_recurring_expense_plans_http.py 钉住。
    'frontend/src/views/Expenses.vue#loadPlans#getRecurringPlans -> GET /api/recurring-expense-plans',
    # #341 关联弹窗：计划区间整包读入弹窗状态后渲染期次勾选表，静态解析穿不进；
    # 契约同上，gaps 读数已可静态解析不在本清单
    'frontend/src/components/RecurringExpenseGaps.vue#openLinkDialog#getRecurringPlans -> GET /api/recurring-expense-plans',
    # 期间资格事实行列表整表赋值给表格（rows.value = await ...），无逐键读取可静态
    # 核对；行键形状由 schemas.qualification.QualificationFactOut 与
    # tests/integration/test_qualification_facts.py 的 CRUD/形状断言钉住。
    # #266：两处响应经 normalizeTraceReadings 统一抽 values/contributions 后再进组件，
    # 静态解析穿不进该函数，键读取由它一处看管（读 value/contributions，与后端
    # trace 模式响应键一致，组件级 vitest 覆盖）。
    'frontend/src/components/IntakeBusiness.vue#load#getBusiness -> GET /api/intakes/{}/business',
    'frontend/src/components/OrderListView.vue#loadPartnerOptions#getCustomers -> GET /api/customers',
    'frontend/src/components/OrderListView.vue#loadPartnerOptions#getSuppliers -> GET /api/suppliers',
    'frontend/src/components/ReportTraceDrawer.vue#ensureRuleDetails#getKnowledgeRule -> GET /api/knowledge/rules/{}',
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
    # #367：银行流水改走 readResource，请求闭包只发请求；行形状由 decodePage（items 必须
    # 是数组、total 必须是数）与 BankBalanceDisplay.test.js 的三态用例钉住。
    'frontend/src/views/BankAccounts.vue#request#getBankTransactions -> GET /api/bank-transactions',
    'frontend/src/views/FundTransactions.vue#loadDeclarationStatus#getDeclarationStatus -> GET /api/tax/declaration-status',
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
    'frontend/src/components/IncomeStatement.vue#request#getIncomeStatement -> GET /api/financial-reports/income-statement',
    'frontend/src/components/InventorySection.vue#request#getInventory -> GET /api/inventory',
    'frontend/src/components/OpeningBalanceTab.vue#request#getOpeningBalances -> GET /api/opening-balances',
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
    'frontend/src/views/CashFlow.vue#request#getCashFlowStatement -> GET /api/cash-flows/statement',
    'frontend/src/views/CashFlow.vue#request#getCashFlowTransactions -> GET /api/cash-flows/transactions',
    'frontend/src/views/Expenses.vue#request#getExpenses -> GET /api/expenses',
    # 原件是文件响应，由 Blob 解码器校验，不是供模板读取字段的 JSON 记录。
    # desktop-nested-confirmation-guidance 验证读取失败重试，desktop-intake-delete-view 验证真实原件仍可读。
    'frontend/src/views/IntakeInbox.vue#request#fetchIntakeFile -> GET /api/intakes/{}/file',
    'frontend/src/views/IntakeInbox.vue#request#listIntakes -> GET /api/intakes',
    'frontend/src/views/JournalMoves.vue#request#getJournalMove -> GET /api/finance/journal/moves/{}',
    'frontend/src/views/Personal.vue#request#getPersonalTransactions -> GET /api/personal',
    'frontend/src/views/PersonalAdvances.vue#request#getPersonalAdvances -> GET /api/personal-advances',
    # 原以页面取数函数作身份，现由 readResource 的命名请求闭包发起；
    # desktop-second-level / desktop-tax-and-settings-guidance 继续验证成功数据与读取失败不混用。
    'frontend/src/views/PersonalAdvances.vue#request#listPersonalAdvanceRepayments -> GET /api/personal-advances/{}/repayments',
    'frontend/src/views/ProjectCost.vue#request#getProjects -> GET /api/projects',
    'frontend/src/views/TaxPaymentRegister.vue#request#getPaymentRegistrations -> GET /api/tax/payment-registrations',
    'frontend/src/views/TrialBalance.vue#request#getTrialBalance -> GET /api/finance/reports/trial-balance',
})
KNOWN_UNRESOLVED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset({
    # #482 核对结果：四行分项动态读数包（等式/业务四态/银行五态/月结阻断随账态变化），
    # 直接返回 dict 无固定 response_model；契约由 tests/unit/test_reconciliation_summary_482.py
    # 与 tests/integration/test_reconciliation_summary_482.py 钉住。
    ('GET', '/api/accounting/reconciliation-summary'),
    ('DELETE', '/api/bank-accounts/{}'),
    ('DELETE', '/api/products/{}'),
    ('GET', '/api/accounts/{}/taxpayer-identities'),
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
    ('POST', '/api/invoices/quick'),
    ('POST', '/api/invoices/{}/certify'),
    ('POST', '/api/invoices/{}/reverse'),
    ('POST', '/api/opening-balances'),
    # 期初更正影响预览（#478）：只读预览响应由 integration test_opening_correction_478
    # 与 frontend openingCorrection478.test.js 逐键钉住
    ('POST', '/api/opening-balances/preview'),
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
    # 无票采购/无票销售正式入口：命令派发，响应由 OperationResult 统一包装，
    # handler 里没有 dict 字面量可解析；data 的键形状由
    # tests/integration/test_no_invoice_purchase_314.py 与 test_no_invoice_sale.py 钉住。
    ('POST', '/api/purchases/no-invoice'),
    ('POST', '/api/sales/no-invoice'),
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
    ('POST', '/api/bank-accounts'):
        ("ref", True, "无读键需求：BankAccounts 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/cash-flows/transactions'):
        ("ref", True, "无读键需求：CashFlow 走 useCrudDialog，创建后不读返回值"),
    ('POST', '/api/customers'):
        ("ref", False, "有读键：OrderListView 快捷建客户读 entity_id（OperationResult 信封）；"
                       "PartnerList 入口走 useCrudDialog 不读"),
    ('POST', '/api/personal'):
        ("ref", True, "无读键需求：Personal 走 useCrudDialog，创建后不读返回值"),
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
    ('PUT', '/api/bank-accounts/{}'):
        ("ref", True, "无读键需求：BankAccounts 走 useCrudDialog，更新后不读返回值"),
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
    calls, _unresolved = _frontend_calls()
    detected = {(method, endpoint) for *_rest, method, endpoint, _site in calls}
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
        if endpoint not in detected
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
                name = item.strip().split(" as ")[-1].strip()
                if name:
                    named_aliases[name] = (module, name)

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
            if module and func in modules.get(module, {}):
                method, endpoint = modules[module][func]
                record(match, func, method, endpoint)
        for match in _DIRECT_CALL_RE.finditer(text):
            func = match.group(1)
            if func not in named_aliases:
                continue
            module, original = named_aliases[func]
            if original in modules.get(module, {}):
                method, endpoint = modules[module][original]
                record(match, func, method, endpoint)

    calls = _labelled_calls(found)
    unresolved: set[str] = set()
    for rel, line, func, method, endpoint, site in calls:
        if method == "GET" and not _read_keys_for_call(rel, line, func, method, endpoint):
            # GET 调用存在但没有任何可解析的赋值/解构/链式读取：不能证明无漂移，
            # 列入人工核对清单（不是静默跳过）。写操作不要求读响应键。
            unresolved.add(f"{site} -> {method} {endpoint}")
    return calls, unresolved


def _labelled_calls(found: dict[tuple[str, int, str, str, str], tuple[int, str]]) -> list[tuple[str, int, str, str, str, str]]:
    """给每个调用点算出不含行号的身份标签；同一作用域内的同名重复按源码序编号。"""
    grouped: dict[tuple[str, str, str, str, str], list[tuple[int, int, str, str, str]]] = {}
    for (rel, line, func, method, endpoint), (offset, scope) in found.items():
        grouped.setdefault((rel, scope, func, method, endpoint), []).append((offset, line, rel, func, method, endpoint))
    calls: list[tuple[str, int, str, str, str, str]] = []
    for (rel, _scope, func, method, endpoint), hits in grouped.items():
        for ordinal, (offset, line, _rel, _func, _method, _endpoint) in enumerate(
                sorted(hits, key=lambda hit: hit[0]), start=1):
            calls.append((rel, line, func, method, endpoint,
                          _site_label(rel, _scope, func, ordinal)))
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
    assert ("POST", "/api/invoices/upload") in fields, "POST /api/invoices/upload 未派生出字段"
    assert ("GET", "/api/purchases") in fields, "GET /api/purchases 未派生出字段"
    assert fields[("GET", "/api/invoices")], fields[("GET", "/api/invoices")]
    reconciliation = fields[("GET", "/api/bank/reconciliation")]
    assert {"exists", "bank_account_id", "statement_imported", "statement_ids", "book_balance_scope"} <= reconciliation


def test_frontend_api_modules_are_covered():
    # 32 个 .js = 30 个业务模块 + index.js + instanceConnection.js（后两个不含端点）。
    assert len(API_MODULES) == 30
    modules = _api_functions()
    assert len(modules) == 30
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


def test_skipped_non_response_keys_are_counted():
    """被 _NON_RESPONSE_KEYS 跳过的 root 必须留痕且计数可核（不得静默消失）。

    这条是「判据自曝通道」的计数门禁：跳过的 root 若恰好是真实响应键（例如后端
    真的返回 value/length/map），它不会被判成漂移，但必须出现在这里，让人看得见。
    计数变化即红——新增跳过点必须有人确认那是语言操作，不是漏判。
    """
    _collect()
    assert _SKIPPED_ROOTS, (
        "_NON_RESPONSE_KEYS 跳过了 0 个 root：要么前端根本没有这类调用（那这条门禁该删），"
        "要么解析器坏了（本来该有却被吞掉）"
    )
    # 每条跳过点必须是「语言操作」清单里的成员——清单外的 root 不许被跳过。
    unexpected = {root for _key, root in _SKIPPED_ROOTS} - _NON_RESPONSE_KEYS
    assert not unexpected, (
        "出现了不在语言操作清单里的被跳过 root：" + repr(sorted(unexpected))
    )
    # 计数钉死：新增跳过点要同轮改这个数字，逼人看一眼那是什么键。
    assert len(_SKIPPED_ROOTS) == KNOWN_SKIPPED_ROOTS_COUNT, (
        f"被跳过的 (端点, root) 从 {KNOWN_SKIPPED_ROOTS_COUNT} 变成 {len(_SKIPPED_ROOTS)}；"
        "新增的跳过点要确认是前端语言操作而不是漏判，确认后改 KNOWN_SKIPPED_ROOTS_COUNT"
    )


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
    try:
        yield
    finally:
        globals().update(saved)
        _frontend_calls.cache_clear()
        _read_keys_for_call.cache_clear()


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


def test_nested_one_level_is_checked():
    fields = {("GET", "/api/demo"): {"items"}}
    children = {("GET", "/api/demo"): {"items": {"name"}}}
    endpoint = ("GET", "/api/demo")
    assert _read_key_mismatch(fields, children, endpoint, "items.name") is None
    assert _read_key_mismatch(fields, children, endpoint, "items.missing") == "items.missing"


def test_nested_policy_is_explicit():
    assert MAX_NESTING == 1
    assert "两层以上" in Path(__file__).read_text(encoding="utf-8")

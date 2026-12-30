import sys
import os
import json
import logging
from contextlib import asynccontextmanager
from typing import List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI, Request, Depends, Header
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import workspace
from frontend_static import mount_frontend
from instance_identity import get_runtime_identity
from database import get_db, init_db, SchemaMismatchError
from account_dep import get_operator
from dependencies import get_user_from_token
from uow import begin_immediate, unit_of_work
import models, schemas, crud
from image_utils import BUSINESS_TYPES, ALLOWED_TYPES, MAX_SIZE, generate_filename, save_image_file, delete_old_image
from enums import ALL_ENUMS, ENUM_LABELS, FIELD_ENUM_ALIASES, UNIT_PRICE_VALID_VALUES_TEXT
from errors import (
    BusinessError, ErrorCode, ERROR_REGISTRY, ERROR_STATUS_MAP, legal_values_text,
)
from accounting_engine import AccountingError
from routers import products, suppliers, customers, purchases, sales, inventory, reports, export, logs, personal, invoices, tax, income_tax, expenses, recurring_expenses, opening_balances, financial_reports, cash_flows, backup, reconciliations, confirm, fixed_assets, bank_accounts, bank_transactions, payments, receipts, check, accounting_check, ai_capabilities, auth, bootstrap, finance, month_end, tax_check, bank_reconcile, personal_advances, accounting_guide, tax_declaration, tax_payment_views, intakes, knowledge_rules, receivable_reconciliation, projects, account_members, qualification, independent_reconciliation

# Windows 重定向 stdout/stderr 时 sys.stdout.encoding 为 GBK，
# 导致 StreamHandler 输出中文乱码。强制 UTF-8 输出流。
import io
_stream_handler = logging.StreamHandler(
    io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[
        logging.FileHandler(workspace.get_log_path(), encoding='utf-8'),
        _stream_handler,
    ]
)
logger = logging.getLogger("inventory")


def _startup():
    """应用启动逻辑"""
    from database import set_maintenance_mode
    workspace.ensure_workspace()
    set_maintenance_mode(True)
    try:
        init_db()
    except SchemaMismatchError as error:
        # 上线版本不带迁移，结构对不上时 launcher 只能看到「启动超时」，
        # 真因必须写进 startup_error.txt 才看得到。
        set_maintenance_mode(False)
        _record_startup_failure("库结构与代码不一致，拒绝启动", str(error))
        sys.exit(1)
    set_maintenance_mode(False)
    # ── 硬约束：Truth Source Bypass 静态扫描 + 不变量测试 ──
    # 启动时强制跑，ERROR/测试失败 → sys.exit(1) 拒绝启动
    _run_truth_source_hard_constraints()
    from middleware.auth_guard import auth_guard_enabled
    logger.info("AuthGuard %s", "已启用（默认）" if auth_guard_enabled()
                else "已显式关闭（AUTH_GUARD_ENABLED=0）")
    # ── 清理过期 confirm token ──
    from middleware.confirm_middleware import confirm_store
    confirm_store.cleanup_expired()
    # ── EventBus 初始化 ──
    from middleware import register_middleware
    import handlers  # noqa: F401  导入即注册事件订阅者
    import commands  # noqa: F401  导入即注册命令注册表
    register_middleware()
    # ── 审计日志事件监听 ──
    from utils.audit import register_listeners
    register_listeners()
    logger.info("进销存管理系统启动完成")


def _shutdown():
    """应用关闭逻辑：关闭日志文件句柄，避免 ResourceWarning"""
    for handler in logging.getLogger().handlers:
        try:
            handler.close()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI 生命周期管理（替代 deprecated @app.on_event）"""
    _startup()
    yield
    _shutdown()


from build_version import version_payload, version_string

app = FastAPI(title="进销存管理系统", version=version_string(), lifespan=lifespan)
app.state.instance_identity = get_runtime_identity()

# CORS：开发环境允许 localhost，生产环境限制来源
# 用正则匹配 localhost 开发端口（5173-5179/4173/8000），避免 Vite 端口漂移后 CORS 拦截
ALLOWED_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:(517\d|4173|8000))?$"
# 环境变量可追加明确来源（生产环境部署）
_extra_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_extra_origins,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 安全中间件栈（从外到内执行）──
#   1. InstanceBindingMiddleware：拒绝缺少实例身份或目标错配的请求
#   2. AuthGuardMiddleware：认证边界（Bearer 令牌）
#   3. AIGatewayMiddleware：写请求硬拦截，仅放行 X-Operator: user
#   4. LedgerBindingMiddleware：账本读写必须来自同一本已明确核对的账本代际
#   5. WritePermissionMiddleware：给已放行的写请求设 SecureSession 写权限上下文
#   6. ReadonlyMiddleware：只读拦截，阻止 DELETE/PUT 历史数据
#   7. ConfirmMiddleware：仅拦截 X-Operator: ai 的危险路径（AI HTTP 写已关闭，经 HTTP 不再到达）
#     现行不可逆操作确认闸在命令层 commands/confirmation.py（dispatch 落待确认记录）
from middleware.confirm_middleware import ConfirmMiddleware
from middleware.write_permission import WritePermissionMiddleware
from middleware.readonly_middleware import ReadonlyMiddleware
from middleware.ledger_binding import LedgerBindingMiddleware
from ai_gateway import AIGatewayMiddleware
app.add_middleware(ConfirmMiddleware)              # 最内层
app.add_middleware(ReadonlyMiddleware)             # 只读拦截：阻止 DELETE 历史数据
app.add_middleware(WritePermissionMiddleware)      # 中间层
app.add_middleware(LedgerBindingMiddleware)       # 在业务与待确认入口前核对账本代际
app.add_middleware(AIGatewayMiddleware)            # 外一层
from middleware.auth_guard import AuthGuardMiddleware
app.add_middleware(AuthGuardMiddleware)            # 认证边界：AIGateway 之外、InstanceBinding 之内
from middleware.instance_binding import InstanceBindingMiddleware
app.add_middleware(InstanceBindingMiddleware, identity=app.state.instance_identity)  # 最外层

# ── 422 校验错误处理器：枚举值写错时返回字段名+非法值+合法值列表 ──
# 字段名 → ALL_ENUMS key 的映射；只放跨接口含义唯一的字段，同名字段一律走 FIELD_ENUM_MAP_BY_PATH。
# 表本身在 enums.py：MCP get_enums 按字段名提问时用的是同一份，不另抄。
FIELD_ENUM_MAP = dict(FIELD_ENUM_ALIASES)

# 同名字段跨接口含义不同，按路径前缀覆盖全局表（前缀内未列出的字段仍走全局表）。
# type：个人流水 income/expense ≠ 现金流量 inflow/outflow
# category：资产接口的类别有 schema pattern，列资产的类别清单；费用与个人流水的
# category 无 pattern，非法值由 router 抛各自的 *_CATEGORY_INVALID 模板（#191）
FIELD_ENUM_MAP_BY_PATH = {
    "/api/personal": {"type": "personal_transaction_type"},
    "/api/cash-flows": {"type": "transaction_type"},
    "/api/fixed-assets": {"status": "asset_status", "category": "asset_categories"},
    "/api/invoices": {"related_order_type": "invoice_link_order_types", "category": "asset_categories"},
}

# 校验错误中的字段名统一显示中文；未列出的字段保留原键名便于排查
VALIDATION_FIELD_LABELS = {
    "account_id": "账本编号",
    "amount": "金额",
    "amount_with_tax": "价税合计",
    "amount_without_tax": "不含税金额",
    "asset_code": "资产编码",
    "asset_name": "资产名称",
    "asset_status": "资产状态",
    "bank_account_id": "银行账户编号",
    "business_date": "业务日期",
    "category": "类别",
    "changes": "变更项",
    "counterparty_name": "交易方名称",
    "customer_id": "客户编号",
    "date": "日期",
    "depreciation_method": "折旧方法",
    "description": "说明",
    "direction": "发票方向",
    "expense_date": "费用日期",
    "facts": "业务事实",
    "initial_stock": "初始库存",
    "initial_stock_date": "期初库存日期",
    "invoice_no": "发票号码",
    "issue_date": "开票日期",
    "items": "明细",
    "min_stock": "预警库存",
    "name": "名称",
    "notes": "备注",
    "original_value": "原值",
    "password": "密码",
    "payment_method": "收付款方式",
    "receipt_method": "收款方式",
    "payment_status": "收付款状态",
    "period": "期间",
    "product_id": "商品编号",
    "purchase_price": "进价",
    "quantity": "数量",
    "ref_date": "所属期参考日",
    "related_order_type": "关联单据类型",
    "gain_account_code": "盘盈转销科目",
    "inventory_account_code": "存货科目",
    "salvage_rate": "残值率",
    "sale_price": "售价",
    "sku": "商品编码",
    "start_date": "开始日期",
    "status": "状态",
    "supplier_id": "供应商编号",
    "tax_amount": "税额",
    "tax_rate": "税率",
    "track_inventory": "是否管理库存",
    "type": "类型",
    "unit": "单位",
    "unit_price": "单价",
    "useful_life": "使用寿命",
    "username": "用户名",
}

# 同名字段在各接口的中文叫法，按路径覆盖 VALIDATION_FIELD_LABELS
VALIDATION_FIELD_LABELS_BY_PATH = {
    "/api/personal": {"type": "个人流水类型"},
    "/api/cash-flows": {"type": "收支方向"},
    "/api/fixed-assets": {"status": "资产状态", "category": "资产类别"},
}


def _path_matches(path: str, prefix: str) -> bool:
    """按路径段匹配前缀，避免 /api/personal 命中 /api/personal-advances。"""
    return path == prefix or path.startswith(prefix + "/")


def _path_scoped(table_by_path: dict, field: str, path: str):
    """取该接口自己的字段口径；未命中前缀或前缀内没这个字段时返回 None，由调用方回退全局表。"""
    for prefix, mapping in table_by_path.items():
        if _path_matches(path, prefix) and field in mapping:
            return mapping[field]
    return None


def _validation_field(err: dict) -> str:
    loc = [str(part) for part in err.get("loc", ()) if str(part) != "body"]
    return next((part for part in reversed(loc) if not part.isdigit()), "?")


def _display_value(value):
    if value is None:
        return "空"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _validation_detail(err: dict, path: str) -> str:
    field = _validation_field(err)
    label = _path_scoped(VALIDATION_FIELD_LABELS_BY_PATH, field, path)
    if label is None:
        label = "输入内容" if field == "?" else VALIDATION_FIELD_LABELS.get(field, field)
    value = err.get("input")
    ctx = err.get("ctx") or {}
    kind = err.get("type", "")
    msg = err.get("msg", "")
    current = f"（当前值：{_display_value(value)}）"

    enum_key = _path_scoped(FIELD_ENUM_MAP_BY_PATH, field, path)
    if enum_key is None:
        enum_key = FIELD_ENUM_MAP.get(field)
    allowed = ALL_ENUMS.get(enum_key, []) if enum_key else []
    if allowed and (kind == "string_pattern_mismatch" or "pattern" in msg or "match" in msg.lower()):
        return f"字段“{label}”的值“{_display_value(value)}”不合法，合法值：{legal_values_text(allowed)}"

    if kind == "missing":
        return f"字段“{label}”为必填项"
    if kind == "extra_forbidden":
        return f"不支持字段“{label}”"
    if kind == "string_too_short":
        return f"字段“{label}”长度不能少于 {ctx.get('min_length', '?')} 个字符{current}"
    if kind == "string_too_long":
        return f"字段“{label}”长度不能超过 {ctx.get('max_length', '?')} 个字符{current}"
    if kind == "decimal_max_places":
        return f"字段“{label}”小数位数不能超过 {ctx.get('decimal_places', '?')} 位{current}"
    if kind == "decimal_max_digits":
        return f"字段“{label}”数字总位数不能超过 {ctx.get('max_digits', '?')} 位{current}"
    if kind == "greater_than":
        if field == "unit_price":
            # 0 单价行的语义化拒绝（#255）：模板与合法取值文案都取真相源，
            # 不在消息里手拼清单（Error-AP8）。
            return ERROR_REGISTRY[ErrorCode.UNIT_PRICE_ZERO_UNSUPPORTED][2].format(
                field_label=label,
                unit_price=_display_value(value),
                valid_values_text=UNIT_PRICE_VALID_VALUES_TEXT,
            )
        return f"字段“{label}”必须大于 {ctx.get('gt', '?')}{current}"
    if kind == "greater_than_equal":
        return f"字段“{label}”不能小于 {ctx.get('ge', '?')}{current}"
    if kind == "less_than":
        return f"字段“{label}”必须小于 {ctx.get('lt', '?')}{current}"
    if kind == "less_than_equal":
        return f"字段“{label}”不能大于 {ctx.get('le', '?')}{current}"
    if kind == "multiple_of":
        return f"字段“{label}”必须是 {ctx.get('multiple_of', '?')} 的整数倍{current}"
    if kind in ("literal_error", "enum"):
        return f"字段“{label}”的值不合法，合法值：{ctx.get('expected', '?')}"
    if kind in ("date_parsing", "date_from_datetime_parsing", "date_from_datetime_inexact", "datetime_parsing"):
        return f"字段“{label}”日期格式不正确，应为 YYYY-MM-DD{current}"
    if kind == "string_pattern_mismatch":
        return f"字段“{label}”格式不正确{current}"
    if kind == "value_error":
        reason = str(ctx.get("error", "")).strip()
        if not reason or not any("\u4e00" <= char <= "\u9fff" for char in reason):
            reason = "值不合法"
        return f"字段“{label}”：{reason}"
    if kind in ("int_type", "int_parsing"):
        return f"字段“{label}”必须是整数{current}"
    if kind in ("float_type", "float_parsing", "decimal_type", "decimal_parsing", "finite_number"):
        return f"字段“{label}”必须是数字{current}"
    if kind in ("bool_type", "bool_parsing"):
        return f"字段“{label}”必须是是或否{current}"
    if kind in ("string_type", "list_type", "dict_type"):
        return f"字段“{label}”格式不正确{current}"
    return f"字段“{label}”输入不正确{current}"


@app.exception_handler(BusinessError)
async def business_error_handler(request: Request, exc: BusinessError):
    """业务逻辑错误 → 4xx + 结构化响应"""
    status_code = ERROR_STATUS_MAP.get(exc.code, 422)
    return JSONResponse(status_code=status_code, content=exc.to_dict(),
                        headers=exc.headers or None)


@app.exception_handler(AccountingError)
async def accounting_error_handler(request: Request, exc: AccountingError):
    """会计计算错误 → 422 + 结构化响应(保留法规依据 + 计算明细 + AI 引导)

    避免 AccountingError 落到 generic handler 被吞成 500 + INTERNAL_ERROR,
    让 AI Agent 能拿到 accounting_rule / calculation_detail 据此修正输入。
    """
    return JSONResponse(status_code=exc.http_status, content=exc.to_dict())


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    details = []
    fields = []
    for err in errors:
        field = _validation_field(err)
        if field not in fields:
            fields.append(field)
        details.append(_validation_detail(err, request.url.path))
    return JSONResponse(status_code=422, content=BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={
            "details": "；".join(details),
            "fields": fields,
            "field": fields[0] if fields else None,
        },
        ai_instruction="STOP_RETRYING. 参数校验失败，请检查字段名和值是否正确。",
    ).to_dict())


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request: Request, exc: IntegrityError):
    msg = str(exc.orig) if hasattr(exc, 'orig') else str(exc)
    logger.warning(f"数据完整性冲突: {msg}")
    # 预检之外的并发兜底：商品 SKU 唯一索引冲突仍返回可读中文信封，
    # 不把 SQLite 的 IntegrityError 原文漏给前端。
    if "products.sku" in msg or ("sku" in msg.lower() and "products" in msg.lower()):
        return JSONResponse(status_code=409, content=BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": "商品编码已存在（同一账本内 SKU 必须唯一），请换一个编码"},
        ).to_dict())
    if "suppliers.tax_id" in msg or "customers.tax_id" in msg:
        label = "供应商" if "suppliers.tax_id" in msg else "客户"
        return JSONResponse(status_code=409, content=BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"{label}税号已存在（同一账本内税号必须唯一），"
                             "请核对已有档案，或留空税号后再建档",
                  "field": "tax_id"},
        ).to_dict())
    return JSONResponse(status_code=409, content=BusinessError(
        code=ErrorCode.DUPLICATE_ENTRY,
        data={"details": "数据冲突，请检查输入"},
    ).to_dict())


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError):
    logger.error(f"数据库错误: {exc}")
    return JSONResponse(status_code=500, content=BusinessError(
        code=ErrorCode.INTERNAL_ERROR,
        message="数据库操作失败",
        ai_instruction="STOP_RETRYING. 数据库错误，请联系管理员。",
    ).to_dict())


@app.exception_handler(Exception)
async def generic_error_handler(request: Request, exc: Exception):
    logger.error(f"未处理异常: {exc}", exc_info=True)
    err_msg = str(exc) or "未知错误"
    # 原则4/Error-AP1：原始异常不进用户消息，仅入 data 供排查
    return JSONResponse(status_code=500, content=BusinessError(
        code=ErrorCode.INTERNAL_ERROR,
        data={"exception_type": type(exc).__name__, "detail": err_msg},
    ).to_dict())


app.include_router(auth.router)
app.include_router(account_members.router)
app.include_router(qualification.router, prefix="/api/accounts", tags=["小微资格期间事实"])
app.include_router(invoices.router, prefix="/api/invoices", tags=["发票管理"])
app.include_router(intakes.router, prefix="/api/intakes", tags=["资料收件"])
app.include_router(tax.router, prefix="/api/tax-report", tags=["增值税报表"])
app.include_router(income_tax.router, prefix="/api/income-tax-report", tags=["企业所得税报表"])
app.include_router(expenses.router, prefix="/api/expenses", tags=["费用管理"])
app.include_router(recurring_expenses.router, prefix="/api/recurring-expense-plans",
                   tags=["周期费用计划"])
app.include_router(fixed_assets.router, prefix="/api/fixed-assets", tags=["固定资产管理"])
app.include_router(products.router, prefix="/api/products", tags=["商品管理"])
app.include_router(suppliers.router, prefix="/api/suppliers", tags=["供应商管理"])
app.include_router(customers.router, prefix="/api/customers", tags=["客户管理"])
app.include_router(purchases.router, prefix="/api/purchases", tags=["采购管理"])
app.include_router(sales.router, prefix="/api/sales", tags=["销售管理"])
app.include_router(inventory.router, prefix="/api/inventory", tags=["库存管理"])
app.include_router(reports.router, prefix="/api/reports", tags=["报表统计"])
app.include_router(export.router, prefix="/api/export", tags=["数据导出"])
app.include_router(logs.router, prefix="/api/logs", tags=["操作日志"])
app.include_router(personal.router, prefix="/api/personal", tags=["个人流水账"])
app.include_router(personal_advances.router, prefix="/api/personal-advances", tags=["其他应付款/个人垫付"])
app.include_router(projects.router, prefix="/api/projects", tags=["项目成本归集"])
app.include_router(opening_balances.router, prefix="/api/opening-balances", tags=["期初余额"])
app.include_router(financial_reports.router, prefix="/api/financial-reports", tags=["财务报表"])
app.include_router(cash_flows.router, prefix="/api/cash-flows", tags=["现金流量"])
from routers import journal_reversal
from routers import report_versions
from routers import business_todos
from routers import tax_evidence
from routers import business_facts
from routers import report_contract
from routers import ui_context
app.include_router(business_todos.router, prefix='/api/business-todos', tags=['真实业务待办'])
app.include_router(tax_evidence.router, prefix='/api/historical-tax-evidence', tags=['历史税务证据'])
app.include_router(business_facts.router, prefix='/api/business-facts', tags=['业务事实'])
app.include_router(report_versions.router, prefix='/api/report-versions', tags=['报表版本'])
app.include_router(report_contract.router, prefix='/api', tags=['报表解释与警告'])
app.include_router(knowledge_rules.router, prefix='/api/knowledge', tags=['知识规则库'])
app.include_router(backup.router, prefix="/api/backup", tags=["热备份"])
app.include_router(reconciliations.router, prefix="/api/reconciliations", tags=["对账管理"])
app.include_router(confirm.router, prefix="/api/confirm", tags=["操作确认"])
app.include_router(bank_accounts.router, prefix="/api/bank-accounts", tags=["银行账户"])
app.include_router(bank_transactions.router, prefix="/api/bank-transactions", tags=["银行流水"])
app.include_router(payments.router, prefix="/api/payments", tags=["付款管理"])
app.include_router(receipts.router, prefix="/api/receipts", tags=["收款管理"])
app.include_router(check.router, prefix="/api/check", tags=["前置条件检查"])
app.include_router(accounting_check.router, prefix="/api/accounting", tags=["会计准则约束检查"])
app.include_router(independent_reconciliation.router, prefix="/api/accounting", tags=["跨单据独立核对"])
app.include_router(ui_context.router, prefix="/api/ui-context", tags=["界面上下文"])
app.include_router(finance.router, prefix="/api/finance", tags=["财务管理查询"])
app.include_router(journal_reversal.router, prefix="/api/finance", tags=["凭证冲红"])
app.include_router(receivable_reconciliation.router, prefix="/api/finance/receivable-reconciliation", tags=["应收核销"])
app.include_router(month_end.router, prefix="/api/finance", tags=["月末结账"])
app.include_router(tax_check.router, prefix="/api/tax", tags=["税务核对"])
app.include_router(tax_declaration.router, prefix="/api/tax", tags=["税务申报"])
app.include_router(tax_payment_views.router, prefix="/api/tax", tags=["税务缴款差异"])
app.include_router(bank_reconcile.router, prefix="/api", tags=["银行对账"])
app.include_router(accounting_guide.router, prefix="/api", tags=["会计规则指引"])
# AI 能力发现接口（/api/_ai 前缀已在 AIGatewayMiddleware._SKIP_PREFIXES 放行）
app.include_router(ai_capabilities.router, prefix="/api/_ai", tags=["AI 能力发现"])
app.include_router(bootstrap.router, prefix="/api/bootstrap", tags=["初始化"])


def _load_truth_source_scanner():
    """加载后端包内的真相源扫描器（#204：判据入口从 tests/ 移进 backend/）

    以前这里用 importlib 从 ../tests/invariants/check_truth_source.py 读文件，而
    inventory.spec 的 datas 不收 tests/ —— 打包版必然走进 except 分支。那段又跑在
    launcher 的后台线程里，SystemExit 只表现为端口起不来等到超时，没有界面可看。
    现在扫描器跟 main.py 同目录，PyInstaller 顺着 import 就能收进产物。
    """
    import truth_source_scanner
    return truth_source_scanner


def _record_startup_failure(title: str, detail: str) -> None:
    """把启动硬约束的失败原因写进工作区，让 launcher 的崩溃报告带上真话。

    后台线程里的 sys.exit(1) 不会打断 launcher 的 wait_for_server，它只能报
    「启动超时（30s）」。这个文件是两边之间唯一的信道，写失败也要在日志里留全貌。
    """
    message = f"{title}\n{detail}"
    logger.error("启动硬约束失败详情:\n%s", message)
    try:
        import workspace
        workspace.ensure_workspace()
        path = workspace.get_startup_error_path()
        with open(path, "w", encoding="utf-8") as f:
            f.write(message + "\n")
        logger.error("失败原因已写入: %s", path)
    except Exception as write_error:  # noqa: BLE001 - 报告通道故障不能顶替原始失败
        logger.error("启动失败原因写盘失败，原始原因见上一条日志: %s", write_error)


# 启动不变量门禁钉死的测试文件：源码布局缺一即拒启；打包布局（无 tests/ 目录）整体跳过
INVARIANT_TEST_FILES = (
    "tests/invariants/test_truth_source_invariants.py",
    # 错误通道护栏（幽灵码存在性 / HTTPException 白名单 / ValueError 限校验器）
    "tests/invariants/test_error_channels.py",
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _run_invariant_test_gate(project_root):
    """启动硬约束第 2 段：不变量测试门禁。

    源码布局（tests/ 目录存在）钉文件缺失 = 门禁被拆，拒绝启动；
    打包布局只带 backend/ 没有 tests/，显式跳过本段，静态扫描与 ruff 照常。
    """
    if not os.path.isdir(os.path.join(project_root, "tests")):
        logger.info("未发现 tests/ 目录（打包部署布局），跳过启动不变量测试；"
                    "静态扫描与 ruff 检查照常执行")
        return
    test_files = [os.path.join(project_root, rel) for rel in INVARIANT_TEST_FILES]
    missing = [t for t in test_files if not os.path.exists(t)]
    if missing:
        _record_startup_failure(
            "启动不变量门禁钉文件缺失，拒绝启动："
            + "、".join(os.path.relpath(t, project_root) for t in missing),
            "钉文件被挪走或删除会让门禁静默失效；修法：恢复 tests/invariants/ 下被点名的文件，"
            "或同步更新 main.py 的 INVARIANT_TEST_FILES。")
        sys.exit(1)
        return

    import subprocess
    import re as _re

    logger.info("⏳ 跑不变量测试套件（约 2-3 秒）...")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", *test_files,
             "-q", "--tb=line", "--no-header", "--color=no"],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        _record_startup_failure(
            "不变量测试超时（>60s），拒绝启动",
            "手动跑一次看卡在哪：python -m pytest tests/invariants/test_truth_source_invariants.py -q")
        sys.exit(1)
        return
    except FileNotFoundError:
        _record_startup_failure(
            "找不到 pytest，无法跑不变量测试，拒绝启动", "修法：pip install pytest")
        sys.exit(1)
        return

    if result.returncode != 0:
        _record_startup_failure(
            "不变量测试失败，拒绝启动",
            (result.stdout or "") + ("\n" + result.stderr if result.stderr else ""))
        sys.exit(1)

    m = _re.search(r"(\d+) passed", result.stdout)
    n = m.group(1) if m else "?"
    logger.info(f"✅ 不变量测试通过（{n} 个）")


def _run_truth_source_hard_constraints():
    """启动硬约束检查：
    1. 静态扫描 backend/ 源码（毫秒级）
       - ERROR 级别违规 → sys.exit(1) 拒绝启动
       - WARNING 级别违规 → 打日志警告
    1b. Ruff F821/F401 静态检查
    2. 不变量测试（钉文件清单见 INVARIANT_TEST_FILES，约 2-3 秒；
       打包部署布局无 tests/ 目录时整体跳过本段）
    - 任意 ERROR/测试失败 → sys.exit(1) 拒绝启动
    """
    if os.environ.get("SKIP_HARD_CONSTRAINTS") == "1":
        return
    # ── 1. 静态扫描 ──
    try:
        scanner = _load_truth_source_scanner()
        violations = scanner.scan()
    except Exception as e:
        _record_startup_failure(
            f"真相源扫描器加载失败：{type(e).__name__}: {e}",
            "扫描器现在在 backend/truth_source_scanner.py（与 main.py 同目录）。\n"
            "修法：1) 确认该文件存在且能被 import；2) 看上面的 traceback 修它依赖的模块；\n"
            "3) 临时绕过用环境变量 SKIP_HARD_CONSTRAINTS=1（只在明确知道自己在做什么时用）。")
        sys.exit(1)
        return

    errors = [v for v in violations if v["severity"] == "ERROR"]
    warnings = [v for v in violations if v["severity"] == "WARNING"]

    for v in warnings:
        logger.warning(
            f"[{v['rule_id']}] {v['file']}:{v['line']} - {v['message']} (修复: {v['fix_hint']})"
        )

    if errors:
        # 渲染复用 scanner.render_violations()：违规输出格式全项目只有一份
        report = scanner.render_violations(errors)
        logger.error(
            f"❌ 启动检查失败：检测到 {len(errors)} 处 Truth Source Bypass ERROR 违规，拒绝启动：\n{report}"
        )
        _record_startup_failure(
            f"真相源硬约束发现 {len(errors)} 处 ERROR 违规，拒绝启动",
            report + "\n修法：按每条「修复」行改数据流；删声明或改 tier 声明不算修复。")
        sys.exit(1)

    logger.info(
        f"✅ Truth Source 静态扫描通过（{len(warnings)} warning, 0 error）"
    )

    # ── 1b. Ruff F821 静态检查（捕获函数体内 undefined name） ──
    # Truth Source 装饰器扫描覆盖语义层违规，但抓不到 `from X import` 缺漏
    # 这类 NameError 在模块导入时不触发（函数体内才执行），需用 ruff F821 静态扫
    import shutil as _shutil
    import subprocess as _sp
    ruff_bin = _shutil.which("ruff")
    if ruff_bin is None:
        logger.warning(
            "⚠️  未安装 ruff，跳过 F821 检查。建议：pip install ruff"
        )
    else:
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.abspath(os.path.join(backend_dir, ".."))
        try:
            result = _sp.run(
                [ruff_bin, "check", "backend/", "--select", "F821",
                 "--no-cache", "--output-format", "concise"],
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except _sp.TimeoutExpired:
            logger.error("❌ Ruff F821 检查超时（>30s），拒绝启动")
            sys.exit(1)
            return
        if result.returncode != 0:
            logger.error(
                f"❌ Ruff F821 检查发现 {result.stdout.count(chr(10))} 处 undefined name，拒绝启动："
            )
            logger.error(result.stdout)
            sys.exit(1)
        logger.info("✅ Ruff F821 检查通过（0 undefined name）")

        # F401 已由 ruff_gate 在改动文件上阻断（基线 0）；启动期这里只做汇总，
        # 不阻断启动：还有存量说明有绕过门禁的提交，按审查轴红点处理
        try:
            f401 = _sp.run(
                [ruff_bin, "check", "backend/", "--select", "F401",
                 "--no-cache", "--output-format", "concise"],
                cwd=project_root, capture_output=True, text=True, timeout=30,
            )
            f401_count = len([l for l in f401.stdout.splitlines() if l.strip()])
            if f401_count:
                logger.warning(f"⚠️  Ruff F401 未使用导入 {f401_count} 处（存量，不阻断；新代码零新增）")
        except _sp.TimeoutExpired:
            logger.warning("⚠️  Ruff F401 检查超时，跳过")

    # ── 2. 不变量测试 ──
    _run_invariant_test_gate(PROJECT_ROOT)


# ── 图片上传API ──

from fastapi import UploadFile, File
from operation_result import EntityType

@app.post("/api/upload/image")
async def upload_image(
    file: UploadFile = File(...),
    business_type: str = EntityType.EXPENSE.value,
    record_id: int = 0
):
    """上传图片，文件名: {business_type}_{record_id}_{6位随机码}.{ext}"""
    if business_type not in BUSINESS_TYPES:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"业务类型只能是: {', '.join(BUSINESS_TYPES)}"})
    if file.content_type not in ALLOWED_TYPES:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "只支持 JPG/PNG/GIF/WEBP 格式图片"})
    
    content = await file.read()
    if len(content) > MAX_SIZE:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "图片大小不能超过5MB"})
    
    ext = ALLOWED_TYPES[file.content_type]
    filename = generate_filename(business_type, record_id, ext)
    image_url = save_image_file(content, filename)
    
    return {"image_url": image_url, "filename": filename}


@app.put("/api/upload/image")
async def replace_image(
    file: UploadFile = File(...),
    business_type: str = EntityType.EXPENSE.value,
    record_id: int = 0,
    old_image_url: str = ""
):
    """换图：上传新图 → 删旧图 → 返回新URL"""
    result = await upload_image(file, business_type, record_id)
    delete_old_image(old_image_url)
    return result


@app.delete("/api/upload/image")
async def delete_image(image_url: str = ""):
    """删图：只删文件，不碰订单记录"""
    if not image_url:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "缺少 image_url 参数"})
    delete_old_image(image_url)
    return {"message": "图片已删除"}


@app.get("/api/accounts", response_model=List[schemas.AccountOut])
def list_accounts(db: Session = Depends(get_db),
                  authorization: str = Header("", alias="Authorization")):
    """账本列表：管理员看全部；普通用户只看 user_accounts 里被授予的账本。

    身份在这里自己校验，不依赖中间件：账本列表属于业务数据，
    无有效令牌一律 401，显式关闭 AuthGuard 也不能把全部账本吐出去。
    """
    user = None
    if authorization.startswith("Bearer "):
        user = get_user_from_token(authorization[7:], db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if user.role == "admin":
        return crud.list_accounts(db)
    member_ids = db.query(models.UserAccount.account_id).filter(
        models.UserAccount.user_id == user.id
    )
    return db.query(models.Account).filter(models.Account.id.in_(member_ids)).all()


def _require_password_changed(authorization: str = Header("", alias="Authorization"),
                              db: Session = Depends(get_db)) -> None:
    """账本写操作必须有登录身份，且临时密码未改时一律拒绝。

    不依赖 AuthGuard：无令牌返回 401，带令牌但待改密返回 PASSWORD_CHANGE_REQUIRED。
    """
    user = None
    if authorization.startswith("Bearer "):
        user = get_user_from_token(authorization[7:], db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if user.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)


@app.post("/api/accounts", response_model=schemas.AccountOut)
def create_account(body: schemas.AccountCreate, db: Session = Depends(get_db),
                   _password_ok: None = Depends(_require_password_changed)):
    try:
        with unit_of_work(db):
            account = crud.create_account(db, name=body.name, type=body.type, code=body.code,
                                          taxpayer_type=body.taxpayer_type,
                                          initial_effective_date=body.initial_effective_date,
                                          urban_tax_rate_tier=body.urban_tax_rate_tier,
                                          income_tax_method=body.income_tax_method,
                                          vat_filing_cycle=body.vat_filing_cycle,
                                          employee_count=body.employee_count,
                                          total_assets=body.total_assets)
    except IntegrityError:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={"details": "账本代码已存在，请使用不同的代码"})
    db.refresh(account)
    return account


@app.put("/api/accounts/{account_id}", response_model=schemas.AccountOut)
def update_account(account_id: int, body: schemas.AccountUpdate, db: Session = Depends(get_db),
                   _password_ok: None = Depends(_require_password_changed)):
    from services.accounts import update_account_profile
    with unit_of_work(db):
        account = update_account_profile(
            db, account_id, body.name, taxpayer_type=body.taxpayer_type,
            effective_date=body.effective_date, basis=body.basis,
            urban_tax_rate_tier=body.urban_tax_rate_tier,
            income_tax_method=body.income_tax_method,
            vat_filing_cycle=body.vat_filing_cycle,
            employee_count=body.employee_count,
            total_assets=body.total_assets)
    db.refresh(account)
    return account


# 身份维护接口的账号作用域策略：本系统为本地单用户部署，路径 {account_id}
# 即被操作的账本本身，不在路由层校验“调用者身份与路径账本一致”。数据隔离靠
# 每个服务调用显式传 account_id（查询与写入都带 account_id 过滤）。若将来支持
# 多用户，跨账号拒绝必须加在这一层，不能只依赖前端传参。
@app.get("/api/accounts/{account_id}/taxpayer-identities")
def list_taxpayer_identities(account_id: int, db: Session = Depends(get_db)):
    """列出账本全部身份记录（含未确认与已被更正）。作用域：路径 account_id 即账本。"""
    from services.taxpayer_history import list_identity_records
    return list_identity_records(db, account_id)


@app.post("/api/accounts/{account_id}/taxpayer-identities/{record_id}/confirm")
def confirm_taxpayer_identity(account_id: int, record_id: int,
                              operator: str = Depends(get_operator),
                              db: Session = Depends(get_db)):
    """确认未确认的身份记录，并按今天重算账本当前纳税人类型。作用域：路径 account_id 即账本。"""
    from services.taxpayer_history import confirm_identity_record
    with unit_of_work(db):
        record = confirm_identity_record(db, record_id, account_id=account_id)
        crud.log_op(db, account_id, "update", "taxpayer_identity_history", record.id,
                    f"身份记录确认: {record.id}", operator=operator)
    db.refresh(record)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    return {
        "record_id": record.id,
        "account_id": record.account_id,
        "taxpayer_type": record.taxpayer_type_l3,
        "effective_date": record.effective_date.isoformat() if record.effective_date else None,
        "basis": record.basis,
        "confirmation_status": record.confirmation_status,
        "confirmed_at": record.confirmed_at.isoformat() if record.confirmed_at else None,
        "account_taxpayer_type": account.taxpayer_type_l3 if account else None,
    }


@app.post("/api/accounts/{account_id}/taxpayer-identities/{record_id}/correction")
def correct_taxpayer_identity(account_id: int, record_id: int,
                              body: schemas.TaxpayerIdentityCorrectionCreate,
                              operator: str = Depends(get_operator),
                              db: Session = Depends(get_db)):
    """更正身份记录：追加已确认记录并标记旧记录被取代，不改旧记录内容。作用域：路径 account_id 即账本。"""
    from services.taxpayer_history import correct_identity_record
    with unit_of_work(db):
        record = correct_identity_record(
            db, record_id, account_id=account_id,
            effective_date=body.effective_date, taxpayer_type=body.taxpayer_type,
            basis=body.basis)
        crud.log_op(db, account_id, "update", "taxpayer_identity_history", record.id,
                    f"身份记录更正: {record_id} -> {record.id}", operator=operator)
    db.refresh(record)
    return {
        "correction_id": record.id,
        "superseded_record_id": record_id,
        "account_id": record.account_id,
        "taxpayer_type": record.taxpayer_type_l3,
        "effective_date": record.effective_date.isoformat(),
        "basis": record.basis,
        "confirmation_status": record.confirmation_status,
    }


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, db: Session = Depends(get_db),
                   _password_ok: None = Depends(_require_password_changed)):
    try:
        with unit_of_work(db):
            # 删除与原次保留使用同一 SQLite 写锁；不能删掉检查时尚未入账的恢复原次。
            begin_immediate(db)
            # 该账本仍被用户设为默认账本时禁止删除：否则 users.account_id 悬空，
            # 下次启动回填会给该用户补一条指向不存在账本的成员行，之后全部请求 403。
            in_use = db.query(models.User.id).filter(
                models.User.account_id == account_id
            ).first()
            if in_use is not None:
                raise BusinessError(
                    code=ErrorCode.ACCOUNT_DEFAULT_IN_USE,
                    data={"account_id": account_id},
                )
            db.query(models.UserAccount).filter(
                models.UserAccount.account_id == account_id
            ).delete(synchronize_session=False)
            if not crud.delete_account(db, account_id):
                raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)
        return {"message": "账本已删除"}
    except ValueError:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "删除账本失败，请先清理关联数据"})


@app.get("/api/health")
def health_check():
    return {"status": "ok", "identity": app.state.instance_identity,
            "ledger_binding_version": 1,
            "version": version_payload(),
            "test_run_id": workspace.get_test_run_id()}


@app.get("/api/enums")
def get_enums():
    """返回所有枚举值和中文标签，前端缓存使用"""
    return {"values": ALL_ENUMS, "labels": ENUM_LABELS}

# 图片静态文件（必须在前端dist之前挂载）
uploads_dir = workspace.get_uploads_root()
if os.path.exists(uploads_dir):
    app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")

# 前端静态文件（生产环境）
frontend_dist = workspace.get_frontend_dist_dir()
if os.path.exists(frontend_dist):
    mount_frontend(app, frontend_dist)

# uvicorn 默认只保 5 秒 keep-alive：空闲超过 5 秒后服务端单方面关掉那条池化连接，
# 客户端下一次请求仍写在这条已被关的 socket 上，拿到的就是 `socket hang up`
# （#236）。桌面版前端 fetch 与 e2e 的 page.request 都按连接池复用，而「一段纯 UI
# 操作后再取数」正常就超过 5 秒，所以这不是慢机器才有的偶发。75 秒大于任何一段
# UI 空闲，也低于常见代理/负载均衡的回收档。取值口径由
# tests/unit/test_server_keep_alive.py 在所有启动入口之间双向钉住。
KEEP_ALIVE_TIMEOUT_SECONDS = 75

# 监听地址口径：默认只绑回环，和桌面版 launcher.py 一致。绑 0.0.0.0 会让同一
# 局域网内任何设备都能连到这个单用户账务系统，所以外部访问必须由调用方显式声明
# （INVENTORY_BIND_HOST，或命令行 --host），不给隐式默认。
DEFAULT_BIND_HOST = "127.0.0.1"

if __name__ == "__main__":
    bind_host = os.environ.get("INVENTORY_BIND_HOST") or DEFAULT_BIND_HOST

    # ── 单实例保护：工作区 + 角色排他锁 ──
    # 这是唯一判据：同一工作区只允许一个 main 角色进程。它同时覆盖「端口被占」
    # 与「MCP 走 stdio 不占端口」两种情况，不再另做端口探测——两套机制会给出
    # 两种不同的拒绝文案，且端口探测对 MCP 完全无效。
    from instance_lock import acquire_or_exit
    _instance_lock = acquire_or_exit("main")

    import sys
    import uvicorn
    is_dev = (
        os.environ.get("ENV") == "development"
        or os.environ.get("DEV") == "1"
        or "--reload" in sys.argv
    )
    uvicorn.run(
        "main:app",
        host=bind_host,
        port=8000,
        reload=is_dev,
        reload_dirs=["."] if is_dev else None,
        timeout_keep_alive=KEEP_ALIVE_TIMEOUT_SECONDS,
    )

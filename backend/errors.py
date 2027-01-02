# 统一错误处理：BusinessError + ErrorCode + ActionType
# 所有业务逻辑错误应抛出 BusinessError，而非 ValueError/HTTPException

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any
from decimal import Decimal


def legal_values_text(values) -> str:
    """合法值的用户可读形态：顿号连接，不把 Python 集合字面量吐给界面和助手。"""
    return "、".join(values)


class ActionType(str, Enum):
    """错误响应中的 action 指令，告诉前端/agent 该做什么"""
    NONE = "none"                    # 无特殊操作，默认
    RETRY = "retry"                  # 重试当前操作
    USER_CONFIRM = "user_confirm"    # 请用户确认（如删除、覆盖）
    USER_INPUT = "user_input"        # 请用户修改输入（如必填字段缺失）
    USER_SELECT = "user_select"      # 请用户选择（如多个选项中选一个）
    LOGIN = "login"                  # 需要重新登录
    CONTACT_ADMIN = "contact_admin"  # 联系管理员


class ErrorCode(str, Enum):
    """业务错误码，按领域分组"""
    # 库存 (1xxx)
    TODO_INPUT_INVALID = 'TODO_INPUT_INVALID'
    TODO_STALE = 'TODO_STALE'
    TODO_NOT_FOUND = 'TODO_NOT_FOUND'
    TODO_QUERY_FAILED = 'TODO_QUERY_FAILED'
    FACT_INPUT_INVALID = 'FACT_INPUT_INVALID'
    FACT_QUERY_FAILED = 'FACT_QUERY_FAILED'
    INVENTORY_INSUFFICIENT = "INVENTORY_INSUFFICIENT"
    INVENTORY_NEGATIVE_AMOUNT = "INVENTORY_NEGATIVE_AMOUNT"
    INVENTORY_ADJUSTMENT_NOT_FOUND = "INVENTORY_ADJUSTMENT_NOT_FOUND"
    INVENTORY_ADJUSTMENT_ALREADY_APPROVED = "INVENTORY_ADJUSTMENT_ALREADY_APPROVED"
    # 冲红时 Inventory 缓存行缺失：追踪商品有流水必有缓存行（inbound 建行），
    # 缺行即数据不一致，冲红显式拒绝而不是静默跳过 AS-03（R2b/P-8）
    INVENTORY_CACHE_ROW_MISSING = "INVENTORY_CACHE_ROW_MISSING"

    # 订单 (2xxx)
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    ORDER_ITEMS_FOLLOW_INVOICE = "ORDER_ITEMS_FOLLOW_INVOICE"
    SALE_SOURCE_UNVERIFIED = "SALE_SOURCE_UNVERIFIED"
    SALE_EDIT_STATUS_CONFLICT = "SALE_EDIT_STATUS_CONFLICT"
    SALE_EDIT_HAS_RETURNS = "SALE_EDIT_HAS_RETURNS"
    SALE_BELOW_RECEIVED = "SALE_BELOW_RECEIVED"
    SALE_CUSTOMER_LOCKED = "SALE_CUSTOMER_LOCKED"
    SALE_TOTAL_LOCK_UNSUPPORTED = "SALE_TOTAL_LOCK_UNSUPPORTED"
    PURCHASE_SUPPLIER_LOCKED = "PURCHASE_SUPPLIER_LOCKED"
    ORDER_NOT_EDITABLE = "ORDER_NOT_EDITABLE"
    ORDER_INVALID_STATE = "ORDER_INVALID_STATE"
    ORDER_EMPTY_ITEMS = "ORDER_EMPTY_ITEMS"
    # 已发生业务的单据禁止硬删除，必须作废/红冲
    ORDER_HAS_BUSINESS_RECORDS = "ORDER_HAS_BUSINESS_RECORDS"
    # 仍有有效收付款的销售/采购单不能直接取消：先逐笔冲销收付款再取消
    ORDER_HAS_ACTIVE_CASH_RECORDS = "ORDER_HAS_ACTIVE_CASH_RECORDS"
    # 已有有效退货的销售/采购单不能整单取消：整单取消会按原单数量重复冲回
    ORDER_CANCEL_HAS_PARTIAL_RETURNS = "ORDER_CANCEL_HAS_PARTIAL_RETURNS"
    ORDER_CANCEL_FULLY_RETURNED = "ORDER_CANCEL_FULLY_RETURNED"
    # 存在退货但退货金额无法核对：结算状态待核，禁止按原单总额继续付款
    ORDER_SETTLEMENT_NEEDS_REVIEW = "ORDER_SETTLEMENT_NEEDS_REVIEW"
    ORDER_DUPLICATE_PRODUCT = "ORDER_DUPLICATE_PRODUCT"
    UNIT_PRICE_ZERO_UNSUPPORTED = "UNIT_PRICE_ZERO_UNSUPPORTED"
    PURCHASE_LINE_TAX_DETAIL_REQUIRED = "PURCHASE_LINE_TAX_DETAIL_REQUIRED"
    PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH = "PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH"
    # 整单取消的库存价值穿底守卫：库存池被销售出库按移动加权消耗后，
    # 按原流水成本冲回会把 total_value_l4 冲成负数，取消前先拒绝
    PURCHASE_CANCEL_COST_POOL_INSUFFICIENT = "PURCHASE_CANCEL_COST_POOL_INSUFFICIENT"
    # 采购退货的池吸收守卫（与整单取消同口径，R2b/B-2）：冲回分摊成本超过
    # 剩余库存价值时拒绝退货，不做均价冲销+差额科目
    PURCHASE_RETURN_COST_POOL_INSUFFICIENT = "PURCHASE_RETURN_COST_POOL_INSUFFICIENT"

    # 发票 (3xxx)
    INVOICE_NOT_FOUND = "INVOICE_NOT_FOUND"
    INVOICE_DUPLICATE_NUMBER = "INVOICE_DUPLICATE_NUMBER"
    INVOICE_INVALID_DATE = "INVOICE_INVALID_DATE"
    INVOICE_PDF_NOT_FOUND = "INVOICE_PDF_NOT_FOUND"
    INVOICE_TAX_REQUIRED = 'INVOICE_TAX_REQUIRED'
    INVOICE_LINE_TAX_DETAIL_REQUIRED = 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    INVOICE_LINE_EDIT_LOCKED = 'INVOICE_LINE_EDIT_LOCKED'
    INVOICE_LINK_ORDER_TYPE_INVALID = 'INVOICE_LINK_ORDER_TYPE_INVALID'
    # 蓝字发票必须显式给出建单动作：系统不猜、不给默认值
    INVOICE_ORDER_ACTION_REQUIRED = 'INVOICE_ORDER_ACTION_REQUIRED'
    # link_existing 关联采购单时供应商必须一致（校验同账本、供应商）
    INVOICE_LINK_SUPPLIER_MISMATCH = 'INVOICE_LINK_SUPPLIER_MISMATCH'
    # 同一无票采购只允许一次补票价税分离入账（采购单维度幂等）
    PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED = 'PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED'
    RED_INVOICE_LINE_LINK_REQUIRED = 'RED_INVOICE_LINE_LINK_REQUIRED'
    RED_INVOICE_EXCEEDS_ORIGINAL = 'RED_INVOICE_EXCEEDS_ORIGINAL'
    RED_INVOICE_REVIEW_REQUIRED = 'RED_INVOICE_REVIEW_REQUIRED'
    RED_INVOICE_PERIOD_AMBIGUOUS = 'RED_INVOICE_PERIOD_AMBIGUOUS'
    RED_INVOICE_PURCHASE_ALLOWANCE_UNSUPPORTED = 'RED_INVOICE_PURCHASE_ALLOWANCE_UNSUPPORTED'
    RED_INVOICE_AMOUNT_MISMATCH = 'RED_INVOICE_AMOUNT_MISMATCH'
    INVOICE_FACE_INVALID = 'INVOICE_FACE_INVALID'
    INTAKE_NOT_FOUND = "INTAKE_NOT_FOUND"
    INTAKE_ORIGINAL_REQUIRED = 'INTAKE_ORIGINAL_REQUIRED'
    INTAKE_FACE_CONFLICT = 'INTAKE_FACE_CONFLICT'
    INTAKE_INVALID_REFERENCE = 'INTAKE_INVALID_REFERENCE'
    INTAKE_UNSUPPORTED_FORMAT = 'INTAKE_UNSUPPORTED_FORMAT'
    INTAKE_FACTS_STALE = 'INTAKE_FACTS_STALE'
    INTAKE_FACTS_BUSY = 'INTAKE_FACTS_BUSY'
    INTAKE_PREVIEW_STALE = 'INTAKE_PREVIEW_STALE'
    INTAKE_FACTS_INCOMPLETE = 'INTAKE_FACTS_INCOMPLETE'
    INTAKE_FACE_INCOMPLETE = 'INTAKE_FACE_INCOMPLETE'
    INTAKE_DELIVERY_PENDING = 'INTAKE_DELIVERY_PENDING'
    INTAKE_PURPOSE_INVALID = 'INTAKE_PURPOSE_INVALID'
    INTAKE_AMOUNT_CONFLICT = 'INTAKE_AMOUNT_CONFLICT'
    INTAKE_LINE_TAX_CONFLICT = 'INTAKE_LINE_TAX_CONFLICT'
    INTAKE_PARTNER_INVALID = 'INTAKE_PARTNER_INVALID'
    INTAKE_PRODUCT_INVALID = 'INTAKE_PRODUCT_INVALID'
    INTAKE_VAT_INVALID = 'INTAKE_VAT_INVALID'
    INTAKE_SETTLEMENT_INVALID = 'INTAKE_SETTLEMENT_INVALID'
    INTAKE_PARAMETERS_INVALID = 'INTAKE_PARAMETERS_INVALID'
    INTAKE_CONFIRMATION_REQUIRED = 'INTAKE_CONFIRMATION_REQUIRED'
    INTAKE_CLASSIFICATION_CONFLICT = 'INTAKE_CLASSIFICATION_CONFLICT'
    SOURCE_PAYABLE_NOT_FOUND = 'SOURCE_PAYABLE_NOT_FOUND'
    INTAKE_BUSINESS_LOCKED = 'INTAKE_BUSINESS_LOCKED'
    INTAKE_NOTE_REASON_REQUIRED = 'INTAKE_NOTE_REASON_REQUIRED'

    # 财务 (4xxx)
    BALANCE_ALREADY_EXISTS = "BALANCE_ALREADY_EXISTS"
    BALANCE_SHEET_UNBALANCED = "BALANCE_SHEET_UNBALANCED"
    OPENING_BALANCE_HAS_POSTED_MOVES = "OPENING_BALANCE_HAS_POSTED_MOVES"
    OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED = "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"
    OPENING_BALANCE_LATE_CONFIRM_REQUIRED = "OPENING_BALANCE_LATE_CONFIRM_REQUIRED"
    OPENING_BALANCE_PREVIEW_STALE = "OPENING_BALANCE_PREVIEW_STALE"
    OPENING_BALANCE_REBUILD_BLOCKED = "OPENING_BALANCE_REBUILD_BLOCKED"
    OPENING_BALANCE_REBUILD_CHECK_FAILED = "OPENING_BALANCE_REBUILD_CHECK_FAILED"
    INCOME_STATEMENT_INVALID = "INCOME_STATEMENT_INVALID"
    TAX_CHECK_PARAMETERS_INVALID = 'TAX_CHECK_PARAMETERS_INVALID'
    PERIOD_CLOSED = 'PERIOD_CLOSED'
    DUPLICATE_DECLARATION = 'DUPLICATE_DECLARATION'
    DECLARATION_OVERRIDE_CONFIRM_REQUIRED = 'DECLARATION_OVERRIDE_CONFIRM_REQUIRED'
    MONTH_END_CONFIRM_REQUIRED = 'MONTH_END_CONFIRM_REQUIRED'
    # 小微资格待核（从业人数/资产总额未采集）且所得税测算差额非零：计提/冲回
    # 硬阻断（P0-1）。与 MONTH_END_CONFIRM_REQUIRED 不同——没有确认通道，不存在
    # 绕过参数，唯一出口是补录资格事实后重算。
    INCOME_TAX_QUALIFICATION_PENDING = 'INCOME_TAX_QUALIFICATION_PENDING'
    REVERSAL_ALREADY_DONE = 'REVERSAL_ALREADY_DONE'
    UNDO_NOT_AVAILABLE = 'UNDO_NOT_AVAILABLE'
    INVOICE_CERTIFICATION_INVALID = 'INVOICE_CERTIFICATION_INVALID'
    RECEIPT_NOT_FOUND = 'RECEIPT_NOT_FOUND'
    PAYMENT_NOT_FOUND = 'PAYMENT_NOT_FOUND'
    TAX_NOT_DECLARED = 'TAX_NOT_DECLARED'
    TAX_PAYMENT_AMOUNT_MISMATCH = 'TAX_PAYMENT_AMOUNT_MISMATCH'
    DUPLICATE_TAX_PAYMENT = 'DUPLICATE_TAX_PAYMENT'
    VAT_TRANSFER_OUT_MISSING = 'VAT_TRANSFER_OUT_MISSING'
    TAX_DECLARATION_SPLIT_MISMATCH = 'TAX_DECLARATION_SPLIT_MISMATCH'
    TAX_PAYMENT_ZERO = 'TAX_PAYMENT_ZERO'
    TAX_PAYMENT_UNSUPPORTED = 'TAX_PAYMENT_UNSUPPORTED'
    TAX_PAYMENT_REGISTRATION_NOT_FOUND = 'TAX_PAYMENT_REGISTRATION_NOT_FOUND'
    TAX_PAYMENT_REGISTRATION_NOT_VERIFIED = 'TAX_PAYMENT_REGISTRATION_NOT_VERIFIED'
    TAX_PAYMENT_REGISTRATION_CONVERT_MISMATCH = 'TAX_PAYMENT_REGISTRATION_CONVERT_MISMATCH'
    TAX_PAYMENT_REGISTRATION_DATE_RELATION_PENDING = 'TAX_PAYMENT_REGISTRATION_DATE_RELATION_PENDING'
    VAT_POLICY_REF_DATE_REQUIRED = 'VAT_POLICY_REF_DATE_REQUIRED'
    VAT_POLICY_PERIOD_UNSUPPORTED = 'VAT_POLICY_PERIOD_UNSUPPORTED'
    VAT_POLICY_EXPIRED = 'VAT_POLICY_EXPIRED'
    VAT_INVOICE_RATE_UNSUPPORTED = 'VAT_INVOICE_RATE_UNSUPPORTED'
    VAT_PERIOD_TYPE_MISMATCH = 'VAT_PERIOD_TYPE_MISMATCH'
    VAT_SALES_SPLIT_MISMATCH = 'VAT_SALES_SPLIT_MISMATCH'
    TAXPAYER_HISTORY_INCOMPLETE = 'TAXPAYER_HISTORY_INCOMPLETE'
    TAXPAYER_IDENTITY_UNCONFIRMED = 'TAXPAYER_IDENTITY_UNCONFIRMED'
    REPORT_TEMPLATE_REQUIRED = 'REPORT_TEMPLATE_REQUIRED'
    REPORT_VERSION_NOT_FOUND = 'REPORT_VERSION_NOT_FOUND'
    REPORT_VERSION_INPUT_INVALID = 'REPORT_VERSION_INPUT_INVALID'
    REPORT_VERSION_STALE = 'REPORT_VERSION_STALE'
    REPORT_EVIDENCE_INVALID = 'REPORT_EVIDENCE_INVALID'
    REPORT_EVIDENCE_NOT_FOUND = 'REPORT_EVIDENCE_NOT_FOUND'
    REPORT_EVIDENCE_STALE = 'REPORT_EVIDENCE_STALE'
    REPORT_EVIDENCE_CONFLICT = 'REPORT_EVIDENCE_CONFLICT'
    REPORT_SELECTION_INVALID = 'REPORT_SELECTION_INVALID'
    REPORT_TEMPLATE_INVALID = 'REPORT_TEMPLATE_INVALID'
    REPORT_PREVIEW_STALE = 'REPORT_PREVIEW_STALE'
    REPORT_NOT_READY = 'REPORT_NOT_READY'
    REPORT_EXPORT_VERIFICATION_FAILED = 'REPORT_EXPORT_VERIFICATION_FAILED'
    REPORT_CONTRACT_INVALID = 'REPORT_CONTRACT_INVALID'
    REPORT_WARNING_NOT_FOUND = 'REPORT_WARNING_NOT_FOUND'
    REPORT_BASELINE_NOT_FOUND = 'REPORT_BASELINE_NOT_FOUND'
    REPORT_EXPLANATION_NOT_FOUND = 'REPORT_EXPLANATION_NOT_FOUND'
    REPORT_TRACE_INVALID = 'REPORT_TRACE_INVALID'
    KNOWLEDGE_RULE_NOT_FOUND = 'KNOWLEDGE_RULE_NOT_FOUND'
    KNOWLEDGE_RULE_INVALID = 'KNOWLEDGE_RULE_INVALID'
    KNOWLEDGE_RULE_SOURCE_CONFLICT = 'KNOWLEDGE_RULE_SOURCE_CONFLICT'
    KNOWLEDGE_RULE_VERSION_CONFLICT = 'KNOWLEDGE_RULE_VERSION_CONFLICT'
    CASH_FLOW_STATEMENT_INVALID = "CASH_FLOW_STATEMENT_INVALID"
    # 凭证（AccountMove）按 ID 查不到：领域缺失语义，不再用 VALIDATION_ERROR 顶替
    JOURNAL_MOVE_NOT_FOUND = "JOURNAL_MOVE_NOT_FOUND"

    # 商品 (5xxx)
    PRODUCT_NOT_FOUND = "PRODUCT_NOT_FOUND"
    PRODUCT_HAS_TRANSACTIONS = "PRODUCT_HAS_TRANSACTIONS"
    # 商品编码在账本内必须唯一（同一账本内 SKU 已被其他商品占用）
    PRODUCT_SKU_DUPLICATE = "PRODUCT_SKU_DUPLICATE"

    # 账本 (5.5xxx)
    ACCOUNT_HAS_BUSINESS_DATA = "ACCOUNT_HAS_BUSINESS_DATA"
    ACCOUNT_NOT_FOUND = 'ACCOUNT_NOT_FOUND'
    ACCOUNT_SELECTION_REQUIRED = 'ACCOUNT_SELECTION_REQUIRED'
    ACCOUNT_MISMATCH = 'ACCOUNT_MISMATCH'
    INSTANCE_MISMATCH = 'INSTANCE_MISMATCH'
    LEDGER_IDENTITY_MISMATCH = 'LEDGER_IDENTITY_MISMATCH'
    LEDGER_OWNERSHIP_UNRESOLVED = "LEDGER_OWNERSHIP_UNRESOLVED"
    LEDGER_READ_ONLY = "LEDGER_READ_ONLY"
    # 账套存在但总账未初始化（写链懒建）：读侧显式缺口，不折 0、不 500
    LEDGER_NOT_INITIALIZED = "LEDGER_NOT_INITIALIZED"

    # 小微资格期间事实（所属期资格资料，entity_qualification_facts）
    QUALIFICATION_FACT_NOT_FOUND = 'QUALIFICATION_FACT_NOT_FOUND'
    # 同口径同所属期已有事实行：重复录入明确报错，不静默覆盖
    QUALIFICATION_FACT_DUPLICATE = 'QUALIFICATION_FACT_DUPLICATE'
    QUALIFICATION_FACT_INPUT_INVALID = 'QUALIFICATION_FACT_INPUT_INVALID'
    # 资产金额值与单位必须成对显式传入（元/万元），缺一即拒
    QUALIFICATION_ASSET_INPUT_INVALID = 'QUALIFICATION_ASSET_INPUT_INVALID'

    # 合作伙伴 (6xxx)
    SUPPLIER_HAS_ORDERS = "SUPPLIER_HAS_ORDERS"
    SUPPLIER_NOT_FOUND = "SUPPLIER_NOT_FOUND"
    CUSTOMER_HAS_ORDERS = "CUSTOMER_HAS_ORDERS"
    CUSTOMER_NOT_FOUND = "CUSTOMER_NOT_FOUND"
    # 伙伴税号同账本唯一；名称不唯一，但重名创建需显式确认
    PARTNER_TAX_ID_DUPLICATE = "PARTNER_TAX_ID_DUPLICATE"
    PARTNER_NAME_SUSPECTED_DUPLICATE = "PARTNER_NAME_SUSPECTED_DUPLICATE"

    # 现金流 (7xxx)
    CASH_FLOW_NOT_FOUND = "CASH_FLOW_NOT_FOUND"

    # 费用 (8xxx)
    EXPENSE_NOT_FOUND = "EXPENSE_NOT_FOUND"
    EXPENSE_CATEGORY_INVALID = "EXPENSE_CATEGORY_INVALID"
    EXPENSE_FUNCTIONAL_CATEGORY_INVALID = "EXPENSE_FUNCTIONAL_CATEGORY_INVALID"
    EXPENSE_DUPLICATE_SUSPECTED = "EXPENSE_DUPLICATE_SUSPECTED"
    # 周期费用计划：同一请求号被用于不同载荷，不静默重放也不新建
    EXPENSE_PLAN_REQUEST_ID_CONFLICT = "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
    BANK_TRANSACTION_DUPLICATE = "BANK_TRANSACTION_DUPLICATE"

    # 固定资产 (8.5xxx)
    FIXED_ASSET_NOT_FOUND = "FIXED_ASSET_NOT_FOUND"
    # 资产类别非法：固定资产与无形资产共用一条模板，类别清单各自传入
    ASSET_CATEGORY_INVALID = "ASSET_CATEGORY_INVALID"

    # 银行账户 (9xxx)
    BANK_ACCOUNT_NOT_FOUND = "BANK_ACCOUNT_NOT_FOUND"
    # 付款出款账户缺失/不属于本账本：模板自带「本次未新增付款」这层结论，
    # 因为这两条是「拒收本次付款」而不是「某个字段格式不对」，用户最需要先知道
    # 账没有动。走通用 TRUTH_SOURCE_FIELD_MISSING 只能表达「字段缺值」，
    # 补文案又必须绕开 message=（Error-AP2 禁止），所以单列专用码。
    PAYMENT_BANK_FIELD_MISSING = "PAYMENT_BANK_FIELD_MISSING"
    PAYMENT_BANK_NOT_IN_BOOK = "PAYMENT_BANK_NOT_IN_BOOK"
    BANK_TRANSACTION_NOT_FOUND = "BANK_TRANSACTION_NOT_FOUND"
    BANK_TRANSACTION_NOT_OUTFLOW = "BANK_TRANSACTION_NOT_OUTFLOW"
    BANK_TRANSACTION_REVERSED = "BANK_TRANSACTION_REVERSED"
    BANK_TRANSACTION_ALREADY_LINKED = "BANK_TRANSACTION_ALREADY_LINKED"
    BANK_TRANSACTION_DIRECTION_MISMATCH = "BANK_TRANSACTION_DIRECTION_MISMATCH"
    BANK_ENTRY_KIND_INVALID = "BANK_ENTRY_KIND_INVALID"

    # 个人流水与个人垫付 (9.5xxx)
    PERSONAL_CATEGORY_INVALID = "PERSONAL_CATEGORY_INVALID"
    PERSONAL_ADVANCE_DEBIT_ACCOUNT_INVALID = "PERSONAL_ADVANCE_DEBIT_ACCOUNT_INVALID"
    REPAYMENT_ALREADY_REVERSED = "REPAYMENT_ALREADY_REVERSED"
    # 偿还分配明细
    ALLOCATION_EXCEEDS_REPAYMENT = "ALLOCATION_EXCEEDS_REPAYMENT"
    ALLOCATION_EXCEEDS_ADVANCE_BALANCE = "ALLOCATION_EXCEEDS_ADVANCE_BALANCE"
    ALLOCATION_DUPLICATE = "ALLOCATION_DUPLICATE"
    ALLOCATION_ALREADY_REVERSED = "ALLOCATION_ALREADY_REVERSED"

    # 项目成本归集 (9.6xxx)
    PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
    PROJECT_CLOSED_FOR_ISSUE = "PROJECT_CLOSED_FOR_ISSUE"
    PROJECT_COST_SOURCE_FORBIDDEN = "PROJECT_COST_SOURCE_FORBIDDEN"
    PROJECT_COST_SOURCE_COLLECTED = "PROJECT_COST_SOURCE_COLLECTED"
    PROJECT_COST_CHANNEL_INVALID = "PROJECT_COST_CHANNEL_INVALID"
    PROJECT_LABOR_ENGAGEMENT_INVALID = "PROJECT_LABOR_ENGAGEMENT_INVALID"
    PROJECT_LABOR_WITHHOLDING_INVALID = "PROJECT_LABOR_WITHHOLDING_INVALID"
    PROJECT_LABOR_PENDING_REQUIRES_ADVANCE = "PROJECT_LABOR_PENDING_REQUIRES_ADVANCE"
    PROJECT_LABOR_ENGAGEMENT_PENDING = "PROJECT_LABOR_ENGAGEMENT_PENDING"
    PROJECT_LABOR_CONFIRM_INVALID = "PROJECT_LABOR_CONFIRM_INVALID"
    PROJECT_COST_ENTRY_NOT_FOUND = "PROJECT_COST_ENTRY_NOT_FOUND"
    PROJECT_ISSUE_PRODUCT_INVALID = "PROJECT_ISSUE_PRODUCT_INVALID"
    # 通用通道引用「已自过账」的来源单据（防同一笔支出再过一遍 4001）
    PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY = "PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY"
    # 无票硬件这条线的入口口径：必须引用已有垫付单、必须带待核说明
    PROJECT_HARDWARE_ENTRY_INVALID = "PROJECT_HARDWARE_ENTRY_INVALID"
    PROJECT_HARDWARE_NOTE_REQUIRED = "PROJECT_HARDWARE_NOTE_REQUIRED"
    # 个人垫付归集线（借 4001/贷 2241 的垫付单被归集行引用）
    PROJECT_ADVANCE_NOT_COLLECTABLE = "PROJECT_ADVANCE_NOT_COLLECTABLE"
    PROJECT_ADVANCE_AMOUNT_MISMATCH = "PROJECT_ADVANCE_AMOUNT_MISMATCH"
    PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE = "PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE"
    # 项目主数据
    PROJECT_NAME_DUPLICATE = "PROJECT_NAME_DUPLICATE"
    # 项目完工结转 (9.6xxx)
    PROJECT_TRANSFER_NOT_FOUND = "PROJECT_TRANSFER_NOT_FOUND"
    PROJECT_TRANSFER_NOTHING_TO_TRANSFER = "PROJECT_TRANSFER_NOTHING_TO_TRANSFER"
    PROJECT_TRANSFER_ENTRY_ALREADY_CLOSED = "PROJECT_TRANSFER_ENTRY_ALREADY_CLOSED"
    PROJECT_TRANSFER_ENTRY_INVALID = "PROJECT_TRANSFER_ENTRY_INVALID"
    PROJECT_TRANSFER_LEDGER_MISMATCH = "PROJECT_TRANSFER_LEDGER_MISMATCH"

    # 会计准则违规 (10xxx)
    RULE_VIOLATION = "RULE_VIOLATION"

    # 凭证来源引用：来源单据类型缺失/为空拒绝过账，不写 source_type 为 NULL 的凭证
    JOURNAL_SOURCE_MODEL_REQUIRED = "JOURNAL_SOURCE_MODEL_REQUIRED"

    # 通用 (9xxx)
    VALIDATION_ERROR = "VALIDATION_ERROR"
    # 月结/反月结/订单/库存成本/冲红/更正/回放/核对/期初的专用语义码（Error-AP3：不共用 VALIDATION_ERROR）
    MONTH_END_PRECHECK_FAILED = "MONTH_END_PRECHECK_FAILED"
    REOPEN_REASON_REQUIRED = "REOPEN_REASON_REQUIRED"
    ORDER_STATUS_MANUAL_FORBIDDEN = "ORDER_STATUS_MANUAL_FORBIDDEN"
    INVENTORY_COST_BASIS_INVALID = "INVENTORY_COST_BASIS_INVALID"
    JOURNAL_REVERSAL_INVALID = "JOURNAL_REVERSAL_INVALID"
    PERIOD_NOT_CLOSED = "PERIOD_NOT_CLOSED"
    PERIOD_REOPEN_DEPENDENCY = "PERIOD_REOPEN_DEPENDENCY"
    CORRECTION_REQUEST_INVALID = "CORRECTION_REQUEST_INVALID"
    CORRECTION_BLOCKED = "CORRECTION_BLOCKED"
    HISTORY_REPLAY_INVALID = "HISTORY_REPLAY_INVALID"
    RECONCILIATION_QUERY_INVALID = "RECONCILIATION_QUERY_INVALID"
    OBSERVATION_BLOCKED = "OBSERVATION_BLOCKED"
    OPENING_BALANCE_ITEM_INVALID = "OPENING_BALANCE_ITEM_INVALID"
    OPENING_BALANCE_REQUEST_INVALID = "OPENING_BALANCE_REQUEST_INVALID"
    # 兜底分支禁令（G-40）：缺值不得用另一字段、静态主数据或推算值顶替
    TRUTH_SOURCE_FIELD_MISSING = "TRUTH_SOURCE_FIELD_MISSING"
    DUPLICATE_ENTRY = "DUPLICATE_ENTRY"
    CONFIRMATION_ALREADY_APPROVED = "CONFIRMATION_ALREADY_APPROVED"
    CONFIRMATION_CARD_MISMATCH = "CONFIRMATION_CARD_MISMATCH"
    CONFIRMATION_CANDIDATE_CONFLICT = "CONFIRMATION_CANDIDATE_CONFLICT"
    CONFIRMATION_SUMMARY_CHANGED = "CONFIRMATION_SUMMARY_CHANGED"
    DATA_INTEGRITY_ERROR = "DATA_INTEGRITY_ERROR"
    READONLY_DATA = "READONLY_DATA"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    ENDPOINT_NOT_ALLOWED_FOR_AI = "ENDPOINT_NOT_ALLOWED_FOR_AI"
    SECURITY_VIOLATION = "SECURITY_VIOLATION"
    # 旧格式口令（单轮 SHA256 + 固定密钥）兼容分支已删除，实测真实账本 0 个旧格式用户
    LEGACY_PASSWORD_FORMAT_UNSUPPORTED = "LEGACY_PASSWORD_FORMAT_UNSUPPORTED"
    # 写入链路的操作人只认调用方带来的身份；缺身份不兜底成 'user'
    OPERATOR_NOT_IDENTIFIED = "OPERATOR_NOT_IDENTIFIED"
    # 首次初始化不以猜出来的口令建号
    AUTO_LOGIN_PASSWORD_NOT_CONFIGURED = "AUTO_LOGIN_PASSWORD_NOT_CONFIGURED"
    # 建号/用户管理仅限管理员
    AUTH_USER_MANAGE_FORBIDDEN = "AUTH_USER_MANAGE_FORBIDDEN"
    # 建号用户名与现有用户冲突
    AUTH_USERNAME_TAKEN = "AUTH_USERNAME_TAKEN"
    # ── 全局认证边界（B2）──
    # 受保护接口缺少登录令牌
    AUTH_REQUIRED = "AUTH_REQUIRED"
    # 令牌伪造、过期或用户已停用
    AUTH_TOKEN_INVALID = "AUTH_TOKEN_INVALID"
    # 非管理员访问未授予的账本
    ACCOUNT_ACCESS_DENIED = "ACCOUNT_ACCESS_DENIED"
    # 非管理员调用账本写接口或成员接口
    ADMIN_REQUIRED = "ADMIN_REQUIRED"
    # 临时密码未改：服务端业务拦截
    PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"
    # 用户管理（AP-8 收敛）
    AUTH_USER_NOT_FOUND = "AUTH_USER_NOT_FOUND"
    AUTH_CANNOT_DISABLE_SELF = "AUTH_CANNOT_DISABLE_SELF"
    AUTH_LAST_ADMIN_PROTECTED = "AUTH_LAST_ADMIN_PROTECTED"
    AUTH_CANNOT_RESET_SELF = "AUTH_CANNOT_RESET_SELF"
    AUTH_ACCOUNT_LOCKED = "AUTH_ACCOUNT_LOCKED"
    # 空库引导入口已被使用过（B2 双空校验）
    BOOTSTRAP_ALREADY_INITIALIZED = "BOOTSTRAP_ALREADY_INITIALIZED"
    # 用户名或口令错误（登录/刷新失败，AP-8 收敛）
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    # 已初始化后关闭注册入口（AP-8 收敛）
    AUTH_REGISTRATION_CLOSED = "AUTH_REGISTRATION_CLOSED"
    # 删除账本前置拒绝：仍被用户设为默认账本
    ACCOUNT_DEFAULT_IN_USE = "ACCOUNT_DEFAULT_IN_USE"
    # 账本成员授权（B4）
    ACCOUNT_MEMBER_NOT_FOUND = "ACCOUNT_MEMBER_NOT_FOUND"
    ACCOUNT_LAST_MEMBERSHIP_PROTECTED = "ACCOUNT_LAST_MEMBERSHIP_PROTECTED"
    # 登录频率限制（进程内 20 次/5 分钟）
    AUTH_LOGIN_RATE_LIMITED = "AUTH_LOGIN_RATE_LIMITED"
    # 账号已停用
    AUTH_ACCOUNT_DISABLED = "AUTH_ACCOUNT_DISABLED"
    # 改密：旧口令错误 / 新旧口令相同
    AUTH_OLD_PASSWORD_INCORRECT = "AUTH_OLD_PASSWORD_INCORRECT"
    AUTH_PASSWORD_UNCHANGED = "AUTH_PASSWORD_UNCHANGED"


# ErrorCode → (HTTP status, default action, 中文消息模板, AI指令)
@dataclass(frozen=True)
class ContextMessage:
    """One error-code default plus fixed, registered reason-specific templates.

    Caller data may identify an existing reason; arbitrary caller-provided
    prose cannot replace authentication/permission/internal-error messages.
    """
    default: str
    reasons: tuple[tuple[str, str], ...]

    def format(self, **data: Any) -> str:
        reason = data.get("reason_code")
        chosen = dict(self.reasons).get(reason, self.default) if isinstance(reason, str) else self.default
        return chosen.format(**data)


ERROR_REGISTRY: dict[ErrorCode, tuple[int, ActionType, str | ContextMessage, str]] = {
    ErrorCode.TODO_INPUT_INVALID: (422, ActionType.USER_INPUT, '待办输入或期限依据不完整，请核对事项、税种、属期及历史身份', 'STOP_RETRYING. 补齐明确依据，不猜截止日，不修改账务余额。'),
    ErrorCode.TODO_STALE: (409, ActionType.USER_INPUT, '待办事实或处理决定已变化，请刷新后重新核对', 'STOP_RETRYING. 重新读取事项，不替换指纹自动重试。'),
    ErrorCode.TODO_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本没有此项未完成待办，请刷新业务状态', 'STOP_RETRYING. 不跨账本引用，不人为恢复已完成业务。'),
    ErrorCode.TODO_QUERY_FAILED: (503, ActionType.RETRY, '待办查询失败，无法判断是否存在未完成事项，请重试', '查询失败不是无待办；保留未知状态，不能宣称全部完成。'),
    ErrorCode.FACT_INPUT_INVALID: (422, ActionType.USER_INPUT, '业务事实记录不完整：{details}', 'STOP_RETRYING. 人工记录必须写明状态、来源和依据，不猜状态、不覆盖推导依据。'),
    ErrorCode.FACT_QUERY_FAILED: (503, ActionType.RETRY, '业务事实查询失败，无法判断已确认与未确认事项，请重试', '查询失败不代表没有事实；保留未知状态，不用空清单冒充已核对。'),
    ErrorCode.INVOICE_FACE_INVALID: (
        422, ActionType.USER_INPUT, '票面字段校验失败：{details}',
        'STOP_RETRYING. 请按字段定位核对原件并补充，不能编造票号、日期、金额或税率。'
    ),
    ErrorCode.INVOICE_TAX_REQUIRED: (
        422, ActionType.USER_INPUT, '更新关联发票金额必须明确提供票面税额；零税额也需明确填写。',
        'STOP_RETRYING. 请向用户核对票面税额，不按税率推算，不以零补齐未知税额。'
    ),
    ErrorCode.ACCOUNT_NOT_FOUND: (
        404, ActionType.USER_SELECT, '目标账本不存在，请从连接信息中明确选择账本。',
        'STOP_RETRYING. 请读取连接信息，请用户核对实例并选择现有账本，不要创建订单或自动切换账本。'
    ),
    ErrorCode.INSTANCE_MISMATCH: (
        409, ActionType.USER_SELECT, ContextMessage('实例身份缺失或与目标不一致，请核对连接后重试。', (
            ('attempt_authority_unverified', '原次所属账套、恢复代或者成员身份无法核实，请只读核对原单'),
        )),
        'STOP_RETRYING. 请重新读取连接信息，核对实例及账本；用户确认前不得继续写入。'
    ),
    ErrorCode.LEDGER_IDENTITY_MISMATCH: (
        409, ActionType.USER_SELECT,
        ContextMessage('账本身份缺失或已变更，本次没有执行。请刷新或升级客户端，重新选择账本并核对原业务；不要直接重提旧表单。', (
            ('membership_changed', '该账套授权已改变，请重新选择并再次核对本次操作。'),
        )),
        'STOP_RETRYING. 核对实例和账本身份，保留旧请求供核查；不得自动补代际或改投另一账本。'
    ),
    ErrorCode.ACCOUNT_SELECTION_REQUIRED: (
        409, ActionType.USER_SELECT, '尚未选择账本，请先核对实例并明确选择账本。',
        'STOP_RETRYING. 读取连接信息并由用户选择账本，不默认使用第一本账。'
    ),
    ErrorCode.ACCOUNT_MISMATCH: (
        409, ActionType.USER_SELECT, '显式账本与当前选中账本不一致，请重新选择账本。',
        'STOP_RETRYING. 不跨账本写入或读取；重新读取连接信息并让用户确认账本。'
    ),
    # 库存
    ErrorCode.INVENTORY_INSUFFICIENT: (
        409, ActionType.USER_CONFIRM,
        "库存不足: 需要 {required}, 当前 {current}",
        "STOP_RETRYING. 库存不足，请向用户确认：是否强制出库？还是取消本次操作？"
    ),
    ErrorCode.INVENTORY_NEGATIVE_AMOUNT: (
        422, ActionType.USER_INPUT,
        "扣减数量不能为负: {amount}",
        "STOP_RETRYING. 数量无效，请向用户确认正确的扣减数量。"
    ),
    ErrorCode.INVENTORY_ADJUSTMENT_NOT_FOUND: (
        404, ActionType.NONE,
        "库存调整记录不存在: adj_id={adj_id}",
        "STOP_RETRYING. 库存调整记录不存在，请先核对盘点调整流水或调整单号。"
    ),
    ErrorCode.INVENTORY_ADJUSTMENT_ALREADY_APPROVED: (
        409, ActionType.NONE,
        "库存调整已审批: adj_id={adj_id}",
        "STOP_RETRYING. 该盘点调整已转销，不要重复审批；如需更正请先冲红原调整。"
    ),
    ErrorCode.INVENTORY_CACHE_ROW_MISSING: (
        409, ActionType.CONTACT_ADMIN,
        "库存缓存记录缺失: 商品 #{product_id} 有库存流水但没有 Inventory 缓存行，无法冲红；"
        "请先核对库存数据一致性（有流水的追踪商品必有缓存行）。",
        "STOP_RETRYING. 缓存行缺失是数据不一致，不要反复重试冲红；请排查该商品的 Inventory 行为何丢失后重试。"
    ),

    # 订单
    ErrorCode.UNIT_PRICE_ZERO_UNSUPPORTED: (
        422, ActionType.USER_INPUT,
        "本系统不支持 0 单价行（无赠品/无偿赠送业务）：字段“{field_label}”必须大于 0，收到 {unit_price}。"
        "合法取值：{valid_values_text}",
        "STOP_RETRYING. 单价必须大于 0。本系统没有赠品/无偿赠送业务，也不做视同销售；"
        "请让用户提供真实成交单价，不要填 0 或按市场价代算。",
    ),
    ErrorCode.ORDER_NOT_FOUND: (
        404, ActionType.NONE,
        "{order_type}不存在: ID={order_id}",
        "STOP_RETRYING. {order_type}不存在，请检查ID是否正确，或向用户确认正确的{order_type}。"
    ),
    ErrorCode.ORDER_ITEMS_FOLLOW_INVOICE: (
        409, ActionType.USER_INPUT,
        "销售单 {order_no} 已关联发票，不能直接修改明细。请核对原发票，需更正时红冲原票后重新生成销售单。",
        "STOP_RETRYING. 已关联发票的销售单不能单独改明细，请先核对原票和关联关系。",
    ),
    ErrorCode.SALE_SOURCE_UNVERIFIED: (
        422, ActionType.USER_INPUT,
        "销售单 {order_no} 无法确认无票销售来源，请核实原单和发票关联。",
        "STOP_RETRYING. 核实来源前，请勿编辑明细。",
    ),
    ErrorCode.SALE_EDIT_STATUS_CONFLICT: (
        422, ActionType.USER_INPUT,
        "销售单 {order_no} 修改明细时不能同时切换订单状态，请单独删除，录错后重新录入。",
        "STOP_RETRYING. 明细和状态必须分别操作。",
    ),
    ErrorCode.SALE_EDIT_HAS_RETURNS: (
        422, ActionType.USER_INPUT,
        "销售单 {order_no} 已有退货记录，不能修改原明细，请核对退货单。",
        "STOP_RETRYING. 保留原销售行作为退货依据。",
    ),
    ErrorCode.SALE_BELOW_RECEIVED: (
        422, ActionType.USER_INPUT,
        "销售单 {order_no} 修改后总额 {gross} 元低于净收款 {received} 元，差额 {difference} 元，请先核对收款。",
        "STOP_RETRYING. 不得自动更改收款或转移差额。",
    ),
    ErrorCode.SALE_CUSTOMER_LOCKED: (
        422, ActionType.USER_INPUT,
        "销售单 {order_no} 已入账或存在关联业务，不能直接更换客户，如录错请删除后重新录入。",
        "STOP_RETRYING. 请保留原客户及关联记录。",
    ),
    ErrorCode.SALE_TOTAL_LOCK_UNSUPPORTED: (
        422, ActionType.USER_INPUT,
        "销售单不能锁定总额，请核对商品明细。无票销售请逐行填写含税成交单价。",
        "STOP_RETRYING. 不要提交自定义总额。",
    ),
    ErrorCode.PURCHASE_SUPPLIER_LOCKED: (
        422, ActionType.USER_INPUT,
        "采购单 {order_no} 已入账或存在关联业务，不能直接更换供应商，如录错请删除后重新录入。",
        "STOP_RETRYING. 请保留原供应商及关联记录。",
    ),
    ErrorCode.ORDER_NOT_EDITABLE: (
        409, ActionType.USER_INPUT,
        "单据 {order_no} 已锁定，仅无关联的草稿允许修改。录入有误请删除后重新录入，已删除的单据只能查看。",
        "STOP_RETRYING. 禁止修改或恢复原单，需由用户确认删除后重新录入。"
    ),
    ErrorCode.ORDER_INVALID_STATE: (
        409, ActionType.USER_SELECT,
        "当前状态 {status} 不允许 {action}",
        "STOP_RETRYING. 状态不允许该操作，请向用户说明当前状态，并询问想执行什么操作。"
    ),
    ErrorCode.ORDER_HAS_BUSINESS_RECORDS: (
        409, ActionType.USER_CONFIRM,
        "单据 {order_no} 已有业务记录（{details}），不能硬删除；请改用作废或红冲",
        "STOP_RETRYING. 已发生业务的单据禁止删除，保留审计轨迹；改走作废/红冲流程。"
    ),
    ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS: (
        409, ActionType.USER_INPUT,
        "{order_type} {order_no} 还有 {count} 笔有效{kind_label}，不能直接取消：{related_summary}。"
        "请先逐笔冲销关联{kind_label}，确认银行和往来回到预期后再取消本单；"
        "若钱已实际退回，可在取消时显式选择「已实际退款」，由系统同时冲销关联{kind_label}。",
        "STOP_RETRYING. 带有效收款/付款的单据不能直接取消；先按提示逐笔冲销关联收付款"
        "（网页：资金流水页 → 对应收款/付款记录 → 冲销；助手：reverse_receipt 或 reverse_payment），"
        "确认银行与往来回到预期后再取消；只有用户明确确认钱已实际退回时，才可带 "
        "cash_handling='refund' 重新取消，由系统同时冲销关联收付款；不要自行推断退款。"
    ),
    ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS: (
        409, ActionType.USER_INPUT,
        "{order_type} {order_no} 已有部分退货（累计已退 {returned_quantity} 件，未退 {remaining_quantity} 件，"
        "原单 {original_quantity} 件；{return_summary}），不能整单取消。"
        "未退部分请按退货流程处理（{return_entry}），有明确业务依据后再处理；"
        "整单取消会按原单全部数量再次冲回库存、往来和凭证。",
        "STOP_RETRYING. 该单据已有有效退货，整单取消会把已退部分重复冲回库存、往来和凭证；"
        "未退部分只能按退货流程处理并需有明确业务依据，不要重试取消或绕过。"
    ),
    ErrorCode.ORDER_CANCEL_FULLY_RETURNED: (
        409, ActionType.USER_INPUT,
        "{order_type} {order_no} 已全部退货（累计已退 {returned_quantity} 件，原单 {original_quantity} 件；"
        "{return_summary}），不能整单取消。"
        "整单取消会按原单全部数量再次冲回库存、往来和凭证；如需更正退货，请按退货流程核对原退货单"
        "（{return_entry}）。",
        "STOP_RETRYING. 该单据已全部退货，再整单取消会重复冲回库存、往来和凭证；"
        "不要重试取消，如需更正请按退货流程核对原退货单。"
    ),
    ErrorCode.ORDER_SETTLEMENT_NEEDS_REVIEW: (
        409, ActionType.USER_INPUT,
        "{order_type} {order_no} 存在退货记录，但退货金额无法核对（{review_reason}），"
        "剩余{settlement_label}待核，不能按原单总额 {original_total} 元继续{action}。"
        "请先核对退货单、红字发票和库存冲回流水。",
        "STOP_RETRYING. 该单据存在无法核对的退货证据，不能按原单总额继续付款或催收；"
        "请先核对退货单、红字发票和库存冲回流水，补齐可追溯退货依据。"
    ),
    ErrorCode.ORDER_EMPTY_ITEMS: (
        422, ActionType.USER_INPUT,
        "{order_type}至少包含1个商品",
        "STOP_RETRYING. 订单为空，请向用户确认要添加哪些商品。"
    ),
    ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED: (
        422, ActionType.USER_INPUT,
        "采购单多行缺少票面行税额，无法准确计算成本或退货；请按票面逐行补录税额，或从带行税额的发票重新生成采购单（整票税额为 0 的多行可不填）。",
        "STOP_RETRYING. 不要按税率推算票面税额或将整票税额按金额比例分摊；请向用户索取票面逐行税额。"
    ),
    ErrorCode.PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH: (
        409, ActionType.USER_INPUT,
        "疑似同一笔采购已按无票采购入库：供应商「{supplier_name}」在 {business_date} 已有含税合计 "
        "{amount_with_tax} 的无票采购单 {matched_order_nos}；再自动新建采购单会把同一笔采购重复计入库存。"
        "请改用 purchase_order_action=link_existing 并传 related_order_id={matched_order_ids} 关联原单。",
        "STOP_RETRYING. 命中的无票采购已按实际成交金额计入存货，auto_create 再建一张同金额采购单必然重复入库；"
        "请改用 purchase_order_action=link_existing 并带 related_order_id 关联既有采购单，不要重试 auto_create。"
    ),
    ErrorCode.ORDER_DUPLICATE_PRODUCT: (
        422, ActionType.USER_INPUT,
        "同一张单据不可出现两行同一商品，重复商品ID: {product_ids}；"
        "蓝票请按不同商品分行录入，折扣/赠品用金额或数量调整表达，不要拆成同商品多行。",
        "STOP_RETRYING. 同一商品多行属于票据异常，请向用户确认按不同商品分行或合并同商品行；不要静默合并。"
    ),
    ErrorCode.PURCHASE_CANCEL_COST_POOL_INSUFFICIENT: (
        409, ActionType.USER_INPUT,
        "取消采购单 {order_no} 会把库存账面价值冲成负数：商品“{product_name}”当前库存价值 "
        "{current_value} 元，按原采购成本冲回需 {reversal_amount} 元。"
        "请先红冲相关销售单把该商品的库存价值补回来，或改走红字采购退货流程，再取消采购单。",
        "STOP_RETRYING. 库存池已被销售出库按移动加权平均消耗，整单取消按原流水成本冲回会让库存价值变负；"
        "先红冲相关销售单或改走采购退货流程，不要直接重试取消。"
    ),
    ErrorCode.PURCHASE_RETURN_COST_POOL_INSUFFICIENT: (
        409, ActionType.USER_INPUT,
        "采购退货 {order_no} 会把库存账面价值冲成负数：商品“{product_name}”当前库存价值 "
        "{current_value} 元，按原采购成本冲回本次退货需 {reversal_amount} 元。"
        "请先红冲相关销售单把该商品的库存价值补回来，或减少本次退货数量后再退货。",
        "STOP_RETRYING. 库存池已被销售出库按移动加权平均消耗，本次退货按分摊成本冲回会让库存价值变负；"
        "先红冲相关销售单或减少退货数量，不要直接重试退货。"
    ),

    # 发票
    ErrorCode.INVOICE_NOT_FOUND: (
        404, ActionType.NONE,
        "发票不存在",
        "STOP_RETRYING. 发票不存在，请检查发票ID或号码是否正确。"
    ),
    ErrorCode.INVOICE_DUPLICATE_NUMBER: (
        409, ActionType.USER_INPUT,
        "发票号码「{invoice_number}」在当前账本已存在（已有记录 ID={existing_id}，"
        "票号={existing_invoice_no}，代码={existing_invoice_code}，对方={counterparty_name}）；"
        "请核对是否重复录入，或改用已有记录。",
        "STOP_RETRYING. 发票号码重复，请向用户确认正确的发票号码；已有记录用 data.existing_id 定位。"
    ),
    ErrorCode.INVOICE_INVALID_DATE: (
        422, ActionType.USER_INPUT,
        "日期格式无效: {date}，应为 YYYY-MM-DD",
        "STOP_RETRYING. 日期格式错误，请向用户确认正确的日期（格式：YYYY-MM-DD）。"
    ),
    ErrorCode.INVOICE_PDF_NOT_FOUND: (
        404, ActionType.USER_INPUT,
        "发票PDF文件不存在，请先上传原件后再下载",
        "STOP_RETRYING. 发票记录存在但PDF原件缺失，请重新上传原件或核对票面信息，不要声称已取得PDF。"
    ),
    ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED: (
        422, ActionType.USER_INPUT,
        "发票第 {line} 行缺少票面税额；多行含税发票必须提供逐行税额，单行发票可用整票税额。",
        "STOP_RETRYING. 请从发票明细录入每行税额，不要按税率推导或按整票比例分摊。"
    ),
    ErrorCode.INVOICE_LINE_EDIT_LOCKED: (
        409, ActionType.USER_INPUT,
        "发票 {invoice_no} 已确认，不能改写票面、关联单据或明细。请按冲红流程更正后重新录入。",
        "STOP_RETRYING. 已确认发票只读，保留审计记录，按冲红流程更正。"
    ),
    ErrorCode.RED_INVOICE_LINE_LINK_REQUIRED: (
        422, ActionType.USER_INPUT,
        "红字发票第 {line} 行必须关联具体蓝票行；同一商品多行时不能按商品名称或型号自动匹配，请人工确认原行。",
        "STOP_RETRYING. 请向用户核对每条红字行对应的原蓝票行，不要按商品或金额自动匹配。"
    ),
    ErrorCode.RED_INVOICE_EXCEEDS_ORIGINAL: (
        409, ActionType.USER_INPUT,
        "红字发票第 {line} 行超过原蓝票行可红冲范围：{detail}；请核对原行已红冲数量和金额。",
        "STOP_RETRYING. 累计红冲不得超过原行；请核对已红冲记录，不要重复冲销。"
    ),
    ErrorCode.RED_INVOICE_REVIEW_REQUIRED: (
        409, ActionType.USER_INPUT,
        "红字发票 {invoice_no} 处于待核状态：{reason}；请核对原件、原行映射或税务状态后再入账。",
        "STOP_RETRYING. 待核红票不得自动生成采购、库存或会计凭证；先人工确认并更新红票。"
    ),
    ErrorCode.RED_INVOICE_PERIOD_AMBIGUOUS: (
        409, ActionType.USER_INPUT,
        "原业务期间 {period} 已月结，且本次变更类型未明确；请区分开票错误、实物退货或销售折让后再处理。",
        "STOP_RETRYING. 已月结期间不能按旧凭证日期覆盖；真实退货/折让请使用对应变更类型和实际发生日期。"
    ),
    ErrorCode.RED_INVOICE_PURCHASE_ALLOWANCE_UNSUPPORTED: (
        409, ActionType.USER_INPUT,
        "采购折让含不含税净额 {amount}，系统无法自动判断应冲存货还是成本；请人工确认后处理。",
        "STOP_RETRYING. 不要猜测采购折让的存货/成本归属；保留红票原文并转人工核对。"
    ),
    ErrorCode.RED_INVOICE_AMOUNT_MISMATCH: (
        409, ActionType.USER_INPUT,
        "红字发票 {invoice_no} 的票面金额与原行成本/税额不一致（差异 {diff}）；请核对票面并标记待核，不要修改红票数字迎合分摊。",
        "STOP_RETRYING. 红票金额是票面真相；差异应进入待核，不得自动调整。"
    ),
    ErrorCode.INTAKE_NOT_FOUND: (
        404, ActionType.NONE,
        "资料收件不存在: ID={intake_id}",
        "STOP_RETRYING. 资料收件记录不存在，请检查收件ID是否正确。"
    ),
    ErrorCode.INTAKE_FACE_CONFLICT: (
        409, ActionType.USER_INPUT, '票号{invoice_number}已有记录，以下票面字段不一致：{fields}。请核对原件后更正。',
        'STOP_RETRYING. 保留原件及已登记数据，逐项向用户核对冲突字段，不直接覆盖或重复入账。'
    ),
    ErrorCode.INTAKE_ORIGINAL_REQUIRED: (
        422, ActionType.USER_INPUT,
        '资料收件{intake_id}没有原件，请上传原件或手动填写。',
        'STOP_RETRYING. 此收件没有可提取原件，应补充原件或手动填写，不得编造票面内容。'
    ),
    ErrorCode.INTAKE_INVALID_REFERENCE: (
        422, ActionType.USER_INPUT,
        '资料收件编号无效，请提供有效的正整数编号。',
        'STOP_RETRYING. 请从资料收件箱取得正确编号，不要猜测其他收件。'
    ),
    ErrorCode.INTAKE_UNSUPPORTED_FORMAT: (
        422, ActionType.USER_INPUT,
        '此文件格式暂不支持，请上传PDF或PNG、JPG、WEBP图片原件。',
        'STOP_RETRYING. 请提供支持格式的原件，不要只改扩展名。'
    ),
    ErrorCode.INTAKE_FACTS_STALE: (
        409, ActionType.USER_INPUT, '资料收件{intake_id}的事实已更新，请重新读取并核对，不能覆盖较新版本。',
        'STOP_RETRYING. 重新读取当前事实版本，保留已确认内容，再询问真正缺失的信息。'
    ),
    ErrorCode.INTAKE_FACTS_BUSY: (
        503, ActionType.RETRY, '数据库正在处理其他写入，本次确认未保存，请稍后重试。',
        '锁忙不代表已确认或已核定版本冲突。先重新读取该收件，只在原版本仍一致时重试，不覆盖已确认内容。'
    ),
    ErrorCode.INTAKE_FACTS_INCOMPLETE: (422, ActionType.USER_INPUT, '业务事实尚未补全：{fields}', 'STOP_RETRYING. 只询问返回的缺失事实，不得补零或猜测。'),
    ErrorCode.INTAKE_FACE_INCOMPLETE: (422, ActionType.USER_INPUT, '请先保存并核对完整票面草稿，缺失字段：{fields}', 'STOP_RETRYING. 按缺失字段回原件核对补全，字段值取原文，不要猜。'),
    ErrorCode.INTAKE_DELIVERY_PENDING: (422, ActionType.USER_INPUT, '交付或服务尚未完成，请保留草稿，实际完成后再确认入账', 'STOP_RETRYING. 尚未交付不等于已实现业务。'),
    ErrorCode.INTAKE_PURPOSE_INVALID: (422, ActionType.USER_INPUT, '业务类型、用途或发票方向不匹配，请核对后保存', 'STOP_RETRYING. 采购选材料或转售，销售选商品或服务，自用设备选固定资产。'),
    ErrorCode.INTAKE_AMOUNT_CONFLICT: (422, ActionType.USER_INPUT, '业务金额、税额或明细合计不一致，请核对原件和已确认金额', 'STOP_RETRYING. 不自动拆算或分摊金额差异。'),
    ErrorCode.INTAKE_LINE_TAX_CONFLICT: (422, ActionType.USER_INPUT, '行税额校验失败：{reason}', 'STOP_RETRYING. 核对票面逐行税额与整票税额，不按比例分摊或按税率推导。'),
    ErrorCode.INTAKE_PARTNER_INVALID: (422, ActionType.USER_SELECT, '交易方不属于当前账本或与票面交易方不一致，请核对选择', 'STOP_RETRYING. 读取当前账本真实交易方，不要猜测编号。'),
    ErrorCode.INTAKE_PRODUCT_INVALID: (422, ActionType.USER_SELECT, '请选择当前账本的产品；{reason}。库存产品用于材料或商品，不管理库存的产品用于服务', 'STOP_RETRYING. 按提示的用途与库存管理判据核对产品，不要改用途硬凑。'),
    ErrorCode.INTAKE_VAT_INVALID: (422, ActionType.USER_INPUT, '纳税人类型、发票类型或抵扣事实不支持本次处理，请核对实际情况', 'STOP_RETRYING. 不将取得专票视为已抵扣。'),
    ErrorCode.INTAKE_SETTLEMENT_INVALID: (422, ActionType.USER_INPUT, '收付款事实需要核对：{reason}', 'STOP_RETRYING. 保留已确认事实，核对收付款日期、金额及归属后重新预演。'),
    ErrorCode.INTAKE_PARAMETERS_INVALID: (422, ActionType.USER_INPUT, '业务确认参数不完整或格式有误，请按工具字段补充，不要猜测未知事实', 'STOP_RETRYING. 重新读取工具参数说明和事实版本。'),
    ErrorCode.TAX_CHECK_PARAMETERS_INVALID: (422, ActionType.USER_INPUT, '税务核对参数有误：月份请填有效的YYYY-MM，金额最多两位小数且不超过14位整数；未知金额不填，确认无金额填0，请勿添加未定义字段', 'STOP_RETRYING. 核对字段、月份与金额，不能用0猜测未知金额。'),
    ErrorCode.PERIOD_CLOSED: (409, ActionType.USER_INPUT, '期间 {period} 已月结，禁止{action}；请走调整凭证或反月结流程。', 'STOP_RETRYING. 已月结期间不能直接补录或重复结转；请改用调整凭证，或由用户确认后反月结。'),
    ErrorCode.DUPLICATE_DECLARATION: (409, ActionType.USER_INPUT, '属期 {period} 已存在{tax_type_label}申报记录，禁止重复申报；如需更正请先冲销旧申报。', 'STOP_RETRYING. 不重复申报同一属期；先核对旧申报并走冲销或更正流程。'),
    ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED: (409, ActionType.USER_CONFIRM, '属期 {period} 已存在{tax_type_label}申报记录，覆盖会替换旧申报；新旧逐项差异见 changes，用户确认后传 force=True 重新执行', 'STOP_RETRYING. 先把 data.changes 里每一项的旧值与新值报给用户，用户明确同意后再带 force=True 重提；用户未确认前不得覆盖——更正必须明确 expected_current_id、真实更正原因和来源证据；新增活动版本，旧申报原件永久保留。实际凭证变化须在开放期。'),
    ErrorCode.MONTH_END_CONFIRM_REQUIRED: (409, ActionType.USER_CONFIRM, '月结 {period} 不可逆，会生成凭证并结转损益；请用户明确确认后重传 require_confirm=False。', 'STOP_RETRYING. 月结不可逆，必须先向用户确认；不得自行确认。'),
    ErrorCode.INCOME_TAX_QUALIFICATION_PENDING: (
        409, ActionType.USER_INPUT,
        '属期 {period} 小型微利资格未确认（{missing_fields_text}未采集），所得税测算差额 {delta_l2} 元'
        '不得自动计提或冲回入账；请先在{supplement_entry}补录资格事实后重试',
        'STOP_RETRYING. 小微资格待核是硬阻断，没有确认通道，不存在任何绕过参数；'
        '测算差额只是参考值，不得当作可入账金额；先补录资格事实再重新执行。'
    ),
    ErrorCode.REVERSAL_ALREADY_DONE: (409, ActionType.USER_INPUT, '{entity_label} id={entity_id} 已红冲，重复红冲无效。', 'STOP_RETRYING. 不得重复红冲；核对原单与红冲凭证，避免重复冲减。'),
    ErrorCode.UNDO_NOT_AVAILABLE: (404, ActionType.USER_INPUT, '没有可撤销的最近操作。', 'STOP_RETRYING. 先查询最近操作；不要虚构待撤销单据。'),
    ErrorCode.INVOICE_CERTIFICATION_INVALID: (422, ActionType.USER_INPUT, '发票认证条件不满足：{details}', 'STOP_RETRYING. 只有进项专票可认证；核对发票方向、票种和状态。'),
    ErrorCode.RECEIPT_NOT_FOUND: (404, ActionType.NONE, '收款不存在: ID={receipt_id}', 'STOP_RETRYING. 收款记录不存在，请检查ID是否正确。'),
    ErrorCode.PAYMENT_NOT_FOUND: (404, ActionType.NONE, '付款不存在: ID={payment_id}', 'STOP_RETRYING. 付款记录不存在，请检查ID是否正确。'),
    ErrorCode.TAX_NOT_DECLARED: (422, ActionType.USER_INPUT, '属期 {period} 的{tax_type_label}尚未申报，不能缴款；请先完成申报', 'STOP_RETRYING. 先申报后缴款，缴款金额和科目由申报快照决定。'),
    ErrorCode.TAX_PAYMENT_AMOUNT_MISMATCH: (422, ActionType.USER_INPUT, '缴款金额必须等于申报快照应缴未缴额 {remaining} 元，收到 {amount} 元（增值税/附加税适用；所得税按实缴入账，见 #298）', 'STOP_RETRYING. 核对申报快照的应缴未缴额，不能部分缴纳或自行改金额。'),
    ErrorCode.DUPLICATE_TAX_PAYMENT: (409, ActionType.USER_INPUT, '属期 {period} 的{tax_type_label}已存在归属缴款 {paid} 元，不能重复缴款', 'STOP_RETRYING. 核对已有缴款和红冲记录，不重复缴款。'),
    ErrorCode.VAT_TRANSFER_OUT_MISSING: (409, ActionType.USER_INPUT, '属期 {period} 缺少转出未交增值税凭证，一般纳税人缴款前必须先完成增值税申报', 'STOP_RETRYING. 先完成增值税申报并生成转出未交增值税凭证，再缴款。'),
    ErrorCode.TAX_DECLARATION_SPLIT_MISMATCH: (422, ActionType.USER_INPUT, '附加税申报快照分项合计与合计数 {declared} 不一致，请重新申报', 'STOP_RETRYING. 核对附加税三个分项与合计，不强行缴款。'),
    ErrorCode.TAX_PAYMENT_ZERO: (422, ActionType.USER_INPUT, '属期 {period} 的{tax_type_label}应缴额为 0，无需缴款', 'STOP_RETRYING. 应缴额为 0 不需要缴款，核对申报快照。'),
    ErrorCode.TAX_PAYMENT_UNSUPPORTED: (422, ActionType.USER_INPUT, '当前税种不支持缴款：{tax_type_label}', 'STOP_RETRYING. 核对税种；个人所得税代扣仍通过工资付款处理。'),
    ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_FOUND: (404, ActionType.NONE, '缴款登记不存在: ID={registration_id}', 'STOP_RETRYING. 缴款登记按账本隔离，先在登记列表确认 ID；不跨账本订正，不虚构登记。'),
    ErrorCode.TAX_PAYMENT_REGISTRATION_NOT_VERIFIED: (422, ActionType.USER_INPUT, '缴款登记 #{registration_id} 还有待核字段（{fields}），核实后才能转正式缴款', 'STOP_RETRYING. 先用核实订正接口把缺证字段补齐，unverified_fields 清空后再转正；不得跳过核实直接入账。'),
    ErrorCode.TAX_PAYMENT_REGISTRATION_CONVERT_MISMATCH: (422, ActionType.USER_INPUT, '缴款登记 #{registration_id} 实缴 {amount} 元与属期申报快照应缴未缴额 {remaining} 元不一致，拒绝转正（增值税/附加税适用）；所得税按实缴入账（#298），差额在缴款差异视图保留展示，不自动补税、退税或抵下期', 'STOP_RETRYING. 等额不平的登记行保持已登记状态走差异展示，不得改金额强行转正。'),
    ErrorCode.TAX_PAYMENT_REGISTRATION_DATE_RELATION_PENDING: (422, ActionType.USER_INPUT, '缴款登记 #{registration_id} 的税务查询缴款日 {tax_office_query_date} 与个人付款日 {personal_payment_date} 不同，日期关系待核；请先人工确认两个日期各自真实，通过核实订正填写日期关系确认说明后再转正式缴款', 'STOP_RETRYING. 双日期不同是事实差异，字段齐全不代表关系已核实；不得改日期对齐或跳过确认，先经核实订正填写 date_relation_note 再转正。'),
    ErrorCode.VAT_POLICY_REF_DATE_REQUIRED: (422, ActionType.USER_INPUT, '查询增值税政策必须显式指定所属期参考日 ref_date（YYYY-MM-DD）；政策按所属期分档，系统不用当前日期猜测历史属期的政策', 'STOP_RETRYING. 先向用户确认要查的所属期，在 URI 上带 ref_date=YYYY-MM-DD 重新读取；不得用当前日期的政策解释历史申报口径。'),
    ErrorCode.VAT_POLICY_PERIOD_UNSUPPORTED: (422, ActionType.USER_INPUT, '小规模纳税人 {ref_date} 所属期早于 2023-01-01：系统未自动支持 2022 年及以前口径，请按所属期政策人工确认后再处理。', 'STOP_RETRYING. 不自动回填 2022 及以前；请人工确认所属期政策。'),
    ErrorCode.VAT_POLICY_EXPIRED: (422, ActionType.CONTACT_ADMIN, '政策 {fact_name} 已于 {effective_to} 到期，当前日期 {ref_date} 超出有效期。请更新政策事实或确认是否延续。', 'STOP_RETRYING. 不沿用过期政策；请联系维护者更新政策事实。'),
    ErrorCode.VAT_INVOICE_RATE_UNSUPPORTED: (422, ActionType.USER_INPUT, '小规模纳税人{invoice_type_label} {invoice_no} 税率 {rate} 不在系统自动支持范围（{allowed}）；{hint}，其他税率请按所属期政策人工确认。', 'STOP_RETRYING. 核对发票类型和税率；3% 放弃减税应开专票，其他税率人工确认。'),
    ErrorCode.VAT_PERIOD_TYPE_MISMATCH: (422, ActionType.USER_INPUT, '属期 {period} 的身份与申报节奏不匹配；小规模须按已核定的月（YYYY-MM）或季（YYYY-Qn）申报，一般纳税人按月（YYYY-MM）。', 'STOP_RETRYING. 按所属期身份选择季度或月度期间，不猜测。'),
    ErrorCode.VAT_SALES_SPLIT_MISMATCH: (422, ActionType.USER_INPUT, '小规模销售额拆分合计 {split_total} 与总销售额 {total} 不一致，请检查普票/专票汇总是否漏传。', 'STOP_RETRYING. 核对普票/专票拆分合计。'),
    ErrorCode.TAXPAYER_HISTORY_INCOMPLETE: (409, ActionType.USER_INPUT, '账本 {account_id} 在 {period} 之前缺少初始纳税人身份记录，无法确定当期类型；请先补录身份历史', 'STOP_RETRYING. 不允许用当前身份猜测历史期间；先补录初始身份，再重新核对。'),
    ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED: (409, ActionType.USER_INPUT, '账本 {account_id} 在 {ref_date} 的纳税人身份无法确定（{reason_label}）；请通过记账助手补录身份记录，或在身份记录维护接口确认后再试', 'STOP_RETRYING. 不允许用当前身份猜测业务日期身份；先补录或确认身份记录，再重新核对。'),
    ErrorCode.REPORT_TEMPLATE_REQUIRED: (422, ActionType.USER_INPUT, '请在软件中选择税务局.xls模板并先做模板预检，不再从固定桌面目录取模板', 'STOP_RETRYING. 请选择模板并先预检。'),
    ErrorCode.REPORT_VERSION_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本没有此报表版本', 'STOP_RETRYING. 核对当前账本和版本编号，不能跨账本读取。'),
    ErrorCode.REPORT_VERSION_INPUT_INVALID: (422, ActionType.USER_INPUT, '报表版本参数有误，请填写明确期间、非空口径说明或有效版本编号，不添加未定义字段', 'STOP_RETRYING. 核对工具字段，不猜口径或覆盖当前账本。'),
    ErrorCode.REPORT_VERSION_STALE: (409, ActionType.USER_INPUT, '查看后报表已变化，本次未保存版本。请重新查询并核对金额及口径后保存', 'STOP_RETRYING. 重新读取报表并与用户核对，不能直接替换旧指纹重试。'),
    ErrorCode.REPORT_EVIDENCE_INVALID: (422, ActionType.USER_INPUT, '报表资料需要核对：{reason}', 'STOP_RETRYING. 核对原件、主体、所属期和单位，不从文件名或候选推定结果。'),
    ErrorCode.REPORT_EVIDENCE_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本及版本没有此资料', 'STOP_RETRYING. 核对资料所属版本，禁止跨账本引用。'),
    ErrorCode.REPORT_EVIDENCE_STALE: (409, ActionType.USER_INPUT, '资料核对版本已经变化，请重读后核对再保存', 'STOP_RETRYING. 不覆盖其他人的核对，不直接替换版本号重试。'),
    ErrorCode.REPORT_EVIDENCE_CONFLICT: (409, ActionType.USER_INPUT, '资料或凭证发生并发冲突，请刷新后核对；同一凭证应更正原资料，避免重复登记', 'STOP_RETRYING. 重新读取原件和核对记录，不直接覆盖或重复提交。'),
    ErrorCode.REPORT_SELECTION_INVALID: (422, ActionType.USER_INPUT, '报表类型请选择月报、季报或年报，日期请填有效的YYYY-MM-DD；请勿添加未定义参数', 'STOP_RETRYING. 核对report_type及date，不替换当前账本。'),
    ErrorCode.REPORT_TEMPLATE_INVALID: (422, ActionType.USER_INPUT, '税务模板无法使用：{reason}', 'STOP_RETRYING. 请核对模板表名、行次、列标题、单位和独立表头。'),
    ErrorCode.REPORT_PREVIEW_STALE: (409, ActionType.USER_INPUT, '报表或模板已经变化，请重新预检后导出', 'STOP_RETRYING. 重新读取报表并预检，不沿用旧指纹。'),
    ErrorCode.REPORT_NOT_READY: (422, ActionType.USER_INPUT, '报表仍有未处理警告、待确认分类或不平衡问题，请先处理预检明细和警告决定', 'STOP_RETRYING. 核对issues与blockers中的正式业务依据，不改费用凑平。'),
    ErrorCode.REPORT_EXPORT_VERIFICATION_FAILED: (500, ActionType.CONTACT_ADMIN, '导出文件回读校验未通过，本次未交付文件，请核对模板或联系维护者', 'STOP_RETRYING. 保留模板和预检结果排查，不声称导出成功。'),
    ErrorCode.REPORT_CONTRACT_INVALID: (422, ActionType.USER_INPUT, '报表契约参数有误：{details}', 'STOP_RETRYING. 核对来源、分类、金额单位或对象归属，不自由发挥。'),
    ErrorCode.REPORT_WARNING_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本没有此报表警告', 'STOP_RETRYING. 核对账本和警告编号，禁止跨账本引用。'),
    ErrorCode.REPORT_BASELINE_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本没有此基准决定', 'STOP_RETRYING. 核对账本和基准编号，禁止跨账本引用。'),
    ErrorCode.REPORT_EXPLANATION_NOT_FOUND: (404, ActionType.USER_INPUT, '当前账本没有此说明草稿', 'STOP_RETRYING. 核对账本和草稿编号，禁止跨账本引用。'),
    ErrorCode.REPORT_TRACE_INVALID: (422, ActionType.USER_INPUT, '数字下钻参数有误：{details}', 'STOP_RETRYING. 核对报表、行次和列，不猜行次或跨版本取值。'),
    ErrorCode.KNOWLEDGE_RULE_NOT_FOUND: (
        404, ActionType.USER_INPUT, '知识规则不存在: {rule_id}',
        'STOP_RETRYING. 核对 rule_id；缺失规则应显示“规则待补充”，不得编造规则正文。'
    ),
    ErrorCode.KNOWLEDGE_RULE_INVALID: (
        422, ActionType.USER_INPUT, '知识规则参数有误：{details}',
        'STOP_RETRYING. 核对报表类型、行次、科目、税种和业务场景，不添加未定义过滤条件。'
    ),
    ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT: (
        409, ActionType.USER_INPUT, '规则来源不一致：{details}。请先核对来源，不默认选择一个。',
        'STOP_RETRYING. 展示来源差异并等待人工确认；不得自行选择其中一条规则。'
    ),
    ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT: (
        409, ActionType.USER_INPUT, '规则版本冲突：{details}。请先核对生效期，不默认选择一个版本。',
        'STOP_RETRYING. 展示冲突版本与生效期，等待人工确认；不得自行选择。'
    ),
    ErrorCode.INTAKE_CONFIRMATION_REQUIRED: (422, ActionType.USER_INPUT, '此资料已进入业务事实确认，请先预演并核对，再从业务确认入口执行入账', 'STOP_RETRYING. 使用本资料当前预演标识，不得绕过确认。'),
    ErrorCode.INTAKE_CLASSIFICATION_CONFLICT: (422, ActionType.USER_INPUT, '产品已有其他存货分类的采购记录，请先核对或重分类，不能混作材料与转售商品', 'STOP_RETRYING. 保留草稿，禁止冲减错误存货科目。'),
    ErrorCode.SOURCE_PAYABLE_NOT_FOUND: (422, ActionType.USER_INPUT, '找不到当前账本原业务的应付凭证，不能清偿应付款，请核对原业务编号', 'STOP_RETRYING. 核对原业务及凭证，不得创建无来源的应付冲抵。'),
    ErrorCode.INTAKE_PREVIEW_STALE: (
        409, ActionType.USER_INPUT, '预演已失效或尚未完成，请重新预演并核对后执行',
        'STOP_RETRYING. 重新读取事实并预演，核对新的预演后再使用返回的确认标识执行。'
    ),
    ErrorCode.INTAKE_BUSINESS_LOCKED: (
        422, ActionType.USER_INPUT, '资料收件{intake_id}已关联或入账，请使用正式更正流程。',
        'STOP_RETRYING. 不得覆盖或重复创建正式记录，应先读取现有业务及凭证。'
    ),
    ErrorCode.INTAKE_NOTE_REASON_REQUIRED: (
        422, ActionType.USER_INPUT, '更正资料收件{intake_id}的备注必须填写更正原因。',
        'STOP_RETRYING. 先向用户询问真实更正原因，不得编造或留空。'
    ),

    # 财务
    ErrorCode.BALANCE_ALREADY_EXISTS: (
        409, ActionType.USER_INPUT,
        "该日期已存在期初余额: {date}",
        "STOP_RETRYING. 该日期已有期初余额，请向用户确认是覆盖还是选择其他日期。"
    ),
    ErrorCode.BALANCE_SHEET_UNBALANCED: (
        422, ActionType.USER_CONFIRM,
        "资产负债表不平衡: 资产={assets}, 负债+权益={liabilities}",
        "STOP_RETRYING. 资产负债表不平衡，请向用户确认是否强制保存，或检查数据是否有误。"
    ),
    ErrorCode.OPENING_BALANCE_HAS_POSTED_MOVES: (
        409, ActionType.NONE,
        "期初余额已锁定：账套存在 {move_count} 张已过账凭证，禁止{action}期初余额",
        "STOP_RETRYING. 期初是全部期间的挂账基准，已有业务凭证时改动会让新旧两套口径叠加。"
        "更正走 POST /api/opening-balances 新建期初，且必须先取得用户明确确认。"
    ),
    ErrorCode.OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED: (
        409, ActionType.USER_CONFIRM,
        "新建期初 {date} 会冲红旧期初 #{previous_id}（{previous_date}）并按新数字重建："
        "旧期初凭证与库存流水将被冲红，原记录保留为历史；请先预演、取得明确确认后重传完整预演依据及 force=True",
        "STOP_RETRYING. 冲红旧期初并重建不可自行确认，必须先向用户说明重建影响并取得明确同意。"
    ),
    ErrorCode.OPENING_BALANCE_LATE_CONFIRM_REQUIRED: (
        409, ActionType.USER_CONFIRM,
        "账套已有 {move_count} 张已过账业务凭证，此时新建期初 {date} 会晚于业务发生，"
        "报表期初与已入账凭证重复计入；请用户明确确认后重传 force=True",
        "STOP_RETRYING. 期初晚于业务会造成重复计入，不可自行确认；先向用户核对建账套顺序。"
    ),
    ErrorCode.OPENING_BALANCE_PREVIEW_STALE: (
        409, ActionType.USER_INPUT,
        "期初更正的原件或目标已变化，或缺少实际预演依据；本次未改账。请刷新后重做更正预演。",
        "STOP_RETRYING. 重新读取同一账套的活动期初、原凭证与分户及本次完整目标；"
        "重新预演并由用户核对确认。不能替换指纹自动重试或仅传 force=True。"
    ),
    ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED: (
        409, ActionType.NONE,
        "旧期初 #{previous_id}（{previous_date}）已影响后续业务，不能自动替换：{impact_summary}。"
        "本次未改动库存、资金和凭证；请先处理相关业务或走期初更正流程",
        "STOP_RETRYING. 旧期初已影响后续业务，不得用 force 覆盖；先向用户展示影响范围，"
        "按原单处理后再重建或走期初更正流程。"
    ),
    ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED: (
        409, ActionType.NONE,
        "期初重建核对未通过：{details}。本次未改动库存、资金和凭证",
        "STOP_RETRYING. 重建前后核对不一致，不得跳过；先核对总账、逐户银行与逐商品库存差异。"
    ),
    ErrorCode.INCOME_STATEMENT_INVALID: (
        422, ActionType.USER_CONFIRM,
        "利润表校验失败：快照利润总额 {report_profit} ≠ 总账独立直查利润总额 {ledger_independent_profit}，"
        "差异 {diff}（期间 {period}）；请检查该期间是否存在未过账（草稿）凭证，再核对两路取数口径",
        "STOP_RETRYING. 快照与总账独立直查两条路径的利润总额不一致，差异本身就是对账证据："
        "先检查该期间是否有未过账（草稿）凭证，再核对两路取数口径；不得删除该校验或凑平。"
    ),
    ErrorCode.CASH_FLOW_STATEMENT_INVALID: (
        422, ActionType.USER_CONFIRM,
        "现金流量表公式错误: {message}",
        "STOP_RETRYING. 现金流量表数据不一致，请检查各项金额计算是否正确。"
    ),
    ErrorCode.JOURNAL_MOVE_NOT_FOUND: (
        404, ActionType.NONE,
        "凭证不存在: move_id={move_id}",
        "STOP_RETRYING. 凭证不存在，请检查凭证ID是否正确，或先确认该账本已建总账。"
    ),

    # 商品
    ErrorCode.PRODUCT_NOT_FOUND: (
        404, ActionType.NONE,
        "商品不存在: ID={product_id}",
        "STOP_RETRYING. 商品不存在，请检查商品ID或名称是否正确，或向用户确认要使用哪个商品。"
    ),
    ErrorCode.PRODUCT_HAS_TRANSACTIONS: (
        409, ActionType.USER_CONFIRM,
        ContextMessage("该商品存在 {purchase_count} 条采购记录和 {sale_count} 条销售记录，无法删除", (
            ('product_history_references', '该商品存在库存流水、发票、退货、暂估或凭证等历史业务引用，无法删除'),
            ('product_inventory_unverified', '该商品仍有库存、库存价值或未核实的库存归属，无法删除'),
        )),
        "STOP_RETRYING. 商品有业务记录，无法删除。请向用户说明情况，询问是否停用而非删除。"
    ),
    ErrorCode.PRODUCT_SKU_DUPLICATE: (
        409, ActionType.USER_INPUT,
        "商品编码「{sku}」在当前账本已被商品「{name}」(ID={product_id}) 使用，请换一个编码",
        "STOP_RETRYING. 商品编码在账本内必须唯一；改用未被占用的编码，或更新已有商品。"
    ),

    # 账本
    ErrorCode.ACCOUNT_HAS_BUSINESS_DATA: (
        409, ActionType.USER_CONFIRM,
        "账本存在 {count} 条{label}，不能永久注销",
        "STOP_RETRYING. 保留原业务、原件和凭证。若不再使用，请选择仍可查询的封存，不要清除记录来注销。"
    ),
    ErrorCode.LEDGER_READ_ONLY: (
        409, ActionType.USER_SELECT,
        "此账套已停用或封存，只能查看，不能新增或变更记录。",
        "STOP_RETRYING. 保留历史记录，请先核对原账套。不得自动改写另一账套。"
    ),
    ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED: (
        409, ActionType.USER_CONFIRM,
        "这套账的旧总账归属尚未核实，不能生成报表或继续入账。请先核对旧库与原凭证。",
        "STOP_RETRYING. 不得按账本名称、账套代码或编号猜测总账归属，不要重建或重复入账。"
    ),
    ErrorCode.LEDGER_NOT_INITIALIZED: (
        409, ActionType.USER_INPUT,
        "账套「{account_name}」(ID={account_id}) 还没有建立账本，无法生成财务报表；请先初始化账本再试",
        "STOP_RETRYING. 该账套尚未初始化总账，读不出报表数值；先引导用户初始化账本或选择已有账套，"
        "不要返回全 0 报表，也不要代为补建账本。"
    ),

    # 小微资格期间事实
    ErrorCode.QUALIFICATION_FACT_NOT_FOUND: (
        404, ActionType.USER_INPUT,
        "资格事实行不存在: ID={fact_id}",
        "STOP_RETRYING. 资格事实行可能已被删除，请刷新列表后再操作。"
    ),
    ErrorCode.QUALIFICATION_FACT_DUPLICATE: (
        409, ActionType.USER_INPUT,
        "同一口径同一所属期的资格事实行已存在：{details}",
        "STOP_RETRYING. 同口径同所属期只允许一行；请修改既有行或先删除再录入，不静默覆盖。"
    ),
    ErrorCode.QUALIFICATION_FACT_INPUT_INVALID: (
        422, ActionType.USER_INPUT,
        "资格事实录入不完整或口径不一致：{details}",
        "STOP_RETRYING. 按字段提示补齐：年度必填，季度预缴口径必须带季度(1-4)，年度汇算口径不带季度。"
    ),
    ErrorCode.QUALIFICATION_ASSET_INPUT_INVALID: (
        422, ActionType.USER_INPUT,
        "资产总额必须值与单位成对显式传入（元/万元）：{details}",
        "STOP_RETRYING. 不猜测金额单位；请核对原表表述后把数值和单位一并传入，系统按单位换算成元落库。"
    ),

    # 合作伙伴
    ErrorCode.SUPPLIER_HAS_ORDERS: (
        409, ActionType.USER_CONFIRM,
        "该供应商存在 {order_count} 条采购记录，无法删除",
        "STOP_RETRYING. 供应商有采购记录，无法删除。请向用户说明情况，询问是否停用而非删除。"
    ),
    ErrorCode.SUPPLIER_NOT_FOUND: (
        404, ActionType.NONE,
        "供应商不存在: ID={supplier_id}",
        "STOP_RETRYING. 供应商不存在，请检查供应商ID或名称是否正确。"
    ),
    ErrorCode.PARTNER_TAX_ID_DUPLICATE: (
        409, ActionType.USER_INPUT,
        "{label}税号「{tax_id}」在当前账本已被「{name}」(ID={partner_id}) 使用，请核对后再录入",
        "STOP_RETRYING. 税号填了就必须同账本唯一；核对是否重复建档，或改用已有档案。"
    ),
    ErrorCode.PARTNER_NAME_SUSPECTED_DUPLICATE: (
        409, ActionType.USER_CONFIRM,
        "{label}名称「{name}」已存在（ID={partner_id}）——疑似重复，确认继续创建吗？",
        "STOP_RETRYING. 名称允许重名，但必须由用户确认；确认后带 confirm_duplicate_name=true 重新提交。"
    ),
    ErrorCode.CUSTOMER_HAS_ORDERS: (
        409, ActionType.USER_CONFIRM,
        "该客户存在 {order_count} 条销售记录，无法删除",
        "STOP_RETRYING. 客户有销售记录，无法删除。请向用户说明情况，询问是否停用而非删除。"
    ),
    ErrorCode.CUSTOMER_NOT_FOUND: (
        404, ActionType.NONE,
        "客户不存在: ID={customer_id}",
        "STOP_RETRYING. 客户不存在，请检查客户ID或名称是否正确。"
    ),

    # 现金流
    ErrorCode.CASH_FLOW_NOT_FOUND: (
        404, ActionType.NONE,
        "现金流水不存在: ID={transaction_id}",
        "STOP_RETRYING. 现金流水记录不存在，请检查ID是否正确。"
    ),

    # 费用
    ErrorCode.EXPENSE_NOT_FOUND: (
        404, ActionType.NONE,
        "费用不存在: ID={expense_id}",
        "STOP_RETRYING. 费用记录不存在，请检查ID是否正确。"
    ),
    ErrorCode.EXPENSE_DUPLICATE_SUSPECTED: (
        409, ActionType.USER_CONFIRM,
        "检测到 {window_seconds} 秒内已有一条内容完全相同的费用（ID={expense_id}，{category} {amount}），疑似重复提交；"
        "如确认是另一笔费用，请带 confirm_duplicate_expense_id={expense_id} 重试",
        "STOP_RETRYING. 请向用户确认是否确需再记一笔；如果是重试，请复用原 request_id；"
        "确认是另一笔时带 confirm_duplicate_expense_id 重试。"
    ),
    ErrorCode.EXPENSE_PLAN_REQUEST_ID_CONFLICT: (
        409, ActionType.USER_INPUT,
        "请求号「{request_id}」已用于另一份周期费用计划（计划 ID={plan_id}）；"
        "两次提交的请求体字节不同，不能复用同一请求号。重试请逐字节复用第一次的"
        "请求体，新建计划请换一个请求号",
        "STOP_RETRYING. 同一请求号只能重放逐字节相同的请求体；空格、小数位、"
        "字段顺序任一变化都算不同载荷。不要按类别或金额去重，也不要改动请求体"
        "复用原请求号。重试沿用原请求体，新建计划另发新请求号。"
    ),
    ErrorCode.BANK_TRANSACTION_DUPLICATE: (
        409, ActionType.USER_CONFIRM,
        "银行流水号「{reference_no}」在该银行账户已有未冲红记录（ID={transaction_id}）",
        "STOP_RETRYING. 同一流水号未冲红前不能重录；如确需重录，请先冲红原流水再登记。"
    ),
    ErrorCode.EXPENSE_CATEGORY_INVALID: (
        422, ActionType.USER_SELECT,
        "费用类别“{category}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 费用类别只能取系统登记的类别之一，不要自造；类别决定费用在利润表的归集，录错需作废重录。"
    ),
    ErrorCode.EXPENSE_FUNCTIONAL_CATEGORY_INVALID: (
        422, ActionType.USER_SELECT,
        "费用功能分类“{functional_category}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 费用功能分类只能取 4 个合法值之一，请按费用用途选择，不要自造分类。"
        "“营业成本”由存货结转产生、“所得税费用”由申报流程产生，都不作为费用功能分类录入。"
    ),

    # 固定资产
    ErrorCode.FIXED_ASSET_NOT_FOUND: (
        404, ActionType.NONE,
        "固定资产不存在: ID={asset_id}",
        "STOP_RETRYING. 固定资产不存在，请检查资产ID是否正确。"
    ),
    ErrorCode.ASSET_CATEGORY_INVALID: (
        422, ActionType.USER_SELECT,
        "{asset_kind_label}类别“{category}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 资产类别只能取系统登记的类别之一，不要自造；清单经 /api/enums 下发，"
        "界面向用户追问真实类别后再提交。"
    ),

    # 银行账户
    ErrorCode.BANK_ACCOUNT_NOT_FOUND: (
        404, ActionType.NONE,
        "银行账户不存在: ID={bank_account_id}",
        "STOP_RETRYING. 银行账户不存在，请检查账户ID是否正确。"
    ),
    ErrorCode.PAYMENT_BANK_FIELD_MISSING: (
        422, ActionType.USER_INPUT,
        "本次未新增付款：{field_label}缺少取值。请核对实际扣款的公司银行账户后重试；"
        "若确为现金支付，请核对原凭据后手工登记。",
        "STOP_RETRYING. 不得按首户、唯一账户或推算值顶替缺失的出款账户；"
        "向用户核对实际扣款凭据后重新提交。"
    ),
    ErrorCode.PAYMENT_BANK_NOT_IN_BOOK: (
        404, ActionType.USER_INPUT,
        "本次未新增付款：指定银行账户不属于当前账本或已不存在（ID={bank_account_id}）。"
        "请核对原扣款凭据与当前账本的实际账户。",
        "STOP_RETRYING. 不得换到默认银行或跨账本引用账户；核对凭据后重新提交。"
    ),
    ErrorCode.BANK_TRANSACTION_NOT_FOUND: (
        404, ActionType.NONE,
        "银行流水不存在: ID={bank_transaction_id}",
        "STOP_RETRYING. 银行流水不存在或不属于本账套，请核对流水ID，不要跨账本引用。"
    ),
    ErrorCode.BANK_TRANSACTION_NOT_OUTFLOW: (
        409, ActionType.USER_SELECT,
        "银行流水 #{bank_transaction_id} 不是支出方向，偿还凭证只能关联支出流水",
        "STOP_RETRYING. 偿还个人垫付是资金流出，只能关联支出（transaction_type=outflow）流水；"
        "请改选支出流水，不要改写流水方向或另录一笔支出。"
    ),
    ErrorCode.BANK_TRANSACTION_REVERSED: (
        409, ActionType.NONE,
        "银行流水 #{bank_transaction_id} 已冲红，不可生成凭证",
        "STOP_RETRYING. 该流水已冲红，资金事实已撤销；请核对实际付款流水后重新关联或确认。"
    ),
    ErrorCode.BANK_TRANSACTION_ALREADY_LINKED: (
        409, ActionType.NONE,
        "银行流水 #{bank_transaction_id} 已关联业务单据，不可重复生成凭证",
        "STOP_RETRYING. 该流水已有业务来源，再生成凭证会重复记账；请先核对原单据，不要重复关联或确认。"
    ),
    ErrorCode.BANK_TRANSACTION_DIRECTION_MISMATCH: (
        409, ActionType.NONE,
        "银行流水 #{bank_transaction_id} 是{actual_direction_label}方向，「{kind_label}」只能确认{expected_direction_label}的流水，请改选与流水方向一致的业务性质",
        "STOP_RETRYING. 利息收入只能确认流入（inflow）流水，手续费只能确认流出（outflow）流水；"
        "请按流水真实方向改选 entry_type，不要为抵差倒选性质。"
    ),
    ErrorCode.BANK_ENTRY_KIND_INVALID: (
        422, ActionType.USER_SELECT,
        "银行流水性质“{entry_type}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 银行流水性质只能取 interest_income（利息收入，确认流入流水）"
        "或 bank_fee（手续费，确认流出流水）之一，不要自造性质。"
    ),

    # 个人流水与个人垫付
    ErrorCode.PERSONAL_CATEGORY_INVALID: (
        422, ActionType.USER_SELECT,
        "个人流水类别“{category}”不合法，“{type_label}”的合法值：{valid_values_text}",
        "STOP_RETRYING. 个人流水类别按收支方向二选一：收入用收入类别清单，支出用支出类别清单，不要混用或自造。"
    ),
    ErrorCode.PERSONAL_ADVANCE_DEBIT_ACCOUNT_INVALID: (
        422, ActionType.USER_SELECT,
        "垫付借方科目“{debit_account_code}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 个人垫付只能挂到已登记的借方科目；6711 专用于税收滞纳金且必须显式业务性质，其他营业外支出用 6701。"
    ),
    ErrorCode.REPAYMENT_ALREADY_REVERSED: (
        409, ActionType.NONE,
        "偿还记录 #{repayment_id} 已冲红，不可重复操作",
        "STOP_RETRYING. 该偿还记录已冲红。"
    ),
    ErrorCode.ALLOCATION_EXCEEDS_REPAYMENT: (
        422, ActionType.NONE,
        "分配合计 {allocated_total} 超过偿还 #{repayment_id} 的可分配余额 {unallocated}"
        "（偿还金额 {amount}，已分配 {already_allocated}）",
        "STOP_RETRYING. 分配合计不得超过偿还金额的剩余可分配额；"
        "请核对已分配明细后调低各行金额或减少分配行。"
    ),
    ErrorCode.ALLOCATION_EXCEEDS_ADVANCE_BALANCE: (
        422, ActionType.NONE,
        "分配 {amount} 超过垫付单 {advance_no} 的未还余额 {remaining}"
        "（垫付总额 {advance_amount}，已还 {paid_amount}）",
        "STOP_RETRYING. 单张垫付单的累计分配不得超过其未还余额；"
        "请调低该行金额或改分到其他垫付单。"
    ),
    ErrorCode.ALLOCATION_DUPLICATE: (
        409, ActionType.NONE,
        ContextMessage("同一偿还对同一垫付单只允许一条活跃分配明细，不可重复分配", (
            ("within_request", "本次偿还 #{repayment_id} 请求重复填写垫付单 {advance_no}，请合并为一行后提交"),
            ("active_existing", "偿还 #{repayment_id} 已有分配到垫付单 {advance_no} 的活跃明细，不可重复分配"),
        )),
        "STOP_RETRYING. 同一偿还对同一垫付单只允许一条活跃分配明细；"
        "如需调整金额请先撤销原分配再重新分配。"
    ),
    ErrorCode.ALLOCATION_ALREADY_REVERSED: (
        409, ActionType.NONE,
        "分配明细 #{allocation_id} 已回滚，不可重复操作",
        "STOP_RETRYING. 该分配明细已回滚，归属已撤回。"
    ),

    # 项目成本归集（ADR-0007）
    ErrorCode.PROJECT_NOT_FOUND: (
        404, ActionType.NONE,
        "项目不存在: project_id={project_id}",
        "STOP_RETRYING. 项目不存在，请先核对项目主档 ID，不要跨账本引用或自建项目。"
    ),
    ErrorCode.PROJECT_NAME_DUPLICATE: (
        409, ActionType.NONE,
        "项目名称冲突：本账套已存在项目“{project_name}”（ID={existing_project_id}，"
        "状态={existing_status}），请改用其他名称或直接使用该项目；系统不会自动改名或加后缀",
        "STOP_RETRYING. 同账套项目名唯一（uix_project_account_name），不得静默改名、加后缀"
        "或覆盖已有项目；请与用户确认改用哪个名称。"
    ),
    ErrorCode.PROJECT_CLOSED_FOR_ISSUE: (
        409, ActionType.NONE,
        "项目“{project_name}”状态为 {status}，已关闭的项目不能再挂成本归集行",
        "STOP_RETRYING. 项目已关闭（完工结转或废弃），不能再挂成本；如需继续归集请先与用户确认是否重开项目。"
    ),
    ErrorCode.PROJECT_COST_SOURCE_FORBIDDEN: (
        409, ActionType.USER_INPUT,
        "来源单据 {source_label} 已走费用/销售结转线，禁止再被项目归集引用（防双重计成本）",
        "STOP_RETRYING. 同一笔支出或同一批货物只能走一条线：销售出库的成本已由销售结转进 6401，费用单据已进期间费用；"
        "要归集到项目请先冲红原单据，不要重复挂归集行。"
    ),
    ErrorCode.PROJECT_COST_SOURCE_COLLECTED: (
        409, ActionType.NONE,
        "来源单据 {source_label} 已挂在项目“{project_name}”的归集行 #{entry_id}，重复提交沿用原记录",
        "STOP_RETRYING. 归集行已存在，未重复过账、未重复出库；如需更正请先冲红原凭证（保留审计轨迹），不要改写已入账金额。"
    ),
    ErrorCode.PROJECT_COST_CHANNEL_INVALID: (
        422, ActionType.USER_SELECT,
        "外包/人工归集行缺少贷方付款通道或通道不合法（收到 {credit_account_code}），合法值：{valid_values_text}",
        "STOP_RETRYING. 归集行必须显式给出贷方通道：挂应付、银行现结、现金现结或计提工资四选一；个人垫付请走垫付单入口（借方 4001），不要猜默认值。"
    ),
    ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID: (
        422, ActionType.USER_SELECT,
        "人工归集行必须显式判定用工性质，且用工性质与贷方通道要一致（收到 {labor_engagement} / {credit_account_code}），合法值：{valid_values_text}",
        "STOP_RETRYING. 一次性劳务与长期雇佣是业务事实：一次性劳务走劳务费通道（可代扣 222108），长期雇佣走计提工资；"
        "判定依据要随人工事实记录（business-facts），系统不猜也不给默认值。"
    ),
    ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID: (
        422, ActionType.USER_INPUT,
        "代扣个人所得税 {withholding_tax_amount} 与归集金额 {amount} 不匹配，或计提工资通道不允许代扣",
        "STOP_RETRYING. 代扣额由用户按主管税务机关口径给出（0 ≤ 代扣额 < 归集金额）；长期雇佣的工资个税在发放环节代扣，计提凭证不带 222108。"
    ),
    ErrorCode.PROJECT_LABOR_PENDING_REQUIRES_ADVANCE: (
        422, ActionType.USER_INPUT,
        "用工性质待核的人工行只允许关联已有个人垫付单（{field_label}）：待核期间不新开付款、不代扣个税，确认性质后再走正式通道",
        "STOP_RETRYING. 待核不是付款通道：贷方科目与个税处理取决于用工性质，不能先付再猜；只传 personal_advance_id 沿用垫付凭证，确认后再处理。"
    ),
    ErrorCode.PROJECT_LABOR_ENGAGEMENT_PENDING: (
        422, ActionType.USER_INPUT,
        "项目「{project_name}」的归集行 {entry_ids} 用工性质待核，确认后才能结转；请先走确认入口填写最终用工性质与判定依据",
        "STOP_RETRYING. 用工性质未确认的人工行不得结转进主营业务成本；先调用 confirm-labor 确认正式性质，不得跳过确认或改事实值强行结转。"
    ),
    ErrorCode.PROJECT_LABOR_CONFIRM_INVALID: (
        422, ActionType.USER_INPUT,
        "用工性质确认被拒绝：{details}",
        "STOP_RETRYING. 确认目标只能是一次性劳务或长期雇佣且必须写明判定依据；只有待核行可确认，已确认性质改判走业务事实更正入口。"
    ),
    ErrorCode.PROJECT_COST_ENTRY_NOT_FOUND: (
        404, ActionType.NONE,
        "项目成本归集行不存在: ID={entry_id}",
        "STOP_RETRYING. 归集行按账本隔离，先在项目台账确认 ID；不跨账本操作，不虚构归集行。"
    ),
    ErrorCode.PROJECT_ISSUE_PRODUCT_INVALID: (
        422, ActionType.USER_INPUT,
        "项目领用的商品“{product_name}”不参与库存核算（{reason_label}），不能走领用出库",
        "STOP_RETRYING. 硬件领用必须有数量账与移动加权成本；服务类/非追踪商品请直接挂外包或人工归集行，不要伪造出库。"
    ),
    ErrorCode.PROJECT_COST_SOURCE_HAS_DEDICATED_ENTRY: (
        422, ActionType.USER_INPUT,
        "归集行不能用 source_type={source_type} 引用这张单：它自己已经过完成本凭证，"
        "同一笔支出不能再挂一遍；请改走专用入口 {entry_hint}",
        "STOP_RETRYING. 通用通道（channel + source_type）不跑垫付/领用的专用校验，"
        "会另建一张 借 4001 生产成本的凭证，把同一笔支出计两遍；请按消息给出的专用入口重新提交，"
        "引用个人垫付单时改传 personal_advance_id 并且不要传 channel。"
    ),
    ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID: (
        422, ActionType.USER_INPUT,
        "无票硬件归集行只能关联已有的生产成本垫付单，不能自己过账（收到 {field_label}）",
        "STOP_RETRYING. 无票硬件（明细待核）表示这笔支出已经由个人垫付过账（借 4001/贷 2241）："
        "请传 personal_advance_id 选那张垫付单，不要传贷方通道、付款对象或代扣个税，"
        "也不要借用外包服务或人工类型——那些类型会另建凭证或要求用工性质，把同一笔支出记两遍。"
    ),
    ErrorCode.PROJECT_HARDWARE_NOTE_REQUIRED: (
        422, ActionType.USER_INPUT,
        "无票硬件归集行必须写明明细及票据待核的说明，当前说明缺少这些内容：{missing_fields}",
        "STOP_RETRYING. 说明必须写清：设备名称是暂称（如「交换机一批」只是金额汇总、不代表已核实台数）、"
        "日期是暂估、明细与票据待核；不得把暂称写成已核实的型号或数量，也不得虚构供应商或发票。"
    ),
    ErrorCode.PROJECT_ADVANCE_NOT_COLLECTABLE: (
        409, ActionType.USER_INPUT,
        "垫付单 #{advance_id} 不能被项目归集引用：{reason_label}",
        "STOP_RETRYING. 归集行只能引用本账本内已过账、未冲红、借方为生产成本 4001 的个人垫付单；"
        "不满足时请先与用户核对垫付单的借方科目或垫付日期，改正要冲红原垫付单重录，"
        "不得另挂一张归集行把同一笔支出计两遍。"
    ),
    ErrorCode.PROJECT_ADVANCE_AMOUNT_MISMATCH: (
        422, ActionType.USER_INPUT,
        "归集金额 {amount} 与垫付单 #{advance_id} 的垫付金额 {advance_amount} 不一致，"
        "一张垫付单按其原额一次归集到项目",
        "STOP_RETRYING. 垫付归集金额取自该垫付单凭证，不得改写或按比例拆；"
        "同一笔垫付款要分给多个项目请先按项目分别录垫付单，不要改金额凑数。"
    ),
    ErrorCode.PROJECT_ADVANCE_COLLECTED_CANNOT_REVERSE: (
        409, ActionType.USER_INPUT,
        "垫付单 {advance_no} 已被项目「{project_name}」的归集行 #{entry_id} 引用"
        "（归集行沿用它的凭证），不能直接冲红",
        "STOP_RETRYING. 冲红这张垫付单会把生产成本 4001 冲走，而归集行仍计未结转，"
        "项目台账与总账当场脱节；请先与用户确认这条归集怎么处理"
        "（已结转的先红冲结转批次），再回来冲红垫付单。"
    ),
    ErrorCode.PROJECT_TRANSFER_NOT_FOUND: (
        404, ActionType.NONE,
        "结转批次不存在: transfer_id={transfer_id}",
        "STOP_RETRYING. 结转批次不存在，请先核对批次 ID，不要跨账本引用或自行新建冲红对象。"
    ),
    ErrorCode.PROJECT_TRANSFER_NOTHING_TO_TRANSFER: (
        409, ActionType.NONE,
        "项目“{project_name}”没有可结转的未结转归集成本（可能已全部结转或尚未归集）",
        "STOP_RETRYING. 结转只消费未结转归集行；没有未结转行时不得凭空生成结转凭证，请先核对是否重复提交或归集行缺失。"
    ),
    ErrorCode.PROJECT_TRANSFER_ENTRY_ALREADY_CLOSED: (
        409, ActionType.NONE,
        "归集行 #{entry_id} 已被结转批次 #{transfer_id} 结转，不能重复结转",
        "STOP_RETRYING. 一行归集成本只能被一个有效批次结转一次；如需重结请先红冲原批次（保留审计轨迹），不要重复过账。"
    ),
    ErrorCode.PROJECT_TRANSFER_ENTRY_INVALID: (
        422, ActionType.USER_INPUT,
        "结转请求中的归集行 ID={entry_id} 不属于项目“{project_name}”或不在本账本",
        "STOP_RETRYING. 勾选结转行必须属于同一项目与本账本；不要跨项目混选或引用他账归集行。"
    ),
    ErrorCode.PROJECT_TRANSFER_LEDGER_MISMATCH: (
        422, ActionType.USER_INPUT,
        "结转金额 {transfer_amount} 与未结转归集行合计 {ledger_amount} 不一致，写库前勾稽拒绝",
        "STOP_RETRYING. 结转凭证金额必须逐分等于本批次关联归集行金额之和；不一致说明勾选与台账脱节，请核对后再结转，不得强行过账。"
    ),

    # 发票关联单据
    ErrorCode.INVOICE_LINK_ORDER_TYPE_INVALID: (
        422, ActionType.USER_SELECT,
        "发票关联单据类型“{order_type_label}”不合法，合法值：{valid_values_text}",
        "STOP_RETRYING. 发票只能关联销售订单、采购订单、费用记录或固定资产；不确定类型时先查原单据，不要盲试。"
    ),
    ErrorCode.INVOICE_ORDER_ACTION_REQUIRED: (
        422, ActionType.USER_SELECT,
        "{field_label}必填，合法值：{valid_values_text}；蓝字发票必须有订单，"
        "系统不猜也不给默认值，请明确选择关联已有订单还是由发票自动建单。",
        "STOP_RETRYING. 不要省略或猜测建单动作，也不要为通过校验擅自补默认值；"
        "先向用户确认这张蓝票是关联已有订单还是由发票自动建单，再重新提交。"
    ),
    ErrorCode.INVOICE_LINK_SUPPLIER_MISMATCH: (
        422, ActionType.USER_INPUT,
        "发票对方「{invoice_supplier}」与采购单 {order_no} 的供应商「{purchase_supplier}」不一致，"
        "不能建立关联；无票采购后补发票必须来自同一供应商（#316），请核对票面对方名称或改用正确的关联目标。",
        "STOP_RETRYING. 供应商不一致的关联会让差额登记与补账建立在错配关系上；"
        "请向用户确认正确的供应商后再关联，不要换一张票绕过校验。"
    ),
    ErrorCode.PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED: (
        422, ActionType.USER_INPUT,
        "采购单 {order_no} 已按发票 {existing_invoice_no} 做过补票价税分离入账（记录 ID={existing_id}）；"
        "同一采购单只允许一次补账，再关联补票会在认证时产生第二笔独立差额调整、与票面对不上。"
        "请先核对原补账是否正确，确需重做时走红字冲销流程，不要重复关联补票。",
        "STOP_RETRYING. 该采购单的价税分离已按首张补票入账，第二张票再补账口径必然不一致；"
        "请向用户确认业务意图后走红字/调整流程，不要直接重试关联。"
    ),

    # 会计准则违规
    ErrorCode.RULE_VIOLATION: (
        422, ActionType.USER_INPUT,
        "会计准则校验失败: {details}",
        "STOP_RETRYING. 操作违反会计准则校验,请检查数据并修正后重试,或联系管理员排查。"
    ),

    # 通用
    ErrorCode.VALIDATION_ERROR: (
        422, ActionType.USER_INPUT,
        "字段验证失败: {details}",
        "STOP_RETRYING. 数据验证失败，请检查输入数据并修正后重试。"
    ),
    ErrorCode.MONTH_END_PRECHECK_FAILED: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 月结预检未通过：按阻断项写明的原因处理后重新预检，不要跳过阻断项。"
    ),
    ErrorCode.REOPEN_REASON_REQUIRED: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 先问用户为什么要反月结，再带原因重试。"
    ),
    ErrorCode.ORDER_STATUS_MANUAL_FORBIDDEN: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 不要手工指定待核状态；按无票采购允许的状态登记后重试。"
    ),
    ErrorCode.INVENTORY_COST_BASIS_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 库存账面价值缺失或为负，不能计算出库成本；先核对历史出库尾差或成本调整。"
    ),
    ErrorCode.JOURNAL_REVERSAL_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 该凭证不能直接冲红；按提示核对凭证链，或改走原单正式更正流程。"
    ),
    ErrorCode.PERIOD_NOT_CLOSED: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 该期间未月结，无需反月结；先核对期间状态。"
    ),
    ErrorCode.PERIOD_REOPEN_DEPENDENCY: (
        409, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 后续有效关闭或年结依赖前期；请按最新期间向前走正式反月结流程并复核原申报事实。"
    ),
    ErrorCode.CORRECTION_REQUEST_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 更正请求参数或目标无效；按提示修正月份/日期/差异项后再试。"
    ),
    ErrorCode.CORRECTION_BLOCKED: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 该差异当前不能按此正式接口更正；按阻断原因处理后重新预览。"
    ),
    ErrorCode.HISTORY_REPLAY_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 历史回放参数无效；按提示修正月份范围后重试。"
    ),
    ErrorCode.RECONCILIATION_QUERY_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 核对查询日期范围无效；修正开始/结束日期后重试。"
    ),
    ErrorCode.OBSERVATION_BLOCKED: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 放行条件未通过；按阻断项原因处理后重新核对，不要跳过。"
    ),
    ErrorCode.OPENING_BALANCE_ITEM_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 期初存货明细不合法；按提示修正商品、数量与单位成本后重试。"
    ),
    ErrorCode.OPENING_BALANCE_REQUEST_INVALID: (
        422, ActionType.USER_INPUT,
        "{details}",
        "STOP_RETRYING. 期初请求无效；按提示修正日期或金额后重试。"
    ),
    ErrorCode.CONFIRMATION_CARD_MISMATCH: (
        409, ActionType.USER_INPUT, '这个确认不能用于本次请求。本次未入账，也未生成新卡。',
        'STOP_RETRYING. 确认只对原账本、申请操作者与原始事实有效，撤销、过期或已使用后不可重放批准。'
        '先在原账本核对确认卡和收款；仅原请求未入账且确认无效时，核对后明确重新申请。'
        '改口先处理旧卡，不要改业务键来绕过。'
    ),
    ErrorCode.CONFIRMATION_CANDIDATE_CONFLICT: (
        409, ActionType.USER_INPUT, '当前账本存在需核对的原确认，本次未入账，也未生成新卡。',
        'STOP_RETRYING. 确认未批准且用户确实要更正：请用户在原账本撤销旧卡，再用修正后的事实和同一业务键预演。'
        '旧卡已批准或状态不明：先核对原销售、收款与凭据，不能静默作废、换业务键、口头放行或重复入账。'
        '确认旧申请尚未执行且用户明确不要旧操作时，才由用户在原账本处理旧卡。'
    ),
    ErrorCode.CONFIRMATION_SUMMARY_CHANGED: (
        409, ActionType.USER_INPUT, '旧确认卡的内容与当前核验结果不一致。本次没有入账，也没有新建确认卡。请先核对原单和确认状态。',
        'STOP_RETRYING. 不用旧令牌，不换业务键。先核对原销售、收款与确认状态；若已入账，只核对原回执，不重录。'
        '旧卡仍待批准且本次尚未入账，请用户取消旧卡；若旧卡已批准、结果不明或界面无卡，先核对原记录，'
        '不要执行旧批准，也不要自动撤销。需等旧批准失效并核实未入账，再用同一业务键重新预演、请用户确认。'
    ),
    ErrorCode.CONFIRMATION_ALREADY_APPROVED: (
        409, ActionType.USER_INPUT, '这笔已批准，本次没有执行或新建确认卡。请先核对是否已经入账。',
        'STOP_RETRYING. 先核对原业务；未入账时只可用原批准令牌重试同一份事实和幂等键。'
        '原令牌遗失时先请用户核对旧确认；不要自行改用新幂等键、重复申请或声称已入账。'
    ),
    ErrorCode.DUPLICATE_ENTRY: (
        409, ActionType.USER_INPUT,
        "数据冲突: {details}",
        "STOP_RETRYING. 数据重复，请检查输入是否与已有数据冲突。"
    ),
    ErrorCode.TRUTH_SOURCE_FIELD_MISSING: (
        422, ActionType.USER_INPUT,
        "{field_label}缺少取值，系统不按其他字段或推算值兜底；请补齐{field_label}后重试。",
        "STOP_RETRYING. 不得用其他来源、静态主数据或反推值代替缺失的 {field}；向用户核对票面/单据真实值后重新提交。"
    ),
    ErrorCode.JOURNAL_SOURCE_MODEL_REQUIRED: (
        422, ActionType.USER_INPUT,
        "凭证缺少来源单据类型，来源引用必须成对且非空；请确定本凭证来自哪张单据并补齐来源信息后重新过账。",
        "STOP_RETRYING. 不允许生成无来源的凭证；先确定业务来源（source_model + source_id 成对），补齐后重新提交。"
    ),
    ErrorCode.DATA_INTEGRITY_ERROR: (
        409, ActionType.CONTACT_ADMIN,
        "数据完整性保护: {details}",
        "STOP_RETRYING. 该数据受保护，无法直接修改。需通过红冲/调整单等合规渠道操作。"
    ),
    ErrorCode.LEGACY_PASSWORD_FORMAT_UNSUPPORTED: (
        409, ActionType.CONTACT_ADMIN,
        "该账号口令仍是已停止支持的旧格式，无法校验；请由管理员为其重置为 PBKDF2 口令后重新登录",
        "STOP_RETRYING. 旧口令兼容分支已删除（#235，实测真实账本 0 个旧格式用户），"
        "不得重新引入兼容校验或猜口令；需为该账号写入新格式口令后重试。"
    ),
    ErrorCode.READONLY_DATA: (
        403, ActionType.NONE,
        "只读数据不可修改: {details}",
        "STOP_RETRYING. 当前系统处于维护模式，数据为只读状态。"
    ),
    ErrorCode.INTERNAL_ERROR: (
        500, ActionType.CONTACT_ADMIN,
        ContextMessage("服务器内部错误", (
            ('confirmation_storage_unverified', '待确认存储尚未通过迁移验证'),
            ('backup_source_unverified', '热备份失败'),
        )),
        "STOP_RETRYING. 系统异常，请向用户说明情况，建议稍后重试或联系管理员。"
    ),
    ErrorCode.ENDPOINT_NOT_ALLOWED_FOR_AI: (
        403, ActionType.NONE,
        "系统只接受前端界面与 MCP 两种操作入口，此接口不对其他调用方开放: {method} {path}",
        "STOP_RETRYING. AI 请走 MCP 工具（tools/list 可查），不要用 X-Operator: ai 调 HTTP 接口。"
    ),
    ErrorCode.SECURITY_VIOLATION: (
        403, ActionType.NONE,
        "安全违规: {message}",
        "STOP_RETRYING. 该操作被安全策略拦截，请通过合规 API 进行操作。"
    ),
    ErrorCode.OPERATOR_NOT_IDENTIFIED: (
        403, ActionType.CONTACT_ADMIN,
        "本次写入没有登记操作人，系统不把它顶替成任何具体身份；"
        "请由调用方声明操作人（登录态或 X-Operator 请求头）后重新提交。",
        "STOP_RETRYING. 缺少操作人身份时不得写审计，也不得以 'user'/'system' 之类默认值代替；"
        "请让用户确认是谁在操作，再带 X-Operator 头或使用已登录的 Bearer 令牌重试。"
    ),
    ErrorCode.AUTO_LOGIN_PASSWORD_NOT_CONFIGURED: (
        403, ActionType.CONTACT_ADMIN,
        "首次初始化缺少 AUTO_LOGIN_PASSWORD 环境变量，系统不以猜出来的口令建立账号；"
        "请由管理员设置该变量后重试，或改用注册接口填写口令。",
        "STOP_RETRYING. 不得为 AUTO_LOGIN_PASSWORD 填默认口令、随机口令或从别处借值；"
        "口令只能由用户在环境里显式提供，或走 /api/auth/register 由用户自己填写。"
    ),
    ErrorCode.AUTH_USER_MANAGE_FORBIDDEN: (
        403, ActionType.CONTACT_ADMIN,
        "创建用户、查看用户列表仅限管理员账号；当前登录账号没有管理员角色。",
        "STOP_RETRYING. 不得重试或绕过角色检查；如确需开号，请由系统管理员登录后操作。"
    ),
    ErrorCode.AUTH_USERNAME_TAKEN: (
        409, ActionType.USER_INPUT,
        "用户名已存在：{username}，请换一个用户名。",
        "STOP_RETRYING. 用户名全局唯一，换名即可，不得覆盖或改动现有账号。"
    ),
    ErrorCode.AUTH_REQUIRED: (
        401, ActionType.LOGIN,
        ContextMessage("未登录或登录已过期，请重新登录。", (
            ('mcp_secure_storage_unavailable', '当前系统没有安全的外部助手凭据存储。'),
            ('mcp_secure_storage_failed', '本机未能安全保存外部助手凭据。'),
        )),
        "STOP_RETRYING. 先完成登录获取令牌，再携带 Authorization: Bearer <token> 重试。"
    ),
    ErrorCode.AUTH_TOKEN_INVALID: (
        401, ActionType.LOGIN,
        ContextMessage("登录令牌无效或已过期，请重新登录。", (
            ('mcp_grant_invalid', '外部助手授权未生效或已失效，请在桌面核对。'),
        )),
        "STOP_RETRYING. 不重用、不伪造令牌；重新登录获取新令牌后再试。"
    ),
    ErrorCode.ACCOUNT_ACCESS_DENIED: (
        403, ActionType.USER_SELECT,
        ContextMessage("当前账号无权访问该账本，请选择自己有权限的账本。", (
            ('mcp_read_only', '外部助手仅获准读取此账套。'),
        )),
        "STOP_RETRYING. 不跨账本读写；请从 GET /api/accounts 返回的账本中选择。"
    ),
    ErrorCode.ADMIN_REQUIRED: (
        403, ActionType.CONTACT_ADMIN,
        "该操作仅限管理员账号。",
        "STOP_RETRYING. 不重试、不绕过角色检查；需要变更账本配置时请联系管理员。"
    ),
    ErrorCode.PASSWORD_CHANGE_REQUIRED: (
        403, ActionType.USER_INPUT,
        "当前账号必须先修改临时密码，才能继续业务操作。",
        "STOP_RETRYING. 先调用 POST /api/auth/change-password 修改密码，再重试业务请求。"
    ),
    ErrorCode.AUTH_USER_NOT_FOUND: (
        404, ActionType.USER_INPUT,
        "用户不存在。",
        "STOP_RETRYING. 核对用户 ID；不得按用户名猜一个已有账号。"
    ),
    ErrorCode.AUTH_CANNOT_DISABLE_SELF: (
        409, ActionType.USER_INPUT,
        "不能停用当前登录的管理员账号。",
        "STOP_RETRYING. 停用自己会立即断开当前会话，请改用其他管理员操作。"
    ),
    ErrorCode.AUTH_LAST_ADMIN_PROTECTED: (
        409, ActionType.CONTACT_ADMIN,
        "不能停用最后一个启用的管理员。",
        "STOP_RETRYING. 先启用或创建另一个管理员，再停用当前账号。"
    ),
    ErrorCode.AUTH_CANNOT_RESET_SELF: (
        422, ActionType.USER_INPUT,
        "重置自己的密码请使用“修改密码”，不走管理员重置。",
        "STOP_RETRYING. 改用 POST /api/auth/change-password。"
    ),
    ErrorCode.AUTH_ACCOUNT_LOCKED: (
        429, ActionType.USER_INPUT,
        "账号因连续密码错误已锁定，请 {retry_after_minutes} 分钟后重试；也可由管理员在“用户管理”中解锁。",
        "STOP_RETRYING. 等待锁定到期或由管理员解锁；不得继续尝试口令。"
    ),
    ErrorCode.BOOTSTRAP_ALREADY_INITIALIZED: (
        403, ActionType.USER_INPUT,
        "系统已初始化，bootstrap/init 仅限空库调用。",
        "STOP_RETRYING. 库内已有用户或账本；请用管理员账号登录，不要重复初始化。"
    ),
    ErrorCode.AUTH_INVALID_CREDENTIALS: (
        401, ActionType.LOGIN,
        "用户名或密码错误。",
        "STOP_RETRYING. 核对用户名与口令；不要把口令错误当成令牌过期去刷新。"
    ),
    ErrorCode.AUTH_REGISTRATION_CLOSED: (
        403, ActionType.USER_INPUT,
        "系统已初始化，请使用管理员账号登录；新账号由管理员创建。",
        "STOP_RETRYING. 已有用户时注册入口关闭；登录后由管理员在用户管理中建号。"
    ),
    ErrorCode.ACCOUNT_DEFAULT_IN_USE: (
        409, ActionType.USER_INPUT,
        "该账本仍被用户设为默认账本，请先把这些用户的默认账本改到其他账本。",
        "STOP_RETRYING. 请先核实相关用户的默认账本和真实成员，再决定是否注销空账。"
    ),
    ErrorCode.ACCOUNT_MEMBER_NOT_FOUND: (
        404, ActionType.USER_INPUT,
        "该用户不是这个账本的成员。",
        "STOP_RETRYING. 先调用 GET /api/accounts/{account_id}/members 核对现有成员。"
    ),
    ErrorCode.ACCOUNT_LAST_MEMBERSHIP_PROTECTED: (
        409, ActionType.CONTACT_ADMIN,
        "不能移除用户的最后一个账本。",
        "STOP_RETRYING. 先给该用户授予另一个账本，再撤销这个成员关系。"
    ),
    ErrorCode.AUTH_LOGIN_RATE_LIMITED: (
        429, ActionType.RETRY,
        "登录尝试次数过多，请5分钟后再试。",
        "WAIT. 5 分钟内不要继续尝试登录；等待窗口结束后再试。"
    ),
    ErrorCode.AUTH_ACCOUNT_DISABLED: (
        403, ActionType.CONTACT_ADMIN,
        "账号已停用，请联系管理员。",
        "STOP_RETRYING. 停用账号不能登录；请联系管理员启用或换用其他账号。"
    ),
    ErrorCode.AUTH_OLD_PASSWORD_INCORRECT: (
        422, ActionType.USER_INPUT,
        "旧密码错误。",
        "STOP_RETRYING. 请用户核对当前口令后重试；不要尝试猜测或绕过。"
    ),
    ErrorCode.AUTH_PASSWORD_UNCHANGED: (
        422, ActionType.USER_INPUT,
        "新密码不能与当前密码相同。",
        "STOP_RETRYING. 请用户换一个不同的新口令。"
    ),
}


def _build_maps():
    status_map = {}
    action_map = {}
    instruction_map = {}
    for code, (status, action, _, instruction) in ERROR_REGISTRY.items():
        status_map[code] = status
        action_map[code] = action
        instruction_map[code] = instruction
    return status_map, action_map, instruction_map


ERROR_STATUS_MAP, ERROR_ACTION_MAP, ERROR_INSTRUCTION_MAP = _build_maps()


class BusinessError(Exception):
    """业务逻辑错误，区别于系统异常（数据库错误、网络错误等）"""

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        action: ActionType | None = None,
        action_data: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        ai_instruction: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        if not isinstance(code, ErrorCode):
            raise TypeError("BusinessError.code 必须是 ErrorCode")
        self.code = code
        # 如果没传 message，从 registry 的模板生成（需要 data 中有对应字段）
        if message is None:
            _, _, template, _ = ERROR_REGISTRY[code]
            try:
                self.message = template.format(**(data or {}))
            except (KeyError, IndexError):
                self.message = template.default if isinstance(template, ContextMessage) else template
        else:
            self.message = message
        self.action = action or ERROR_ACTION_MAP.get(code, ActionType.NONE)
        self.action_data = action_data or {}
        self.data = data or {}
        # AI 指令：优先用传入的，否则从 registry 取默认值
        self.ai_instruction = ai_instruction or ERROR_INSTRUCTION_MAP.get(code, "")
        self.headers = headers or {}
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 响应体"""
        # 将 Decimal 转换为 float，确保 JSON 序列化
        def convert_decimals(obj):
            if isinstance(obj, Decimal):
                return float(obj)
            elif isinstance(obj, dict):
                return {k: convert_decimals(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [convert_decimals(v) for v in obj]
            return obj

        return {
            "error": {
                "code": self.code.value,
                "message": self.message,
                "action": self.action.value,
                "action_data": convert_decimals(self.action_data),
                "data": convert_decimals(self.data),
                "ai_instruction": self.ai_instruction,
            }
        }


def invoice_input_error(field: str, details: str, **context: Any) -> BusinessError:
    """统一票面校验错误，供软件及助手定位需要补充的字段。"""
    return BusinessError(code=ErrorCode.INVOICE_FACE_INVALID,
                         data={'field': field, 'details': details, **context},
                         action_data={'fields': [field]})


def semantic_details_error(code: ErrorCode, details: str) -> BusinessError:
    """异常出口的语义化包装（Error-AP1）：响应 details 只给用户可读的话术。

    异常原文由调用方 logger 留痕；响应里不透传 str(e)，与同文件兄弟分支的
    通用话术形状一致（如「创建现金流水失败」「更新销售单失败，请检查输入数据」）。
    """
    return BusinessError(code=code, data={"details": details})


# 「账本尚无任何银行账户」场景共用消息：此时无具体 bank_account_id 可填模板，
# 各调用点（银行账户/对账/直录命令）统一引用此处，避免多处硬编码漂移
NO_BANK_ACCOUNT_MSG = "当前账本还没有银行账户，请先创建银行账户"

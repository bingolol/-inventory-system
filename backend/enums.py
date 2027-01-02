from __future__ import annotations

from decimal import Decimal

from account_codes import (ACCOUNTS_PAYABLE, CHART_OF_ACCOUNTS, FINANCING_ACCOUNT_CODES, INVESTING_ACCOUNT_CODES, ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS, CASH_ON_HAND, CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, FIXED_ASSETS, GAIN_ACCOUNT_CODES, INCOME_TAX_PAYABLE, INTANGIBLE_ASSETS, INVENTORY_ACCOUNT_CODES, INVENTORY_GOODS, LOCAL_EDUCATION_SURCHARGE_PAYABLE, OTHER_RECEIVABLES, PAYROLL_PAYABLE, PRODUCTION_COST, RAW_MATERIALS, SELLING_EXPENSES, TAX_LATE_FEE_EXPENSE, VAT_SMALL_SCALE, VAT_UNPAID)
from operation_result import EntityType
# 枚举单一真相源：所有分类枚举在此定义，前后端共享

# ── 分类枚举（已有）──

# 费用类别（公司账本）
EXPENSE_CATEGORIES = ["房租", "水电", "工资", "材料", "办公用品", "运费", "维修", "商品维修费", "广告费", "业务宣传费", "开办费", "业务招待费", "研究费用", "税金及附加", "所得税", "其他"]

# 费用功能分类（小企业会计准则）
EXPENSE_FUNCTIONAL_CATEGORIES = ["销售费用", "管理费用", "财务费用", "税金及附加"]

# 固定资产折旧方法
DEPRECIATION_METHODS = ["年限平均法", "双倍余额递减法", "年数总和法"]

# 固定资产状态
ASSET_STATUS = ["在用", "停用", "报废", "已冲红"]
ACTIVE_ASSET_STATUSES = ("在用", "停用")

# 无形资产状态
INTANGIBLE_ASSET_STATUS = ["使用中", "已报废"]

# 固定资产类别（《企业所得税法实施条例》第六十条按最低折旧年限划分的类别，
# 与 useful_life(月) 的年限锚点同族；类别只影响归集，不改变折旧计算）
ASSET_CATEGORIES = ["房屋及建筑物", "机器设备", "运输工具", "办公设备", "电子设备", "其他"]

# 无形资产类别（小企业会计准则第三十八条列举的可辨认无形资产，另加实务常用的软件）
INTANGIBLE_ASSET_CATEGORIES = ["土地使用权", "专利权", "商标权", "著作权", "非专利技术", "软件", "其他"]

# 校验用正则：从合法值生成，避免 schema 与枚举漂移
ASSET_STATUS_PATTERN = "^(?:" + "|".join(ASSET_STATUS) + ")$"
DEPRECIATION_METHOD_PATTERN = "^(?:" + "|".join(DEPRECIATION_METHODS) + ")$"
INTANGIBLE_ASSET_STATUS_PATTERN = "^(?:" + "|".join(INTANGIBLE_ASSET_STATUS) + ")$"
ASSET_CATEGORY_PATTERN = "^(?:" + "|".join(ASSET_CATEGORIES) + ")$"
INTANGIBLE_ASSET_CATEGORY_PATTERN = "^(?:" + "|".join(INTANGIBLE_ASSET_CATEGORIES) + ")$"

# 个人支出类别
PERSONAL_EXPENSE_CATEGORIES = ["餐饮", "日用", "交通", "娱乐", "医疗", "烟酒", "其他"]

# 个人收入类别
PERSONAL_INCOME_CATEGORIES = ["工资", "兼职", "理财", "其他"]

# 个人流水交易类型
PERSONAL_TRANSACTION_TYPES = ["income", EntityType.EXPENSE.value]

# ── 状态枚举（新增）──


class TaxpayerType:
    SMALL_SCALE = "small_scale"
    GENERAL = "general"
    SMALL_MICRO = "small_micro"


class TaxpayerIdentityConfirmationStatus:
    """Evidence confirmation of the taxpayer's historical identity, not bank reconciliation."""

    UNCONFIRMED = "unconfirmed"
    CONFIRMED = "confirmed"


class UrbanTaxRateTier:
    """城建税档次（《城市维护建设税法》第四条）：只存档次，税率映射在 policy/surcharge_facts.py。"""
    CITY = "city"
    COUNTY = "county"
    OTHER = "other"


# 账本业务主体类型（Account.type）。类型只决定账本口径（是否有公司主体），
# 不决定税务口径：个体工商户与个人流水账共用 personal 所得税口径（不缴企业所得税）。
# 值以标签表为准（与收件业务类型同一写法）——company/personal 在收付款方式等
# 命名空间里同名，值清单只供 /api/enums 与校验 pattern 使用。
ACCOUNT_KIND_COMPANY = "company"
ACCOUNT_KIND_PERSONAL = "personal"
ACCOUNT_KIND_INDIVIDUAL_BUSINESS = "individual_business"
ACCOUNT_KIND_LABELS = {
    ACCOUNT_KIND_COMPANY: "公司",
    ACCOUNT_KIND_PERSONAL: "个人",
    ACCOUNT_KIND_INDIVIDUAL_BUSINESS: "个体工商户",
}
ACCOUNT_KIND_VALUES = tuple(ACCOUNT_KIND_LABELS)


class IncomeTaxMethod:
    """经营所得个人所得税征收方式（个体工商户）。

    unset 是显式状态值「尚未核实」，不是按缺值推断的结果：系统不按进货有没有发票
    反推征收方式，也不把缺值当核定或查账。
    """
    DEEMED = "deemed"
    AUDIT = "audit"
    UNSET = "unset"


class VatFilingCycle:
    """增值税申报周期（个体工商户建账必须显式选择，缺值不猜）。"""
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"


class QualificationCaliber:
    """小微资格事实的期间口径（entity_qualification_facts.caliber）。

    prepayment = 季度预缴口径（A200000），annual = 年度汇算清缴口径（A100000）。
    同一事实行只属一个口径，resolver 按所属期选口径，不跨口径取数。
    """
    PREPAYMENT = "prepayment"
    ANNUAL = "annual"


class QualificationStatus:
    """小微资格核实三态（entity_qualification_facts.verify_status 与
    policy.qualification.resolve_qualification 的 status 共用同一值集）。

    pending_review 是显式状态「资料待核」（缺失/冲突/未核实/口径不符），
    不是按缺值推断的失败；不把"未填"当"不符合"。
    """
    QUALIFIED = "qualified"                # 已核实符合
    DISQUALIFIED = "disqualified"          # 已核实不符合
    PENDING_REVIEW = "pending_review"      # 资料待核


# 资产/金额录入单位（值+单位必须成对显式传入，缺一即拒；落库统一换算成元）。
# 与 report_evidence 的 amount_unit 同一值集，这里命名一次供 schema 引用。
ASSET_INPUT_UNIT_YUAN = "元"
ASSET_INPUT_UNIT_WAN_YUAN = "万元"
ASSET_INPUT_UNIT_VALUES = (ASSET_INPUT_UNIT_YUAN, ASSET_INPUT_UNIT_WAN_YUAN)
WAN_YUAN_TO_YUAN = Decimal("10000")


# 个体工商户专属建账配置字段的中文名：建账校验与账本设置变更日志共用一处。
INDIVIDUAL_CONFIG_FIELD_LABELS = {
    "income_tax_method": "经营所得征收方式",
    "vat_filing_cycle": "增值税申报周期",
}


class UserRole:
    """系统登录角色：本期只有建号/用户列表接口按它把关，其余接口不做权限区分。"""
    ADMIN = "admin"
    USER = "user"
    VALUES = [ADMIN, USER]


class OrderStatus:
    PENDING = "pending"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    # 未来业务日期单据：已录入但挂起，不进库存、不生成凭证、不参与本期出数；
    # 业务日期到期后必须由人确认才转为 completed（#83）。
    SUSPENDED = "suspended"


class OrderCancelCashHandling:
    """整单取消时对关联有效收付款的处理口径（#476 / BR-6）。

    reject = 默认：仍有有效收付款时拒绝取消，须先单笔冲销再取消；
    refund = 用户明确确认已实际退款：取消同时复用单笔红冲逐笔冲销关联收付款，
             结果与「先逐笔冲销再取消」一致。系统不因取消推断钱已退回，
             也不自动把款项转为预收/预付。
    """
    REJECT = "reject"
    REFUND = "refund"


class PaymentStatus:
    PAID = "paid"
    UNPAID = "unpaid"
    PENDING = "pending"
    PARTIAL = "partial"
    # 存在退货但退货金额无法核对（#477）：不按原单总额继续付款或催款
    NEEDS_REVIEW = "needs_review"


class PaymentMethod:
    COMPANY = "company"
    PRIVATE_ADVANCE = "private_advance"


class PurchasePurpose:
    """采购用途（#314 无票采购）：唯一映射到存货科目，见 domain/purchase_purpose.py。"""
    MATERIALS = "materials"
    RESALE = "resale"


class InvoiceDirection:
    IN = "in"
    OUT = "out"


class InvoiceType:
    ORDINARY = "ordinary"
    SPECIAL = "special"


class CertificationStatus:
    PENDING = "pending"
    CERTIFIED = "certified"
    N_A = "n_a"


class InvoiceChangeType:
    NORMAL = "normal"              # 普通蓝票
    CORRECTION = "correction"      # 开票错误/撤销错误凭证
    RETURN = "return"              # 实物退货
    ALLOWANCE = "allowance"        # 销售折让/金额调整，不退货


class InvoiceReviewStatus:
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    CONFIRMED = "confirmed"


class OrderAction:
    """蓝字发票的建单动作（销项 sale_order_action / 进项 purchase_order_action）。

    有发票必须有订单：蓝票必须显式给出其中之一，系统不猜、不给默认值；
    红字发票与固定资产块不建单，豁免。
    """
    LINK_EXISTING = "link_existing"   # 关联已有销售单/采购单
    AUTO_CREATE = "auto_create"       # 由发票自动生成销售单/采购单


class InvoiceStatus:
    INVOICED = "已开"
    NOT_INVOICED = "未开"
    NOT_NEEDED = "不需开"


class AccountMoveState:
    """总账凭证实际生命周期：过账前草稿，明细与余额完成后封存为已过账。"""
    DRAFT = "draft"
    POSTED = "posted"


class IntakeStatus:
    """资料收件状态：草稿、已关联既有发票、已入账"""
    PENDING = "pending"
    LINKED = "linked"
    POSTED = "posted"


class IntakeSource:
    """资料收件来源"""
    UPLOAD = "upload"
    ASSISTANT = "assistant"
    MANUAL = "manual"


class FlowCategory:
    OPERATING = "operating"
    INVESTING = "investing"
    FINANCING = "financing"


class FlowBusinessKind:
    """现金流业务事实类型：flow_category_l2 派生的唯一输入维度（#216）

    调用点只负责把业务事实归到这里的成员，分类本身一律经
    derive_flow_category 派生；禁止在命令/引擎里写
    operating/investing/financing 字面量（G-40 兜底分支禁令）。
    """
    PAYMENT_RECEIPT = "payment_receipt"                        # 日常收付款：销售收款、采购/费用/工资/税费付款
    FIXED_ASSET_INTANGIBLE = "fixed_asset_intangible"          # 固定资产/无形资产购置与处置款
    BORROWING = "borrowing"                                    # 借款流入/偿还借款本息
    PERSONAL_ADVANCE_REPAYMENT = "personal_advance_repayment"  # 偿还个人垫付（往来借款性质，#216 需求方拍定归筹资）
    PROJECT_COST = "project_cost"                              # 项目成本归集付款
    BANK_FEE_INTEREST = "bank_fee_interest"                    # 银行利息收入/手续费


class BankEntryKind:
    """银行流水的确认性质（entry_type 唯一词汇，recognize 与 CreateBankEntry 共用）

    interest_income = 利息收入（借 1002 / 贷 6603 财务费用）；bank_fee = 手续费
    （借 6603 / 贷 1002）。与流水方向一一对应，不允许为抵差倒选性质。
    """
    INTEREST_INCOME = "interest_income"                        # 利息收入：只能确认流入（inflow）流水
    BANK_FEE = "bank_fee"                                      # 手续费：只能确认流出（outflow）流水


# 业务事实类型 → 现金流量分类（唯一映射，#216）
_FLOW_CATEGORY_BY_BUSINESS_KIND = {
    FlowBusinessKind.PAYMENT_RECEIPT: FlowCategory.OPERATING,
    FlowBusinessKind.FIXED_ASSET_INTANGIBLE: FlowCategory.INVESTING,
    FlowBusinessKind.BORROWING: FlowCategory.FINANCING,
    FlowBusinessKind.PERSONAL_ADVANCE_REPAYMENT: FlowCategory.FINANCING,
    FlowBusinessKind.PROJECT_COST: FlowCategory.OPERATING,
    FlowBusinessKind.BANK_FEE_INTEREST: FlowCategory.OPERATING,
}


def derive_flow_category(business_kind: str) -> str:
    """现金流量分类唯一派生入口（#216）

    按 FlowBusinessKind（业务事实类型）派生 operating/investing/financing。
    所有写入 CashFlowTransaction.flow_category_l2 / BankTransaction.flow_category_l2
    的路径都必须经此函数取值；未知业务事实一律抛
    TRUTH_SOURCE_FIELD_MISSING，不得用相近分类顶替（AP-7.3/G-40）。
    """
    from errors import BusinessError, ErrorCode
    category = _FLOW_CATEGORY_BY_BUSINESS_KIND.get(business_kind)
    if category is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={
                "field": "flow_category_l2",
                "business_kind": business_kind,
                "legal_kinds": sorted(_FLOW_CATEGORY_BY_BUSINESS_KIND),
                "details": f"未知现金流业务事实类型: {business_kind!r}，无法派生现金流量分类",
            },
        )
    return category


def flow_business_kind_for_payment(payment_source_type: str | None) -> str:
    """付款单来源单据类型 → 业务事实类型（调用点不做分类判断，只归集事实）

    付款的来源单据是固定资产/无形资产时属购建投资（CAS 31 投资活动），
    其余（采购/费用/工资/税费等）一律归经营收付。
    """
    if payment_source_type in (EntityType.FIXED_ASSET.value, "intangible_asset"):
        return FlowBusinessKind.FIXED_ASSET_INTANGIBLE
    return FlowBusinessKind.PAYMENT_RECEIPT


def flow_business_kind_for_counter_account(counter_account_code: str) -> str:
    """手动现金流水的对方科目 → 业务事实类型

    借款族归筹资、投资族归投资，其余归经营——手动流水没有业务单据，对方科目就是
    它的业务事实。族从 CHART_OF_ACCOUNTS 派生（FINANCING_ACCOUNT_CODES /
    INVESTING_ACCOUNT_CODES），新增投资/筹资科目会自动进族，不再靠手列常量。

    存在且不属于投资/筹资族的科目归经营收付是分类口径（CAS 31：无投资/筹资证据的
    现金流列经营活动），不是缺值兜底；**科目本身不存在**才是错，由调用方先校验。
    """
    if counter_account_code in FINANCING_ACCOUNT_CODES:
        return FlowBusinessKind.BORROWING
    if counter_account_code in INVESTING_ACCOUNT_CODES:
        return FlowBusinessKind.FIXED_ASSET_INTANGIBLE
    return FlowBusinessKind.PAYMENT_RECEIPT


class BankReconciliationState:
    """银行对账聚合状态（预检与页面展示的唯一词汇，月结执行前置同源）

    与"月结能否执行"分开表达：只有 UNCONFIRMED 会阻断执行；NOT_STARTED 是
    "还没开始对账"的提示，不是"已对账"。无适用账户、读取失败各有独立取值，
    不得用 True/False 或空清单冒充其中任何一种。
    """
    NO_ACCOUNTS = "no_accounts"      # 本账本没有银行账户：本属期无从对账
    NOT_STARTED = "not_started"      # 有账户但本属期没有调节表：未对账（不阻断执行）
    UNCONFIRMED = "unconfirmed"      # 有调节表且未确认：执行阻断
    CONFIRMED = "confirmed"          # 适用账户的调节表全部已确认
    UNAVAILABLE = "unavailable"      # 读取失败：给不出结论，不冒充已对账


class TransactionType:
    INFLOW = "inflow"
    OUTFLOW = "outflow"


class OrderType:
    RETAIL = "retail"                  # 零售型销售单/采购单


class OrderSourceKind:
    """单据来源形态（PurchaseOrder/SaleOrder.source_type）：说的是这张单有没有发票。

    与来源引用（§2.11「来自哪张单」，取值取 EntityType）是两个概念，不并表；
    旧记录的该列为 NULL，表示来源形态未知，不回填、不按有无发票号反推。

    no_invoice 在两侧的含义不同：采购侧是按实际成交金额入存货成本、不产生进项税；
    销售侧是按实际收款金额确认收入、销项税按小规模征收率从含税额中分离后计提。
    """
    INVOICE = "invoice"                # 发票驱动生成
    NO_INVOICE = "no_invoice"          # 无票单据（采购按实际成本入账；销售按含税额价税分离）


# 进项抵扣状态（PurchaseOrderOut.deduction_status，#316）：当前唯一显式事实是
# 无票采购恒不可抵扣；发票驱动采购能否抵扣由票种认证与身份段回答，不发猜测值。
# 值集与标签经 /api/enums 下发，前端列表取标签不在界面抄字符串。
PURCHASE_DEDUCTION_NOT_DEDUCTIBLE = "not_deductible"
PURCHASE_DEDUCTION_STATUS_VALUES = (PURCHASE_DEDUCTION_NOT_DEDUCTIBLE,)


# 收件业务事实的用途域（schemas.intake_business.BusinessFacts.purpose）按分支的合法子集：
# purchase 支即 PURCHASE_PURPOSE_VALUES，不另立出处；sale/fixed_asset/expense 的子集在
# 这里命名，服务端分支校验与前端下拉同源取值，不在界面或校验里抄第二份值集。
INTAKE_SALE_PURPOSE_VALUES = ("resale", "service")
INTAKE_FIXED_ASSET_PURPOSE_VALUES = ("self_use",)
INTAKE_EXPENSE_PURPOSE_VALUES = (EntityType.EXPENSE.value,)


# 兼容旧引用名：采购侧此前只有这一种来源形态。
PurchaseSourceKind = OrderSourceKind


class PersonalAdvanceStatus:
    """个人垫付还款状态"""
    UNPAID = "unpaid"          # 未偿还
    PARTIAL = "partial"        # 部分偿还
    PAID = "paid"              # 已还清


class RepaymentAllocationStatus:
    """偿还记录的分配推进状态：待分配额随分配明细递减，归零转 allocated"""
    PENDING = "pending"        # 尚有未分配余额
    ALLOCATED = "allocated"    # 偿还金额已全额分配到垫付单


class ProjectStatus:
    """项目状态（Project 主档）"""
    ACTIVE = "active"          # 进行中（可挂归集行）
    CLOSED = "closed"          # 已关闭（完工结转或废弃，禁止再挂行）


class ProjectCostEntryType:
    """项目成本归集行类型（ProjectCostEntry.entry_type，ADR-0007）

    硬件领用走"项目领用"命令（借 4001 生产成本/贷 1403 或 1405，来源为存货出库流水）；
    外包/人工不进存货，付款即挂行。

    `hardware_no_invoice` 是第三条线（#290）：历史硬件支出已由个人垫付过账（借 4001/贷 2241），
    但没有发票、没有采购单、也没有存货数量账，因此既走不了领用出库，也不属于外包服务或人工。
    该类型只做「项目 ↔ 已有垫付单」的关联，凭证沿用那张垫付单，不新生成付款、应付款或第二张
    生产成本凭证；金额与日期都是暂估口径，「一批」只是金额汇总的暂称，明细/票据待核。
    """
    ISSUE_MATERIALS = "issue_materials"          # 领用材料/硬件（存货出库转归集）
    OUTSOURCE_SERVICES = "outsource_services"    # 外包服务（按实际对手方逐笔登记）
    LABOR = "labor"                              # 直接人工（一次性临时工默认劳务费）
    HARDWARE_NO_INVOICE = "hardware_no_invoice"  # 无票硬件（明细待核；只关联已有垫付单，不重复过账）


class ProjectCostTransferStatus:
    """项目完工结转批次状态（ProjectCostTransfer.status，ADR-0007/#166）

    posted = 已结转（该批次关联的归集行视为"已结转"，不再进月结提示/未结转查询）；
    reversed = 已红冲（批次作废，关联归集行重新变"未结转"，可再次结转）。
    红冲靠新凭证 + log_op 保留审计轨迹，不删除凭证/明细行（BR-8）。
    """
    POSTED = "posted"
    REVERSED = "reversed"


class ProjectCostChannel:
    """项目成本归集行（外包/人工）的贷方付款通道（ADR-0007/#165）

    通道只决定贷方科目，不决定归集金额；归集金额一律取调用方给的 L1 外部值，
    系统不判定税额起征点（税务口径以主管税务机关官方原文为准，BR-30 预留口径）。
    `advance`（个人垫付）不在这里：那条线由 POST /api/personal-advances
    自己过 借 4001/贷 2241 的凭证，归集行只引用它的凭证，不重复过账。
    """
    PAYABLE = "payable"        # 挂账：贷 2202 应付账款（无票付款挂行）
    CASH = "cash"              # 现结：贷 1001 库存现金
    BANK = "bank"              # 现结：贷 1002 银行存款（必填 bank_account_id）
    PAYROLL = "payroll"        # 长期雇佣计提：贷 2211 应付职工薪酬


class LaborEngagement:
    """人工归集行的用工性质（业务事实，必须人工判定并记 business_fact_records）

    系统不猜也不给默认值（ADR-0007/#165 拍板③）：一次性临时工默认按劳务费
    （超起征点由调用方给代扣额，贷 222108）；只有长期、有考勤管理关系的雇佣
    才走 2211 工资（代扣在发放环节，走既有付款链路）。判定依据随事实记录写入来源与证据。
    取值同时是业务事实 labor_engagement 的合法值（schemas/business_fact.py 引用这里）。
    待核是显式状态不是默认值：只许关联已有垫付单（不新开付款、不代扣），
    确认正式性质前禁止结转。
    """
    ONE_OFF = "一次性劳务"      # 默认口径：劳务费，可代扣劳务报酬个税
    LONG_TERM = "长期雇佣"      # 走 2211 应付职工薪酬计提
    PENDING = "用工性质待核"    # 只关联已有垫付单；确认前禁结转


# 确认端点的合法目标：待核是被确认对象，不是确认目标
LABOR_ENGAGEMENT_CONFIRMED_VALUES = (LaborEngagement.ONE_OFF, LaborEngagement.LONG_TERM)


class ReportSourceKind:
    """来源引用的报表侧种类：指向报表系统自身的对象，不是业务单据。

    来源引用（「这一条记录/这一行数字来自哪张单」）分两族（#210）：单据族取
    operation_result.EntityType 成员值（见 SOURCE_REF_DOCUMENT_VALUES），本族只覆盖
    报表自身的对象。报表来源链接表的 source_id 保留字符串定位符，是复合键例外
    （#203 第 11 条）。

    边界（#203 第 12 条）：BusinessFactRecord.source_type（user_statement/screenshot/
    system_query/file_recognition，人工记录的**录入方式**）与 KnowledgeRuleSource.source_type
    （规则出自**哪份官方文件**）语义都不是「来自哪张单」，不进本词汇表，
    不受来源引用形状约束；两处的值不得与本族成员合并成一份清单。
    """
    ACCOUNT_MOVE = "account_move"            # 记账凭证（AccountMove.id）
    REPORT_VERSION = "report_version"        # 已固化的报表版本（ReportVersion.id）
    REPORT_EVIDENCE = "report_evidence"      # 登记的报表原始资料（ReportEvidence.id）
    INTAKE_FACT = "intake_fact"              # 资料收件事实
    TAX_DECLARATION = "tax_declaration"      # 申报快照
    USER_STATEMENT = "user_statement"        # 用户口述（定位符为原文/链接，可为字符串）
    RULE = "rule"                            # 知识规则编号


class RelatedDocumentKind:
    """核对/更正结果里的关联对象摘要种类（展示用）：不是来源引用词汇。

    source_document.kind、related_transactions[].kind、更正接口 target.kind、
    退货证据 records[].kind 描述的是结果里附带的关联对象摘要（总账、凭证、流水等），
    与「来自哪张单」的来源引用（EntityType 单据族 / ReportSourceKind 报表族）分属
    两个命名空间：不并入 SOURCE_REF_TYPE_VALUES，也不进 /api/enums 的
    source_ref_types 清单。各服务只引用本类成员，不在调用点自拼字面量。
    """
    LEDGER = "ledger"                                # 总账（账簿汇总）
    VOUCHER = "voucher"                              # 记账凭证
    BANK_ACCOUNT = "bank_account"                    # 银行账户
    BANK_TRANSACTION = "bank_transaction"            # 银行流水
    STOCK_MOVE = "stock_move"                        # 库存流水
    CASH_FLOW_TRANSACTION = "cash_flow_transaction"  # 现金流水
    RETURN_ALLOCATION = "return_allocation"          # 退货分摊记录
    STOCK_REVERSAL = "stock_reversal"                # 历史退货冲回流水


class ReportDifferenceScope:
    """金额差异的比较范围；与报表取数来源模式是不同口径。"""
    LEDGER = "ledger"
    EXTERNAL = "external"


class ReportVerification:
    """报表来源链接的核验方式，不等同于来源单据类型。"""
    CONFIRMED = "confirmed"
    USER_STATED = "user_stated"
    SYSTEM_QUERY = "system_query"
    UNVERIFIED = "unverified"


class IntakeBusinessStatus:
    DRAFT = "draft"
    PREVIEWED = "previewed"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"


class ReportExplanationStatus:
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    ARCHIVED = "archived"


class KnowledgeRuleStatus:
    """知识规则版本的完整生命周期（与报表基准状态不同）。"""
    DRAFT = "draft"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    RETIRED = "retired"


class ReportBaselineStatus:
    ACTIVE = "active"
    SUPERSEDED = "superseded"


class PurchaseInvoiceDiscrepancyStatus:
    PENDING = "pending"
    RESOLVED = "resolved"


class ReportSourceMode:
    """报表取数口径：决定 DualSource 用哪一侧，以及正文是否为嵌套读数。

    与 EntityType（业务单据类型）、ReportSourceKind（来源引用种类）是三个命名空间。
    """
    INVOICE = "invoice"
    LEDGER = "ledger"
    BOTH = "both"


class ReconciliationCheckStatus:
    """跨单据独立核对单节结论（独立核对 / 报表页 / 月结 / 助手共用词表）。"""
    PASSED = "passed"
    NEEDS_REVIEW = "needs_review"
    DIFFERENCES = "differences_found"


class ReconciliationItemStatus:
    """核对明细项状态：已证实差异（已证实账务错误） / 分类待确认（待核）。"""
    DIFFERENCE = "difference"
    PENDING_REVIEW = "pending_review"


class ReconciliationDirection:
    """核对差异方向：多计 / 少计。"""
    OVERSTATED = "overstated"
    UNDERSTATED = "understated"


class BusinessReconciliationState:
    """报表页/月结/助手展示的业务核对四态（有差异与待核可同时存在）。"""
    VERIFIED_IN_SCOPE = "verified_in_scope"
    DIFFERENCES = "differences_found"
    NEEDS_REVIEW = "needs_review"
    NOT_RUN = "not_run"


class ReconciliationRowState:
    """报表页「核对结果」其余行状态（资产负债表等式 / 月结 / 读取失败）。"""
    BALANCED = "balanced"
    UNBALANCED = "unbalanced"
    INDETERMINATE = "indeterminate"
    CLOSED = "closed"
    READY = "ready"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


class EvidenceSourceType:
    """证据的录入方式：这条事实/余额是怎么录进来的，不是「来自哪张单」。

    与来源引用（source_ref）是两套词汇，不得并入 EntityType / ReportSourceKind。
    人工记录的业务事实与银行对账单的余额依据共用这一份取值。
    """
    USER_STATEMENT = "user_statement"        # 用户口述
    SCREENSHOT = "screenshot"                # 网页/手机截图
    SYSTEM_QUERY = "system_query"            # 系统查询
    FILE_RECOGNITION = "file_recognition"    # 文件识别


class BankBalanceStatus:
    """银行流水逐笔余额的读侧计算状态：算得出就给数，算不出就显式说清为什么。

    未知一律不回退录入顺序缓存、不折成 0；界面按状态显示「未核实」而不是金额。
    """
    COMPUTED = "computed"                        # 有带来源的余额依据，按账内顺序算出
    NO_BASIS = "no_basis"                        # 该账户没有带来源且已确认的余额依据
    BASIS_INCONSISTENT = "basis_inconsistent"    # 依据自身不平：期初+逐行发生额≠期末
    BASIS_CONFLICT = "basis_conflict"            # 多个依据算出不同余额，待核对


EVIDENCE_SOURCE_TYPE_LABELS = {
    EvidenceSourceType.USER_STATEMENT: "用户口述",
    EvidenceSourceType.SCREENSHOT: "网页截图",
    EvidenceSourceType.SYSTEM_QUERY: "系统查询",
    EvidenceSourceType.FILE_RECOGNITION: "文件识别",
}

BANK_BALANCE_STATUS_LABELS = {
    BankBalanceStatus.COMPUTED: "账内计算余额",
    BankBalanceStatus.NO_BASIS: "未核实（无余额依据）",
    BankBalanceStatus.BASIS_INCONSISTENT: "未核实（余额依据自身不平）",
    BankBalanceStatus.BASIS_CONFLICT: "待核对（多个依据算出不同余额）",
}


# ── 派生：枚举值序列与校验正则 ──
# schema pattern、MCP inputSchema、命令层校验、前端下拉都引用这里；
# 在别处抄写值集合会被护栏 G-33 拦截（#139）。


def _enum_values(enum_cls) -> tuple[str, ...]:
    """按定义顺序取出枚举类的字符串成员值。"""
    return tuple(value for key, value in vars(enum_cls).items()
                 if not key.startswith("_") and isinstance(value, str))


def _enum_pattern(values) -> str:
    return "^(?:" + "|".join(values) + ")$"


ORDER_STATUS_VALUES = _enum_values(OrderStatus)
ORDER_CANCEL_CASH_HANDLING_VALUES = _enum_values(OrderCancelCashHandling)
PAYMENT_STATUS_VALUES = _enum_values(PaymentStatus)
# 无票销售创建只登记应收；有真实收款以后由收款记录派生已收/部分收。
NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES = (PaymentStatus.UNPAID, PaymentStatus.PENDING)
PAYMENT_METHOD_VALUES = _enum_values(PaymentMethod)
PURCHASE_PURPOSE_VALUES = _enum_values(PurchasePurpose)
BANK_ENTRY_KIND_VALUES = _enum_values(BankEntryKind)
EVIDENCE_SOURCE_TYPE_VALUES = _enum_values(EvidenceSourceType)
BANK_BALANCE_STATUS_VALUES = _enum_values(BankBalanceStatus)
EVIDENCE_SOURCE_TYPE_PATTERN = _enum_pattern(EVIDENCE_SOURCE_TYPE_VALUES)
BANK_BALANCE_STATUS_PATTERN = _enum_pattern(BANK_BALANCE_STATUS_VALUES)


class PaymentTaxType:
    """缴款/申报税种域（Payment.tax_type、report_evidence 的 tax_type 列）。

    与知识规则目标域（KnowledgeTaxType）是两个维度：这里回答「这笔缴款属于哪种税」，
    那里回答「这条知识规则讲哪个税种」。企业所得税在两域取值不同（income_tax / cit），
    不做同义合并——合并会让知识规则库 14 条 target_key 全部失去归属。
    """
    VAT = "vat"
    SURCHARGE = "surcharge"
    INCOME_TAX = "income_tax"
    IIT = "iit"


PAYMENT_TAX_TYPE_VALUES = _enum_values(PaymentTaxType)
PAYMENT_TAX_TYPE_PATTERN = _enum_pattern(PAYMENT_TAX_TYPE_VALUES)
# 付款关联实体类型：cash_commands 按 payment_type 分支校验的合法值集
PAYMENT_RELATED_ENTITY_TYPES = (
    EntityType.EXPENSE.value,         # 费用付款、发工资
    EntityType.PURCHASE_ORDER.value,  # 采购付款
    EntityType.FIXED_ASSET.value,     # 采购固定资产
    EntityType.TAX_PAYABLE.value,     # 缴税
)
# 申报状态派生的适用税种子集：只有这三种有申报属期，iit 走代扣不走申报
VAT_PERIOD_DECLARATION_TAX_TYPES = (PaymentTaxType.VAT, PaymentTaxType.SURCHARGE)
DECLARATION_TAX_TYPE_VALUES = (*VAT_PERIOD_DECLARATION_TAX_TYPES, PaymentTaxType.INCOME_TAX)
DECLARATION_TAX_TYPE_PATTERN = _enum_pattern(DECLARATION_TAX_TYPE_VALUES)
PAYMENT_TAX_TYPE_LABELS = {
    PaymentTaxType.VAT: "增值税",
    PaymentTaxType.SURCHARGE: "附加税",
    PaymentTaxType.INCOME_TAX: "企业所得税",
    PaymentTaxType.IIT: "个人所得税",
}


class KnowledgeTaxType:
    """知识规则税种目标域（knowledge/targets.py 的 TAX_TYPES，taxes.yaml 的 target_key）。

    取值见 ACCOUNT_TAX_TYPES / LINE_TAX_TYPES：应交所得税科目与利润表第 31 行挂 cit。
    """
    VAT = "vat"
    SURCHARGE = "surcharge"
    CIT = "cit"
    IIT = "iit"


KNOWLEDGE_TAX_TYPE_VALUES = _enum_values(KnowledgeTaxType)
KNOWLEDGE_TAX_TYPE_LABELS = {
    KnowledgeTaxType.VAT: "增值税",
    KnowledgeTaxType.SURCHARGE: "附加税",
    KnowledgeTaxType.CIT: "企业所得税",
    KnowledgeTaxType.IIT: "个人所得税",
}


class KnowledgeTargetType:
    """知识规则目标类型；值集与标签经 /api/enums 下发。"""
    REPORT_LINE = "report_line"
    ACCOUNT = "account"
    TAX_TYPE = "tax_type"
    BUSINESS_SCENE = "business_scene"
    TRANSACTION_SCENE = "transaction_scene"


KNOWLEDGE_RULE_STATUS_VALUES = _enum_values(KnowledgeRuleStatus)
KNOWLEDGE_TARGET_TYPE_VALUES = _enum_values(KnowledgeTargetType)
KNOWLEDGE_TARGET_TYPE_LABELS = {
    KnowledgeTargetType.REPORT_LINE: "报表行",
    KnowledgeTargetType.ACCOUNT: "科目",
    KnowledgeTargetType.TAX_TYPE: "税种",
    KnowledgeTargetType.BUSINESS_SCENE: "业务场景",
    KnowledgeTargetType.TRANSACTION_SCENE: "交易场景",
}


class IntakeBusinessPurpose:
    """收件业务事实 purpose 的全域（schemas.intake_business.BusinessFacts.purpose 校验用）。

    四个分支子集（INTAKE_*_PURPOSE_VALUES，见上方）的并集；expense 与
    EntityType.EXPENSE.value 同值。真值类形态让 G-33 的 Literal/集合判据能认出
    「横跨多分支子集」的手抄并集——单看任何一个子集都装不下它。
    """
    MATERIALS = "materials"
    RESALE = "resale"
    SERVICE = "service"
    SELF_USE = "self_use"
    EXPENSE = "expense"


INTAKE_BUSINESS_PURPOSE_VALUES = _enum_values(IntakeBusinessPurpose)
INVOICE_DIRECTION_VALUES = _enum_values(InvoiceDirection)
INVOICE_TYPE_VALUES = _enum_values(InvoiceType)
CERTIFICATION_STATUS_VALUES = _enum_values(CertificationStatus)
INVOICE_CHANGE_TYPE_VALUES = _enum_values(InvoiceChangeType)
INVOICE_REVIEW_STATUS_VALUES = _enum_values(InvoiceReviewStatus)
ORDER_ACTION_VALUES = _enum_values(OrderAction)
ORDER_ACTION_PATTERN = _enum_pattern(ORDER_ACTION_VALUES)
INVOICE_STATUS_VALUES = _enum_values(InvoiceStatus)
FLOW_CATEGORY_VALUES = _enum_values(FlowCategory)
TRANSACTION_TYPE_VALUES = _enum_values(TransactionType)
TAXPAYER_TYPE_VALUES = _enum_values(TaxpayerType)
TAXPAYER_IDENTITY_CONFIRMATION_STATUS_VALUES = _enum_values(TaxpayerIdentityConfirmationStatus)
TAXPAYER_IDENTITY_CONFIRMATION_STATUS_PATTERN = _enum_pattern(TAXPAYER_IDENTITY_CONFIRMATION_STATUS_VALUES)
URBAN_TAX_RATE_TIER_VALUES = _enum_values(UrbanTaxRateTier)
ACCOUNT_KIND_PATTERN = _enum_pattern(ACCOUNT_KIND_VALUES)
INCOME_TAX_METHOD_VALUES = _enum_values(IncomeTaxMethod)
INCOME_TAX_METHOD_PATTERN = _enum_pattern(INCOME_TAX_METHOD_VALUES)
VAT_FILING_CYCLE_VALUES = _enum_values(VatFilingCycle)
VAT_FILING_CYCLE_PATTERN = _enum_pattern(VAT_FILING_CYCLE_VALUES)
QUALIFICATION_CALIBER_VALUES = _enum_values(QualificationCaliber)
QUALIFICATION_CALIBER_PATTERN = _enum_pattern(QUALIFICATION_CALIBER_VALUES)
QUALIFICATION_STATUS_VALUES = _enum_values(QualificationStatus)
QUALIFICATION_STATUS_PATTERN = _enum_pattern(QUALIFICATION_STATUS_VALUES)
ORDER_TYPE_VALUES = _enum_values(OrderType)
PERSONAL_ADVANCE_STATUS_VALUES = _enum_values(PersonalAdvanceStatus)
PROJECT_STATUS_VALUES = _enum_values(ProjectStatus)
PROJECT_COST_ENTRY_TYPE_VALUES = _enum_values(ProjectCostEntryType)
PROJECT_COST_CHANNEL_VALUES = _enum_values(ProjectCostChannel)
PROJECT_COST_TRANSFER_STATUS_VALUES = _enum_values(ProjectCostTransferStatus)
LABOR_ENGAGEMENT_VALUES = _enum_values(LaborEngagement)

# 来源引用两族：单据族由 EntityType 全成员派生，报表族由 ReportSourceKind 派生。
# 「新增一种来源」只改真相源本身，不在消费方补写清单（#203 用户故事 12）。
REPORT_SOURCE_KIND_VALUES = _enum_values(ReportSourceKind)
RELATED_DOCUMENT_KIND_VALUES = _enum_values(RelatedDocumentKind)
REPORT_SOURCE_MODE_VALUES = _enum_values(ReportSourceMode)
RECONCILIATION_CHECK_STATUS_VALUES = _enum_values(ReconciliationCheckStatus)
RECONCILIATION_ITEM_STATUS_VALUES = _enum_values(ReconciliationItemStatus)
RECONCILIATION_DIRECTION_VALUES = _enum_values(ReconciliationDirection)
BUSINESS_RECONCILIATION_STATE_VALUES = _enum_values(BusinessReconciliationState)
RECONCILIATION_ROW_STATE_VALUES = _enum_values(ReconciliationRowState)
SOURCE_REF_DOCUMENT_VALUES = tuple(item.value for item in EntityType)
SOURCE_REF_TYPE_VALUES = SOURCE_REF_DOCUMENT_VALUES + REPORT_SOURCE_KIND_VALUES

# 来源类型的用户可见标签：两族都在这里命名一次，界面与生成文本都经 /api/enums 取，
# 不再各自维护映射表（#212）。覆盖范围按取值的实际发出方定：报表族全量 7 个；
# 单据族覆盖过账路径会写进凭证 source_model 的全部取值（下钻组成项逐条显示来源），
# 与 tests/unit/test_source_ref_210.py 的标签完备性判据互钉。发票来源分两路（#337）：
# 日常销售/采购凭证的来源是订单，不写发票 source_model；红字级联凭证的事实来源是
# 红票本身，写 INVOICE。商品与照填清单类来源（发票/商品期初）不写凭证 source_model，
# 标签只服务来源显示。表外取值显示中性的「来源」，不把内部编码露给界面。
SOURCE_REF_TYPE_LABELS = {
    ReportSourceKind.ACCOUNT_MOVE: '凭证',
    ReportSourceKind.REPORT_VERSION: '报表版本',
    ReportSourceKind.REPORT_EVIDENCE: '报表证据',
    ReportSourceKind.INTAKE_FACT: '资料事实',
    ReportSourceKind.TAX_DECLARATION: '申报快照',
    ReportSourceKind.USER_STATEMENT: '用户说明',
    ReportSourceKind.RULE: '规则',
    EntityType.BANK_ENTRY.value: '银行流水',
    EntityType.BANK_FEE_ENTRY.value: '银行手续费',
    EntityType.CASH_FLOW.value: '现金流水',
    EntityType.INVOICE.value: '发票',
    EntityType.OPENING_BALANCE.value: '期初余额',
    EntityType.PERSONAL_ADVANCE.value: '个人垫付',
    EntityType.PERSONAL_ADVANCE_REPAY.value: '个人垫付还款',
    EntityType.PRODUCT.value: '商品',
    EntityType.PURCHASE_ORDER.value: '采购订单',
    EntityType.SALE_ORDER.value: '销售订单',
    EntityType.SALE_RETURN.value: '销售退货',
    EntityType.PURCHASE_RETURN.value: '采购退货',
    EntityType.EXPENSE.value: '费用单',
    EntityType.PAYMENT.value: '付款单',
    EntityType.RECEIPT.value: '收款单',
    EntityType.FIXED_ASSET.value: '固定资产入账',
    EntityType.FIXED_ASSET_PURCHASE.value: '固定资产采购',
    EntityType.FIXED_ASSET_DEPRECIATION.value: '固定资产折旧',
    EntityType.FIXED_ASSET_DISPOSAL.value: '固定资产处置',
    EntityType.INTANGIBLE_ASSET_PURCHASE.value: '无形资产采购',
    EntityType.INTANGIBLE_ASSET_AMORTIZATION.value: '无形资产摊销',
    EntityType.INTANGIBLE_ASSET_DISPOSAL.value: '无形资产处置',
    EntityType.INVENTORY_ADJUSTMENT.value: '存货盘点调整',
    EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value: '存货盘点审批',
    EntityType.PRODUCT_OPENING.value: '商品期初入库',
    EntityType.PROJECT_COST_ENTRY.value: '项目费用',
    EntityType.PROJECT_ISSUE.value: '项目领用出库',
    EntityType.PROJECT_TRANSFER.value: '项目完工结转',
    EntityType.VAT_TRANSFER_OUT.value: '增值税转出',
    EntityType.VAT_EXEMPTION.value: '增值税免税',
    EntityType.TAX_SURCHARGE.value: '附加税计提',
    EntityType.TAX_INCOME.value: '所得税计提',
    EntityType.TAX_INCOME_REVERSAL.value: '所得税冲回',
    EntityType.TAX_INCOME_PRIOR_YEAR.value: '以前年度所得税补提',
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value: '以前年度所得税冲回',
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE.value: '以前年度损益结转',
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL.value: '以前年度损益结转冲回',
    EntityType.PERIOD_CLOSE.value: '期末结转',
    EntityType.YEAR_CLOSE.value: '年度结转',
}

# 业务事实可挂载的对象类型：值全部是 EntityType 成员，schema 校验引用这里的 pattern。
# 注意与 BusinessFactRecord.source_type（录入方式）不是一回事，两者不得合并（#203 第 12 条）。
BUSINESS_FACT_SUBJECT_VALUES = (
    EntityType.PRODUCT.value, EntityType.PERSONAL_ADVANCE.value,
    EntityType.PROJECT_COST_ENTRY.value,
)

# 来源引用与对象类型的接口校验 pattern：打包目标是 Python 3.10+，派生取值一律走
# pattern，不用 `Literal[*派生元组]`（星号下标是 3.11 语法，3.10 目标启动即 SyntaxError，
# 且 ruff --target py310 的启动守卫会直接拒绝）。
# 单价下界：本系统不支持 0 单价行（无赠品/无偿赠送业务，也不接视同销售引擎，#255）。
# 合法取值文案与校验下界共用这一个真相源，避免错误消息里手拼一份清单（Error-AP8）。
UNIT_PRICE_MIN_EXCLUSIVE = 0
UNIT_PRICE_VALID_VALUES_TEXT = "大于 0 的金额（如 0.01）"

SOURCE_REF_TYPE_PATTERN = _enum_pattern(SOURCE_REF_TYPE_VALUES)
BUSINESS_FACT_SUBJECT_PATTERN = _enum_pattern(BUSINESS_FACT_SUBJECT_VALUES)

ORDER_STATUS_PATTERN = _enum_pattern(ORDER_STATUS_VALUES)
ORDER_CANCEL_CASH_HANDLING_PATTERN = _enum_pattern(ORDER_CANCEL_CASH_HANDLING_VALUES)
PAYMENT_STATUS_PATTERN = _enum_pattern(PAYMENT_STATUS_VALUES)
PAYMENT_METHOD_PATTERN = _enum_pattern(PAYMENT_METHOD_VALUES)
INVOICE_DIRECTION_PATTERN = _enum_pattern(INVOICE_DIRECTION_VALUES)
INVOICE_TYPE_PATTERN = _enum_pattern(INVOICE_TYPE_VALUES)
INVOICE_CHANGE_TYPE_PATTERN = _enum_pattern(INVOICE_CHANGE_TYPE_VALUES)
INVOICE_REVIEW_STATUS_PATTERN = _enum_pattern(INVOICE_REVIEW_STATUS_VALUES)
FLOW_CATEGORY_PATTERN = _enum_pattern(FLOW_CATEGORY_VALUES)
TRANSACTION_TYPE_PATTERN = _enum_pattern(TRANSACTION_TYPE_VALUES)
URBAN_TAX_RATE_TIER_PATTERN = _enum_pattern(URBAN_TAX_RATE_TIER_VALUES)
PERSONAL_TRANSACTION_TYPE_PATTERN = _enum_pattern(PERSONAL_TRANSACTION_TYPES)
PROJECT_STATUS_PATTERN = _enum_pattern(PROJECT_STATUS_VALUES)
PROJECT_COST_ENTRY_TYPE_PATTERN = _enum_pattern(PROJECT_COST_ENTRY_TYPE_VALUES)
PROJECT_COST_CHANNEL_PATTERN = _enum_pattern(PROJECT_COST_CHANNEL_VALUES)
LABOR_ENGAGEMENT_PATTERN = _enum_pattern(LABOR_ENGAGEMENT_VALUES)

# 待收子集：销售单「还能继续收款」的收款状态集合 = 未收款 + 部分收款（#179）。
# 已结清（paid）不在此集合；待确认（pending）要先走确认流程才进应收，同样不算待收。
# GET /api/sales?payment_status= 与前端收款参考清单都引用这里，
# 调用点不得再抄 ['unpaid', 'partial'] 字面量（护栏 G-33，单一真相源原则 §2.8）。
PENDING_RECEIPT_PAYMENT_STATUSES = (PaymentStatus.UNPAID, PaymentStatus.PARTIAL)
# 红字发票变更类型：蓝票之外的三类，都必须关联原蓝票/原订单
RED_INVOICE_CHANGE_TYPES = tuple(
    value for value in INVOICE_CHANGE_TYPE_VALUES if value != InvoiceChangeType.NORMAL)
# 退货与折让改变了已开票的数量或金额，必须给出实际发生日期
CHANGE_TYPES_NEEDING_CHANGE_DATE = (InvoiceChangeType.RETURN, InvoiceChangeType.ALLOWANCE)
# 整单错误更正允许普通历史红票或明确开票错误更正；不包括退货、折让。
WHOLE_INVOICE_CORRECTION_CHANGE_TYPES = (InvoiceChangeType.NORMAL, InvoiceChangeType.CORRECTION)
# 可申报增值税的身份；small_micro 是所得税优惠资格，不是增值税申报身份
VAT_FILING_TAXPAYER_TYPES = (TaxpayerType.SMALL_SCALE, TaxpayerType.GENERAL)
# 建账身份子集：建账要落初始身份记录并决定 1%/13% 计税，而 small_micro 是
# 按利润与三项法定条件判定的所得税优惠资格，不是可选的建账身份。
# 建账入口校验、注册页下拉与 422 合法值提示共用这一份（#403）。
ACCOUNT_SETUP_TAXPAYER_TYPES = VAT_FILING_TAXPAYER_TYPES
# 需要过小型微利三项法定条件的所得税口径：一般企业与小规模都要判定（GT-D10）
INCOME_TAX_SMALL_MICRO_CANDIDATE_TYPES = (TaxpayerType.GENERAL, TaxpayerType.SMALL_MICRO)
# 发票可关联的单据类型：关联校验、schema pattern 与 422 合法值提示共用
INVOICE_LINK_ORDER_TYPE_VALUES = (
    EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value,
    EntityType.EXPENSE.value, EntityType.FIXED_ASSET.value,
)
INVOICE_LINK_ORDER_TYPE_PATTERN = _enum_pattern(INVOICE_LINK_ORDER_TYPE_VALUES)
# 没有货物、因而不建订单、只挂单据的发票适用类型：费用票挂费用单，固资票挂固资卡。
# 蓝票建单动作校验按这个具名子集豁免，与订单类类型（销/购单）区分开。
INVOICE_DOCUMENT_LINKED_ORDER_TYPE_VALUES = (
    EntityType.EXPENSE.value, EntityType.FIXED_ASSET.value,
)
# 按小型微利企业口径计企业所得税的身份；VAT 口径 small_scale 默认同时也是小型微利
# （单一真相源原则 §五 映射规则），所得税检查端点用它在两种口径间归一。
SMALL_MICRO_INCOME_TAX_TYPES = (TaxpayerType.SMALL_SCALE, TaxpayerType.SMALL_MICRO)
# 利润表按 6601/6602 总科目归集、没有独立税前扣除明细的费用类别
EXPENSE_CATEGORIES_WITHOUT_TAX_DETAIL = ["房租", "水电", "工资", "材料", "办公用品", "运费"]
# 不走「费用支出」收件通道的类别：工资与税金由各自入口入账
INTAKE_EXCLUDED_EXPENSE_CATEGORIES = ["工资", "税金及附加", "所得税"]
# 收件原件可接受的文件后缀：HTTP 上传路由与 MCP 上传工具共用
INTAKE_UPLOAD_SUFFIXES = ('.pdf', '.png', '.jpg', '.jpeg', '.webp')
# 待办决定里"低后果意图"子集（#74）：暂缓/恢复只表达用户当下的处理顺序，
# 不改变任何业务事实，所以按稳定身份 task_key 认领；确认期限等高后果决定继续按内容
# 指纹相等认领。业务代码不得再散写 ('defer', 'resume')（护栏 G-33，单一真相源原则 §2.8）。
TODO_INTENT_ACTIONS = ('defer', 'resume')

# 个人垫付借方科目白名单（创建垫付时 debit_account_code 只能取这里）
# 含义：垫付的资金被用于什么用途 → 决定借方科目
#   6601 管理费用 — 日常零星费用（默认，最常见）
#   6602 销售费用 — 销售相关支出
#   1405 库存商品 — 垫付采购货款（货已入库但款由个人付）
#   1601 固定资产 — 垫付购买固定资产
#   1701 无形资产 — 垫付购买无形资产
#   222103 应交增值税-小规模 — 个人垫付代缴增值税（贷2241其他应付款）
#   222105 应交所得税 — 个人垫付代缴所得税（贷2241其他应付款）
#   222110 应交城市维护建设税 — 个人垫付代缴城建税（贷2241其他应付款）
#   222111 应交教育费附加 — 个人垫付代缴教育费附加（贷2241其他应付款）
#   222112 应交地方教育附加 — 个人垫付代缴地方教育附加（贷2241其他应付款）
#   2211 应付职工薪酬 — 个人垫付代发工资（贷2241其他应付款）
#   1221 其他应收款 — 多缴所得税挂账（待退税/抵扣，贷2241其他应付款）
#   6711 营业外支出—税收滞纳金 — 个人垫付代缴滞纳金（贷2241其他应付款）；必须明确业务性质
#   4001 生产成本 — 个人垫付项目成本归集（外包安装费/临时工人工等不进存货的支出，
#         借 4001 挂 ProjectCostEntry 归集行、贷 2241；ADR-0007：垫付通道借力。
#         硬件不走此入口——先垫付采购入存货（1403/1405），再由"项目领用"命令借 4001）
PERSONAL_ADVANCE_DEBIT_ACCOUNTS = [
    ACCOUNTS_PAYABLE,  # 个人代付已确认的供应商应付款，清应付、不重复计入成本
    PAYROLL_PAYABLE,  # 个人代发工资
    ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, RAW_MATERIALS, INVENTORY_GOODS, FIXED_ASSETS, INTANGIBLE_ASSETS,  # 费用/资产（1403 原材料：个人垫付采购）
    PRODUCTION_COST,                                                                  # 项目成本归集（外包/人工挂行，不进存货）
    VAT_SMALL_SCALE, INCOME_TAX_PAYABLE, VAT_UNPAID, CITY_CONSTRUCTION_TAX_PAYABLE,  # 应交税费（个人垫付代缴税: 小规模增值税/所得税/未交增值税/城建税）
    EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE,                      # 教育费附加/地方教育附加
    OTHER_RECEIVABLES, TAX_LATE_FEE_EXPENSE,                          # 其他应收款(多缴税挂账)/营业外支出(滞纳金)
]


# 项目成本归集行（外包/人工）的贷方通道科目——按 ProjectCostChannel 取值，
# 不在调用点散写科目集合（ADR-0007/#165；护栏 G-31/G-33）。
# 2241 其他应付款不在这里：个人垫付付外包/人工走 POST /api/personal-advances
# （借方白名单已含 4001），那条线自己过 借 4001/贷 2241，归集行只引用其凭证，
# 同一笔支出不得被过两遍。
PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS = {
    ProjectCostChannel.PAYABLE: ACCOUNTS_PAYABLE,  # 无票付款挂账
    ProjectCostChannel.CASH: CASH_ON_HAND,         # 现金现结
    ProjectCostChannel.BANK: BANK_DEPOSITS,        # 银行现结（必填 bank_account_id）
    ProjectCostChannel.PAYROLL: PAYROLL_PAYABLE,   # 长期雇佣计提工资（代扣在发放环节）
}

# 归集行禁止引用的来源单据（防双重结转护栏二，ADR-0007/#165）：
#   sale_order / sale_order_reversal / sale_return —— 货物走销售线已由销售出库
#   自动结转 6401，再挂项目同一笔成本就记两遍；
#   expense —— 支出走费用线已进 6601/6602 等期间费用，同一单据只能走一条线（设计 §5.2 场景 2）。
PROJECT_COST_FORBIDDEN_SOURCE_TYPES = (
    EntityType.SALE_ORDER.value,
    f"{EntityType.SALE_ORDER.value}_reversal",
    EntityType.SALE_RETURN.value,
    EntityType.EXPENSE.value,
)

# 归集行「已自过账来源」表（#252）：这类单据自己就把成本过进了 4001 生产成本，
# 引用它们只能走各自的专用入口——通用通道（channel + source_type）不看这条，
# 会另建一张 借 4001 的凭证，同一笔支出计两遍。值 → 正确入口提示（入参名或端点）。
# 与 PROJECT_COST_FORBIDDEN_SOURCE_TYPES 是两种语义：那边禁止归集，这边必须换入口。
# 新增成员要同时给出入口提示，并在 project_commands 的过账分支上确认不会被绕开。
PROJECT_COST_SELF_POSTED_SOURCES = {
    EntityType.PERSONAL_ADVANCE.value: "personal_advance_id（POST /api/projects/cost-entries）",
    EntityType.PROJECT_ISSUE.value: "POST /api/projects/issues",
}

# ── 资料收件「业务类型 × 收付款方式」组合规则（#184）──
# 个人垫付是"老板替公司垫钱付给供应商"，落 2241 其他应付款；销售回款是"客户把钱给公司"。
# 两者方向相反：销售单标成个人垫付结算时不建收款单、不进银行，钱在系统里没有归属。
# 判据唯一入口——保存事实、预演校验、前端下拉三处都引用这里，新增限制只改本表。
INTAKE_BUSINESS_KIND_LABELS = {
    'purchase': '购入材料或商品',
    'sale': '销售商品或服务',
    EntityType.FIXED_ASSET.value: '购入自用设备',
    EntityType.EXPENSE.value: '费用支出',
}
# 业务类型合法值序列与校验 pattern：schema 与下拉都引用这里，不在别处抄成员
INTAKE_BUSINESS_KIND_VALUES = tuple(INTAKE_BUSINESS_KIND_LABELS)
INTAKE_BUSINESS_KIND_PATTERN = _enum_pattern(INTAKE_BUSINESS_KIND_VALUES)
INTAKE_SETTLEMENT_LABELS = {
    'unpaid': '尚未收付款',
    'company': '公司账户收付款',
    'personal': '个人垫付',
}
INTAKE_FORBIDDEN_SETTLEMENT_COMBINATIONS = frozenset({('sale', 'personal')})
# 每种业务类型可选的收付款方式（顺序沿用 INTAKE_SETTLEMENT_LABELS 的声明顺序）
INTAKE_SETTLEMENT_BY_BUSINESS_KIND = {
    kind: tuple(value for value in INTAKE_SETTLEMENT_LABELS
                if (kind, value) not in INTAKE_FORBIDDEN_SETTLEMENT_COMBINATIONS)
    for kind in INTAKE_BUSINESS_KIND_LABELS
}


# ── 中文标签映射（前端展示用）──
# 周期费用计划：金额性质与逐月判定状态的合法值与标签（/api/enums 下发）
RECURRING_AMOUNT_KIND_VALUES = ("confirmed", "estimated", "unknown")
RECURRING_AMOUNT_KIND_LABELS = {
    "confirmed": "已确认金额",
    "estimated": "估计金额",
    "unknown": "金额未知",
}

RECURRING_PERIOD_STATE_VALUES = ("not_applicable", "missing", "expense_linked")
RECURRING_PERIOD_STATE_LABELS = {
    "not_applicable": "本月不适用",
    "missing": "本月确认未发生",
    "expense_linked": "已落实费用",
}

# 银行对账聚合状态的合法值与中文标签（/api/enums 下发；前端状态词只从这里取）
BANK_RECONCILIATION_STATE_VALUES = (
    BankReconciliationState.NO_ACCOUNTS,
    BankReconciliationState.NOT_STARTED,
    BankReconciliationState.UNCONFIRMED,
    BankReconciliationState.CONFIRMED,
    BankReconciliationState.UNAVAILABLE,
)

BANK_RECONCILIATION_STATE_LABELS = {
    BankReconciliationState.NO_ACCOUNTS: "无适用银行账户",
    BankReconciliationState.NOT_STARTED: "未对账",
    BankReconciliationState.UNCONFIRMED: "有调节表未确认",
    BankReconciliationState.CONFIRMED: "已对账",
    BankReconciliationState.UNAVAILABLE: "读取失败",
}

# 报表页「核对结果」与独立核对的状态词表（/api/enums 下发；前端与助手只从这里取）
RECONCILIATION_CHECK_STATUS_LABELS = {
    ReconciliationCheckStatus.PASSED: "本次已核范围相符",
    ReconciliationCheckStatus.NEEDS_REVIEW: "待核",
    ReconciliationCheckStatus.DIFFERENCES: "有差异",
}

RECONCILIATION_ITEM_STATUS_LABELS = {
    ReconciliationItemStatus.DIFFERENCE: "已证实账务错误",
    ReconciliationItemStatus.PENDING_REVIEW: "分类待确认",
}

RECONCILIATION_DIRECTION_LABELS = {
    ReconciliationDirection.OVERSTATED: "多计",
    ReconciliationDirection.UNDERSTATED: "少计",
}

BUSINESS_RECONCILIATION_STATE_LABELS = {
    BusinessReconciliationState.VERIFIED_IN_SCOPE: "本次已核范围相符",
    BusinessReconciliationState.DIFFERENCES: "有差异",
    BusinessReconciliationState.NEEDS_REVIEW: "待核",
    BusinessReconciliationState.NOT_RUN: "未运行",
}

RECONCILIATION_ROW_STATE_LABELS = {
    ReconciliationRowState.BALANCED: "平衡",
    ReconciliationRowState.UNBALANCED: "不平衡",
    ReconciliationRowState.INDETERMINATE: "无法判定",
    ReconciliationRowState.CLOSED: "已月结",
    ReconciliationRowState.READY: "可结账",
    ReconciliationRowState.BLOCKED: "暂不能结账",
    ReconciliationRowState.UNAVAILABLE: "读取失败",
}

# 核对结果行的配色分组（前端 stateClass 只按这里取，不在界面另写集合）
RECONCILIATION_STATE_TONE_VALUES = {
    "good": [
        ReconciliationRowState.BALANCED,
        BusinessReconciliationState.VERIFIED_IN_SCOPE,
        BankReconciliationState.CONFIRMED,
        ReconciliationRowState.READY,
        ReconciliationRowState.CLOSED,
    ],
    "bad": [
        ReconciliationRowState.UNBALANCED,
        BusinessReconciliationState.DIFFERENCES,
        BankReconciliationState.UNCONFIRMED,
        ReconciliationRowState.BLOCKED,
        ReconciliationRowState.UNAVAILABLE,
    ],
}



# ── 增值税及附加税费申报表业务信息表（公告 2026 年第 24 号，2027-01-01 起）──
#
# 取值逐条照抄附件1「业务信息表」工作表的选项文字（101～107）。这张表采集的
# 是「纳税人自述的业务标签」，驱动税局端的简化定制服务；本系统不做动态表单生成，
# 只把标签存下来用于（a）判断某栏次是否适用（b）给缺口标注原因。
#
# 红线：这些标签**不得有默认值**。未采集就是未采集，默认「非汇总纳税」「内销业务」
# 会让缺口看起来像已确认的事实（单一真相源原则 §2.9）。唯一例外是 104 纳税人资格，
# 可从 TaxpayerTypeHistory 按属期推导，但必须标明来源。

# 101 办理事项
VAT_INFO_FILING_ITEM_VAT = "vat_declaration"
VAT_INFO_FILING_ITEM_PREPAY = "prepay"
VAT_INFO_FILING_ITEM_VALUES = (VAT_INFO_FILING_ITEM_VAT, VAT_INFO_FILING_ITEM_PREPAY)
VAT_INFO_FILING_ITEM_LABELS = {
    VAT_INFO_FILING_ITEM_VAT: "增值税及附加税费申报",
    VAT_INFO_FILING_ITEM_PREPAY: "预缴税款",
}
# 按期/按次纳税
VAT_INFO_FILING_FREQUENCY_PERIODIC = "periodic"
VAT_INFO_FILING_FREQUENCY_PER_OCCURRENCE = "per_occurrence"
VAT_INFO_FILING_FREQUENCY_VALUES = (
    VAT_INFO_FILING_FREQUENCY_PERIODIC, VAT_INFO_FILING_FREQUENCY_PER_OCCURRENCE)
VAT_INFO_FILING_FREQUENCY_LABELS = {
    VAT_INFO_FILING_FREQUENCY_PERIODIC: "按期纳税",
    VAT_INFO_FILING_FREQUENCY_PER_OCCURRENCE: "按次纳税",
}

# 102 申报类型
VAT_INFO_DECLARATION_TYPE_NORMAL = "normal"
VAT_INFO_DECLARATION_TYPE_CORRECTION_FULL = "correction_full"
VAT_INFO_DECLARATION_TYPE_CORRECTION_INCREMENTAL = "correction_incremental"
VAT_INFO_DECLARATION_TYPE_AUDIT_SELF_CHECK = "audit_self_check"
VAT_INFO_DECLARATION_TYPE_AUDIT_CASE = "audit_case"
VAT_INFO_DECLARATION_TYPE_TAX_ASSESSMENT = "tax_assessment"
VAT_INFO_DECLARATION_TYPE_RISK_RESPONSE = "risk_response"
VAT_INFO_DECLARATION_TYPE_INSPECTION_ADJUSTMENT = "inspection_adjustment"
VAT_INFO_DECLARATION_TYPE_VALUES = (
    VAT_INFO_DECLARATION_TYPE_NORMAL,
    VAT_INFO_DECLARATION_TYPE_CORRECTION_FULL,
    VAT_INFO_DECLARATION_TYPE_CORRECTION_INCREMENTAL,
    VAT_INFO_DECLARATION_TYPE_AUDIT_SELF_CHECK,
    VAT_INFO_DECLARATION_TYPE_AUDIT_CASE,
    VAT_INFO_DECLARATION_TYPE_TAX_ASSESSMENT,
    VAT_INFO_DECLARATION_TYPE_RISK_RESPONSE,
    VAT_INFO_DECLARATION_TYPE_INSPECTION_ADJUSTMENT,
)
VAT_INFO_DECLARATION_TYPE_LABELS = {
    VAT_INFO_DECLARATION_TYPE_NORMAL: "正常申报",
    VAT_INFO_DECLARATION_TYPE_CORRECTION_FULL: "更正申报（全量更正）",
    VAT_INFO_DECLARATION_TYPE_CORRECTION_INCREMENTAL: "更正申报（增量更正）",
    VAT_INFO_DECLARATION_TYPE_AUDIT_SELF_CHECK: "税务稽查-自查辅导",
    VAT_INFO_DECLARATION_TYPE_AUDIT_CASE: "税务稽查-立案检查",
    VAT_INFO_DECLARATION_TYPE_TAX_ASSESSMENT: "纳税评估",
    VAT_INFO_DECLARATION_TYPE_RISK_RESPONSE: "风险应对",
    VAT_INFO_DECLARATION_TYPE_INSPECTION_ADJUSTMENT: "检查调整",
}

# 103 增值税汇总纳税情况
VAT_INFO_CONSOLIDATION_NONE = "none"
VAT_INFO_CONSOLIDATION_HEADQUARTERS_CROSS_PROVINCE = "headquarters_cross_province"
VAT_INFO_CONSOLIDATION_HEADQUARTERS_IN_PROVINCE = "headquarters_in_province"
VAT_INFO_CONSOLIDATION_BRANCH_CROSS_PROVINCE = "branch_cross_province"
VAT_INFO_CONSOLIDATION_BRANCH_IN_PROVINCE = "branch_in_province"
VAT_INFO_CONSOLIDATION_VALUES = (
    VAT_INFO_CONSOLIDATION_NONE,
    VAT_INFO_CONSOLIDATION_HEADQUARTERS_CROSS_PROVINCE,
    VAT_INFO_CONSOLIDATION_HEADQUARTERS_IN_PROVINCE,
    VAT_INFO_CONSOLIDATION_BRANCH_CROSS_PROVINCE,
    VAT_INFO_CONSOLIDATION_BRANCH_IN_PROVINCE,
)
VAT_INFO_CONSOLIDATION_LABELS = {
    VAT_INFO_CONSOLIDATION_NONE: "非汇总纳税",
    VAT_INFO_CONSOLIDATION_HEADQUARTERS_CROSS_PROVINCE: "总机构（跨省）",
    VAT_INFO_CONSOLIDATION_HEADQUARTERS_IN_PROVINCE: "总机构（省内）",
    VAT_INFO_CONSOLIDATION_BRANCH_CROSS_PROVINCE: "分支机构（跨省）",
    VAT_INFO_CONSOLIDATION_BRANCH_IN_PROVINCE: "分支机构（省内）",
}

# 105 业务类型
VAT_INFO_BUSINESS_DOMESTIC = "domestic"
VAT_INFO_BUSINESS_EXPORT = "export"
VAT_INFO_BUSINESS_EXPORT_DUTY_FREE_REFUND = "export_duty_free_refund"
VAT_INFO_BUSINESS_EXPORT_DUTY_REFUND = "export_duty_refund"
VAT_INFO_BUSINESS_EXPORT_EXEMPT = "export_exempt"
VAT_INFO_BUSINESS_EXPORT_TAXABLE = "export_taxable"
VAT_INFO_BUSINESS_REFINED_OIL_RETAIL = "refined_oil_retail"
VAT_INFO_BUSINESS_LONG_TERM_ASSET_ADJUSTMENT = "long_term_asset_adjustment"
VAT_INFO_BUSINESS_AGRI_PRODUCT_VERIFIED_DEDUCTION = "agri_product_verified_deduction"
VAT_INFO_BUSINESS_AGRI_PRODUCT_INVOICE_DEDUCTION = "agri_product_invoice_deduction"
VAT_INFO_BUSINESS_UNINVOICED_SALES = "uninvoiced_sales"
VAT_INFO_BUSINESS_NON_TAXABLE = "non_taxable"
VAT_INFO_BUSINESS_TYPE_VALUES = (
    VAT_INFO_BUSINESS_DOMESTIC,
    VAT_INFO_BUSINESS_EXPORT,
    VAT_INFO_BUSINESS_EXPORT_DUTY_FREE_REFUND,
    VAT_INFO_BUSINESS_EXPORT_DUTY_REFUND,
    VAT_INFO_BUSINESS_EXPORT_EXEMPT,
    VAT_INFO_BUSINESS_EXPORT_TAXABLE,
    VAT_INFO_BUSINESS_REFINED_OIL_RETAIL,
    VAT_INFO_BUSINESS_LONG_TERM_ASSET_ADJUSTMENT,
    VAT_INFO_BUSINESS_AGRI_PRODUCT_VERIFIED_DEDUCTION,
    VAT_INFO_BUSINESS_AGRI_PRODUCT_INVOICE_DEDUCTION,
    VAT_INFO_BUSINESS_UNINVOICED_SALES,
    VAT_INFO_BUSINESS_NON_TAXABLE,
)
VAT_INFO_BUSINESS_TYPE_LABELS = {
    VAT_INFO_BUSINESS_DOMESTIC: "内销业务",
    VAT_INFO_BUSINESS_EXPORT: "出口业务",
    VAT_INFO_BUSINESS_EXPORT_DUTY_FREE_REFUND: "出口免抵退税业务",
    VAT_INFO_BUSINESS_EXPORT_DUTY_REFUND: "出口免退税业务",
    VAT_INFO_BUSINESS_EXPORT_EXEMPT: "出口免税业务",
    VAT_INFO_BUSINESS_EXPORT_TAXABLE: "出口征税业务",
    VAT_INFO_BUSINESS_REFINED_OIL_RETAIL: "成品油零售业务",
    VAT_INFO_BUSINESS_LONG_TERM_ASSET_ADJUSTMENT: "长期资产调整",
    VAT_INFO_BUSINESS_AGRI_PRODUCT_VERIFIED_DEDUCTION: "农产品进项税额核定扣除",
    VAT_INFO_BUSINESS_AGRI_PRODUCT_INVOICE_DEDUCTION: "农产品进项税额凭票抵扣",
    VAT_INFO_BUSINESS_UNINVOICED_SALES: "未开具发票销售业务",
    VAT_INFO_BUSINESS_NON_TAXABLE: "非应税交易",
}

# 106 特殊纳税人类型
VAT_INFO_SPECIAL_POWER = "power"
VAT_INFO_SPECIAL_POSTAL = "postal"
VAT_INFO_SPECIAL_TELECOM = "telecom"
VAT_INFO_SPECIAL_RAILWAY = "railway"
VAT_INFO_SPECIAL_AVIATION = "aviation"
VAT_INFO_SPECIAL_OIL_GAS_FIELD = "oil_gas_field"
VAT_INFO_SPECIAL_STATE_GRAIN = "state_grain"
VAT_INFO_SPECIAL_USED_CAR_DEALER = "used_car_dealer"
VAT_INFO_SPECIAL_MOTOR_VEHICLE_DEALER = "motor_vehicle_dealer"
VAT_INFO_SPECIAL_HOUSING_LEASE = "housing_lease"
VAT_INFO_SPECIAL_INTERNET_PLATFORM = "internet_platform"
VAT_INFO_SPECIAL_INTERNET_PLATFORM_OPERATOR = "internet_platform_operator"
VAT_INFO_SPECIAL_TAXPAYER_VALUES = (
    VAT_INFO_SPECIAL_POWER,
    VAT_INFO_SPECIAL_POSTAL,
    VAT_INFO_SPECIAL_TELECOM,
    VAT_INFO_SPECIAL_RAILWAY,
    VAT_INFO_SPECIAL_AVIATION,
    VAT_INFO_SPECIAL_OIL_GAS_FIELD,
    VAT_INFO_SPECIAL_STATE_GRAIN,
    VAT_INFO_SPECIAL_USED_CAR_DEALER,
    VAT_INFO_SPECIAL_MOTOR_VEHICLE_DEALER,
    VAT_INFO_SPECIAL_HOUSING_LEASE,
    VAT_INFO_SPECIAL_INTERNET_PLATFORM,
    VAT_INFO_SPECIAL_INTERNET_PLATFORM_OPERATOR,
)
VAT_INFO_SPECIAL_TAXPAYER_LABELS = {
    VAT_INFO_SPECIAL_POWER: "电力企业",
    VAT_INFO_SPECIAL_POSTAL: "邮政企业",
    VAT_INFO_SPECIAL_TELECOM: "电信企业",
    VAT_INFO_SPECIAL_RAILWAY: "铁路运输企业",
    VAT_INFO_SPECIAL_AVIATION: "航空运输企业",
    VAT_INFO_SPECIAL_OIL_GAS_FIELD: "油气田企业",
    VAT_INFO_SPECIAL_STATE_GRAIN: "国有粮食购销企业",
    VAT_INFO_SPECIAL_USED_CAR_DEALER: "二手车经销企业",
    VAT_INFO_SPECIAL_MOTOR_VEHICLE_DEALER: "机动车销售企业",
    VAT_INFO_SPECIAL_HOUSING_LEASE: "住房租赁企业",
    VAT_INFO_SPECIAL_INTERNET_PLATFORM: "互联网平台企业",
    VAT_INFO_SPECIAL_INTERNET_PLATFORM_OPERATOR: "互联网平台内经营者",
}

# 107 适用政策类型
VAT_INFO_POLICY_EXEMPT = "exempt"
VAT_INFO_POLICY_REDUCED = "reduced"
VAT_INFO_POLICY_IMMEDIATE_REFUND = "immediate_refund"
VAT_INFO_POLICY_DEDUCTION = "deduction"
VAT_INFO_POLICY_SIMPLIFIED = "simplified"
VAT_INFO_POLICY_ADDITIONAL_DEDUCTION = "additional_deduction"
VAT_INFO_POLICY_TYPE_VALUES = (
    VAT_INFO_POLICY_EXEMPT,
    VAT_INFO_POLICY_REDUCED,
    VAT_INFO_POLICY_IMMEDIATE_REFUND,
    VAT_INFO_POLICY_DEDUCTION,
    VAT_INFO_POLICY_SIMPLIFIED,
    VAT_INFO_POLICY_ADDITIONAL_DEDUCTION,
)
VAT_INFO_POLICY_TYPE_LABELS = {
    VAT_INFO_POLICY_EXEMPT: "免税项目",
    VAT_INFO_POLICY_REDUCED: "减税项目",
    VAT_INFO_POLICY_IMMEDIATE_REFUND: "即征即退项目",
    VAT_INFO_POLICY_DEDUCTION: "扣除项目",
    VAT_INFO_POLICY_SIMPLIFIED: "简易计税方法",
    VAT_INFO_POLICY_ADDITIONAL_DEDUCTION: "加计抵减",
}

ENUM_LABELS = {
    "order_status": {
        OrderStatus.PENDING: "待处理",
        OrderStatus.COMPLETED: "已完成",
        OrderStatus.CANCELLED: "已取消",
        OrderStatus.SUSPENDED: "挂起（未来日期）",
    },
    "payment_status": {
        PaymentStatus.PAID: "已支付",
        PaymentStatus.UNPAID: "未支付",
        PaymentStatus.PENDING: "待确认",
        PaymentStatus.PARTIAL: "部分支付",
        PaymentStatus.NEEDS_REVIEW: "待核",
    },
    "payment_method": {
        PaymentMethod.COMPANY: "公司",
        PaymentMethod.PRIVATE_ADVANCE: "个人垫付",
    },
    # 采购用途：落哪个存货科目由 domain/purchase_purpose.py 的映射回答，标签不写科目编号
    "purchase_purpose": {
        PurchasePurpose.MATERIALS: "材料（维修/生产用）",
        PurchasePurpose.RESALE: "商品（转售）",
    },
    "purchase_deduction_status": {
        PURCHASE_DEDUCTION_NOT_DEDUCTIBLE: "不可抵扣",
    },
    "invoice_status": {
        InvoiceStatus.INVOICED: "已开",
        InvoiceStatus.NOT_INVOICED: "未开",
        InvoiceStatus.NOT_NEEDED: "不需开",
    },
    "invoice_direction": {
        InvoiceDirection.IN: "进项",
        InvoiceDirection.OUT: "销项",
    },
    "invoice_type": {
        InvoiceType.ORDINARY: "普通发票",
        InvoiceType.SPECIAL: "专用发票",
    },
    "certification_status": {
        CertificationStatus.PENDING: "待认证",
        CertificationStatus.CERTIFIED: "已认证",
        CertificationStatus.N_A: "不适用",
    },
    "flow_category": {
        FlowCategory.OPERATING: "经营活动",
        FlowCategory.INVESTING: "投资活动",
        FlowCategory.FINANCING: "筹资活动",
    },
    "taxpayer_type": {
        TaxpayerType.SMALL_SCALE: "小规模纳税人",
        TaxpayerType.GENERAL: "一般纳税人",
        TaxpayerType.SMALL_MICRO: "小型微利企业",
    },
    "taxpayer_identity_confirmation_status": {
        TaxpayerIdentityConfirmationStatus.UNCONFIRMED: "待确认",
        TaxpayerIdentityConfirmationStatus.CONFIRMED: "已确认",
    },
    "urban_tax_rate_tier": {
        UrbanTaxRateTier.CITY: "市区（7%）",
        UrbanTaxRateTier.COUNTY: "县城、镇（5%）",
        UrbanTaxRateTier.OTHER: "其他地区（1%）",
    },
    "account_kind": ACCOUNT_KIND_LABELS,
    "income_tax_method": {
        IncomeTaxMethod.DEEMED: "核定征收",
        IncomeTaxMethod.AUDIT: "查账征收",
        IncomeTaxMethod.UNSET: "未定",
    },
    "vat_filing_cycle": {
        VatFilingCycle.MONTHLY: "按月申报",
        VatFilingCycle.QUARTERLY: "按季申报",
    },
    "order_type": {
        OrderType.RETAIL: "零售",
    },
    "order_cancel_cash_handling": {
        OrderCancelCashHandling.REJECT: "仍拒绝（默认）",
        OrderCancelCashHandling.REFUND: "已实际退款（同时冲销关联收付款）",
    },
    "personal_transaction_type": {
        "income": "收入",
        EntityType.EXPENSE.value: "支出",
    },
    "personal_advance_status": {
        PersonalAdvanceStatus.UNPAID: "未偿还",
        PersonalAdvanceStatus.PARTIAL: "部分偿还",
        PersonalAdvanceStatus.PAID: "已还清",
    },
    "repayment_allocation_status": {
        RepaymentAllocationStatus.PENDING: "待分配",
        RepaymentAllocationStatus.ALLOCATED: "已分配",
    },
    "project_status": {
        ProjectStatus.ACTIVE: "进行中",
        ProjectStatus.CLOSED: "已关闭",
    },
    "project_cost_entry_type": {
        ProjectCostEntryType.ISSUE_MATERIALS: "领用材料",
        ProjectCostEntryType.OUTSOURCE_SERVICES: "外包服务",
        ProjectCostEntryType.LABOR: "人工",
        ProjectCostEntryType.HARDWARE_NO_INVOICE: "无票硬件（明细待核）",
    },
    "project_cost_channel": {
        ProjectCostChannel.PAYABLE: "挂应付账款",
        ProjectCostChannel.CASH: "现金支付",
        ProjectCostChannel.BANK: "银行转账",
        ProjectCostChannel.PAYROLL: "计提工资",
    },
    "project_cost_transfer_status": {
        ProjectCostTransferStatus.POSTED: "已结转",
        ProjectCostTransferStatus.REVERSED: "已红冲",
    },
    "labor_engagement": {
        LaborEngagement.ONE_OFF: "一次性劳务",
        LaborEngagement.LONG_TERM: "长期雇佣",
        LaborEngagement.PENDING: "用工性质待核",
    },
    "qualification_caliber": {
        QualificationCaliber.PREPAYMENT: "季度预缴",
        QualificationCaliber.ANNUAL: "年度汇算清缴",
    },
    "qualification_status": {
        QualificationStatus.QUALIFIED: "已核实符合",
        QualificationStatus.DISQUALIFIED: "已核实不符合",
        QualificationStatus.PENDING_REVIEW: "待核",
    },
    "intake_business_kind": INTAKE_BUSINESS_KIND_LABELS,
    "intake_settlement": INTAKE_SETTLEMENT_LABELS,
    "source_ref_types": SOURCE_REF_TYPE_LABELS,
    # 银行对账聚合状态（月结预检下发）：前端只按值取标签，不抄第二份状态清单
    "bank_reconciliation_state": BANK_RECONCILIATION_STATE_LABELS,
    "reconciliation_check_status": RECONCILIATION_CHECK_STATUS_LABELS,
    "reconciliation_item_status": RECONCILIATION_ITEM_STATUS_LABELS,
    "reconciliation_direction": RECONCILIATION_DIRECTION_LABELS,
    "business_reconciliation_state": BUSINESS_RECONCILIATION_STATE_LABELS,
    "reconciliation_row_state": RECONCILIATION_ROW_STATE_LABELS,
    "recurring_amount_kind": RECURRING_AMOUNT_KIND_LABELS,
    "recurring_period_state": RECURRING_PERIOD_STATE_LABELS,
    "evidence_source_type": EVIDENCE_SOURCE_TYPE_LABELS,
    "bank_balance_status": BANK_BALANCE_STATUS_LABELS,
    "payment_tax_type": PAYMENT_TAX_TYPE_LABELS,
    "knowledge_tax_type": KNOWLEDGE_TAX_TYPE_LABELS,
    "knowledge_target_type": KNOWLEDGE_TARGET_TYPE_LABELS,
    # 增值税业务信息表标签
    "vat_info_filing_item": VAT_INFO_FILING_ITEM_LABELS,
    "vat_info_filing_frequency": VAT_INFO_FILING_FREQUENCY_LABELS,
    "vat_info_declaration_type": VAT_INFO_DECLARATION_TYPE_LABELS,
    "vat_info_consolidation": VAT_INFO_CONSOLIDATION_LABELS,
    "vat_info_business_type": VAT_INFO_BUSINESS_TYPE_LABELS,
    "vat_info_special_taxpayer": VAT_INFO_SPECIAL_TAXPAYER_LABELS,
    "vat_info_policy_type": VAT_INFO_POLICY_TYPE_LABELS,
}


INVENTORY_DISPOSITIONS_BY_DIRECTION = {
    "gain":("gain",),
    "loss":("management","compensation","abnormal"),
}
INVENTORY_DISPOSITION_LABELS={"gain":"盘盈转销","management":"管理责任/正常损耗",
    "compensation":"责任人或保险赔偿","abnormal":"非常损失"}
# Purpose labels are contextual: "resale" means different things for sales and purchases.
ENUM_LABELS["intake_sale_purpose"] = {
    IntakeBusinessPurpose.RESALE: "销售商品", IntakeBusinessPurpose.SERVICE: "维修等服务",
}
ENUM_LABELS["intake_fixed_asset_purpose"] = {
    IntakeBusinessPurpose.SELF_USE: "公司自用固定资产",
}
ENUM_LABELS["intake_expense_purpose"] = {IntakeBusinessPurpose.EXPENSE: "已经发生的费用"}
ENUM_LABELS["intake_business_status"] = {
    IntakeBusinessStatus.DRAFT: "已保存事实，尚未入账",
    IntakeBusinessStatus.PREVIEWED: "预演已就绪，尚未入账",
    IntakeBusinessStatus.EXECUTING: "正在执行入账，结果待核对",
    IntakeBusinessStatus.FAILED: "处理失败，尚未入账",
    IntakeBusinessStatus.EXECUTED: "已执行入账",
}
ENUM_LABELS["report_explanation_status"] = {
    ReportExplanationStatus.DRAFT: "草稿",
    ReportExplanationStatus.CONFIRMED: "已确认",
    ReportExplanationStatus.ARCHIVED: "已归档",
}
ENUM_LABELS["inventory_disposition"]=INVENTORY_DISPOSITION_LABELS
ENUM_LABELS["gain_account_code"]={entry[0]:entry[1] for entry in CHART_OF_ACCOUNTS if entry[0] in GAIN_ACCOUNT_CODES}
ENUM_LABELS["gain_account_codes"]=ENUM_LABELS["gain_account_code"]

# ── 枚举导出映射（供 /api/enums 使用）──
ALL_ENUMS = {
    "intake_business_status": _enum_values(IntakeBusinessStatus),
    "report_explanation_status": _enum_values(ReportExplanationStatus),
    "expense_categories": EXPENSE_CATEGORIES,
    "expense_functional_categories": EXPENSE_FUNCTIONAL_CATEGORIES,
    "intake_excluded_expense_categories": INTAKE_EXCLUDED_EXPENSE_CATEGORIES,
    "depreciation_methods": DEPRECIATION_METHODS,
    "asset_status": ASSET_STATUS,
    "active_asset_status": ACTIVE_ASSET_STATUSES,
    "intangible_asset_status": INTANGIBLE_ASSET_STATUS,
    "asset_categories": ASSET_CATEGORIES,
    "intangible_asset_categories": INTANGIBLE_ASSET_CATEGORIES,
    "personal_expense_categories": PERSONAL_EXPENSE_CATEGORIES,
    "personal_income_categories": PERSONAL_INCOME_CATEGORIES,
    "order_status": ORDER_STATUS_VALUES,
    "order_cancel_cash_handling": ORDER_CANCEL_CASH_HANDLING_VALUES,
    "payment_status": PAYMENT_STATUS_VALUES,
    "no_invoice_sale_initial_payment_statuses": NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES,
    # 待收子集（未收款 + 部分收款）：前端收款参考取这里拼查询参数，不在界面抄字面量
    "pending_receipt_payment_status": PENDING_RECEIPT_PAYMENT_STATUSES,
    "payment_method": PAYMENT_METHOD_VALUES,
    # 采购用途值集（#314）：无票采购/发票驱动共用，前端下拉从这里取，不抄映射
    "purchase_purpose": PURCHASE_PURPOSE_VALUES,
    # 进项抵扣状态值集（#316）：前端扣除状态列取标签，不在界面抄值
    "purchase_deduction_status": PURCHASE_DEDUCTION_STATUS_VALUES,
    # 收件业务事实的用途子集（按业务类型取值）：purchase 支走 purchase_purpose，不重复下发
    "intake_purpose_by_business_kind": {
        "sale": list(INTAKE_SALE_PURPOSE_VALUES),
        "fixed_asset": list(INTAKE_FIXED_ASSET_PURPOSE_VALUES),
        "expense": list(INTAKE_EXPENSE_PURPOSE_VALUES),
    },
    # 收款方式与付款方式同域（PaymentMethod）：422 合法值提示从这里取清单（Error-AP8）
    "receipt_method": PAYMENT_METHOD_VALUES,
    "invoice_direction": INVOICE_DIRECTION_VALUES,
    "invoice_review_status": INVOICE_REVIEW_STATUS_VALUES,
    "invoice_type": INVOICE_TYPE_VALUES,
    "certification_status": CERTIFICATION_STATUS_VALUES,
    "invoice_status": INVOICE_STATUS_VALUES,
    "flow_category": FLOW_CATEGORY_VALUES,
    "transaction_type": TRANSACTION_TYPE_VALUES,
    "personal_transaction_type": PERSONAL_TRANSACTION_TYPES,
    "taxpayer_type": TAXPAYER_TYPE_VALUES,
    "taxpayer_identity_confirmation_status": TAXPAYER_IDENTITY_CONFIRMATION_STATUS_VALUES,
    # 建账身份子集：注册页下拉只给这两个（small_micro 是优惠资格，不是建账身份）
    "account_setup_taxpayer_type": ACCOUNT_SETUP_TAXPAYER_TYPES,
    "urban_tax_rate_tier": URBAN_TAX_RATE_TIER_VALUES,
    "account_kind": ACCOUNT_KIND_VALUES,
    "income_tax_method": INCOME_TAX_METHOD_VALUES,
    "vat_filing_cycle": VAT_FILING_CYCLE_VALUES,
    "order_type": ORDER_TYPE_VALUES,
    "personal_advance_status": PERSONAL_ADVANCE_STATUS_VALUES,
    "personal_advance_debit_accounts": PERSONAL_ADVANCE_DEBIT_ACCOUNTS,
    "invoice_link_order_types": INVOICE_LINK_ORDER_TYPE_VALUES,
    "order_action": ORDER_ACTION_VALUES,
    "gain_account_codes": GAIN_ACCOUNT_CODES,
    "inventory_dispositions_by_direction":INVENTORY_DISPOSITIONS_BY_DIRECTION,
    "inventory_account_codes": INVENTORY_ACCOUNT_CODES,
    # 现金流水的对方科目：全账套科目（分类按它派生，前端下拉同源）
    "cash_flow_counter_accounts": tuple(entry[0] for entry in CHART_OF_ACCOUNTS),
    "project_status": PROJECT_STATUS_VALUES,
    "project_cost_entry_type": PROJECT_COST_ENTRY_TYPE_VALUES,
    "project_cost_channel": PROJECT_COST_CHANNEL_VALUES,
    "project_cost_transfer_status": PROJECT_COST_TRANSFER_STATUS_VALUES,
    "labor_engagement": LABOR_ENGAGEMENT_VALUES,
    "labor_engagement_confirmed": LABOR_ENGAGEMENT_CONFIRMED_VALUES,
    "qualification_caliber": QUALIFICATION_CALIBER_VALUES,
    "qualification_status": QUALIFICATION_STATUS_VALUES,
    "asset_input_units": ASSET_INPUT_UNIT_VALUES,
    "project_cost_credit_accounts": tuple(PROJECT_COST_CHANNEL_CREDIT_ACCOUNTS.values()),
    # 来源引用类型合法值（#210）：单据族由 EntityType 派生 + 报表族由 ReportSourceKind 派生，
    # 接口校验 pattern 与界面标签都取自这里，不在别处抄第二份清单（#212）。
    "source_ref_types": SOURCE_REF_TYPE_VALUES,
    # 报表来源核验状态，前端只消费同一权威值集。
    "report_verification": _enum_values(ReportVerification),
    # 资料收件下拉：按业务类型给出可选收付款方式（#184，前端不抄组合规则）
    "intake_settlement_by_business_kind": {
        kind: list(values) for kind, values in INTAKE_SETTLEMENT_BY_BUSINESS_KIND.items()},
    # 银行对账聚合状态（月结预检下发）：前端只按值取标签，不抄第二份状态清单
    "bank_reconciliation_state": BANK_RECONCILIATION_STATE_VALUES,
    # 核对结果状态词表（独立核对/报表页/月结/助手共用）：值与标签只从这里取
    "reconciliation_check_status": RECONCILIATION_CHECK_STATUS_VALUES,
    "reconciliation_item_status": RECONCILIATION_ITEM_STATUS_VALUES,
    "reconciliation_direction": RECONCILIATION_DIRECTION_VALUES,
    "business_reconciliation_state": BUSINESS_RECONCILIATION_STATE_VALUES,
    "reconciliation_row_state": RECONCILIATION_ROW_STATE_VALUES,
    "reconciliation_state_tone": RECONCILIATION_STATE_TONE_VALUES,
    # 周期费用计划：金额性质与逐月判定状态（前端下拉与状态词只从这里取）
    "recurring_amount_kind": RECURRING_AMOUNT_KIND_VALUES,
    "recurring_period_state": RECURRING_PERIOD_STATE_VALUES,
    # 证据录入方式：人工事实与银行余额依据共用，前端下拉从这里取
    "evidence_source_type": EVIDENCE_SOURCE_TYPE_VALUES,
    # 银行逐笔余额的读侧计算状态：界面按状态显示「未核实」，不把未知折成 0
    "bank_balance_status": BANK_BALANCE_STATUS_VALUES,
    # 缴款/申报税种（Payment.tax_type、报表证据的 tax_type）：界面标签与下拉都从这里取
    "payment_tax_type": PAYMENT_TAX_TYPE_VALUES,
    # 申报状态派生的适用税种子集（iit 走代扣不走申报，不在内）
    "declaration_tax_type": DECLARATION_TAX_TYPE_VALUES,
    # 知识规则税种目标（taxes.yaml 的 target_key）：与缴款税种是两个维度，不合并
    "knowledge_tax_type": KNOWLEDGE_TAX_TYPE_VALUES,
    # 知识规则目标类型：页面分组与标签只从这里取
    "knowledge_target_type": KNOWLEDGE_TARGET_TYPE_VALUES,
    # 增值税业务信息表（公告 2026 年第 24 号，2027-01-01 起）：前端下拉只接这里
    "vat_info_filing_item": VAT_INFO_FILING_ITEM_VALUES,
    "vat_info_filing_frequency": VAT_INFO_FILING_FREQUENCY_VALUES,
    "vat_info_declaration_type": VAT_INFO_DECLARATION_TYPE_VALUES,
    "vat_info_consolidation": VAT_INFO_CONSOLIDATION_VALUES,
    "vat_info_business_type": VAT_INFO_BUSINESS_TYPE_VALUES,
    "vat_info_special_taxpayer": VAT_INFO_SPECIAL_TAXPAYER_VALUES,
    "vat_info_policy_type": VAT_INFO_POLICY_TYPE_VALUES,
}

# 字段名 → ALL_ENUMS key：HTTP 422 校验错误与 MCP get_enums 共用这一份。
# 助手常按字段名问合法值（如 functional_category），这里给它同一个答案，
# 不再要求它先知道枚举组的命名。只放跨接口含义唯一的字段；同名字段含义不同的
# 由调用方按路径覆盖（见 main.FIELD_ENUM_MAP_BY_PATH）。
FIELD_ENUM_ALIASES = {
    "direction": "invoice_direction",
    "invoice_type": "invoice_type",
    "certification_status": "certification_status",
    "payment_method": "payment_method",
    "receipt_method": "receipt_method",
    "payment_status": "payment_status",
    "flow_category": "flow_category",
    "functional_category": "expense_functional_categories",
    "depreciation_method": "depreciation_methods",
    "asset_status": "asset_status",
    "gain_account_code": "gain_account_codes",
    "inventory_account_code": "inventory_account_codes",
}

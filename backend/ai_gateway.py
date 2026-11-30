from __future__ import annotations

from errors import BusinessError, ErrorCode
import contextvars

_gateway_authorized = contextvars.ContextVar('_gateway_authorized', default=False)

"""AI 接口网关 — 规范接口白名单 + 403 硬拦截

约束 AI Agent 只能调用"规范接口"，杜绝过度开发带来的多入口混乱：
  - 同一业务能力的增/改/删，对 AI 只暴露 1 个规范端点（如发票创建只走 /quick）。
  - 变体端点（已被合并的 /with-fixed-asset 等）对 AI 不再可调用。

拦截规则：
  - GET / HEAD：查询全部放行
  - 写操作（POST/PUT/DELETE/PATCH）：
    · 无 X-Operator 头 → 403（curl 直调直接拒绝）
    · X-Operator: user → 全部放行（前端正常操作）
    · X-Operator: ai → 白名单校验：命中放行（带 state_after 包装）；否则 403

设计意图：X-Operator 只作 AIGateway 的通道判定（user/ai），不再参与身份认定；
身份一律来自 Bearer 令牌。前端发 user，AI Agent 设 ai 走白名单；
脚本/curl 不设头时写操作直接 403。

白名单 AI_CAPABILITIES 是"唯一真相源"，同时驱动：
  - 本中间件的放行判断
  - GET /api/_ai/capabilities 发现接口的返回内容

设计参考 confirm_middleware.py 的 ASGI 中间件模式。
"""

import re
import json
import logging
from dataclasses import dataclass, field
from typing import Optional
import models
from operation_result import EntityType

logger = logging.getLogger("inventory")


# ── 规范接口表（唯一真相源）──────────────────────────────

@dataclass
class Capability:
    """一个对 AI 开放的规范写接口"""
    method: str
    path: str                      # 可含 {id} 占位符，匹配时按段比对
    desc: str
    canonical: bool         # 是否为该能力的规范入口（False 表示仅记录，不放行）
    replaces: list[str]  # 该接口取代的旧/变体端点
    params_hint: str = ""          # 入参提示（字段说明）


# 路径按段规范化：{xxx} 占位符统一匹配任意单段
def _compile(path: str) -> re.Pattern:
    # 将 /{id} 形式的段转为正则 \d+（路径参数都是 int id）
    segs = []
    for seg in path.strip("/").split("/"):
        if seg.startswith("{") and seg.endswith("}"):
            segs.append(r"[^/]+")
        else:
            segs.append(re.escape(seg))
    return re.compile(r"^/" + "/".join(segs) + r"/?$")


# ── AI 规范写接口白名单 ─────────────────────────────────
# 原则：每个实体的增/改/删对 AI 只暴露 1 个规范入口。
# 新能力优先作为现有规范端点的可选字段（如 fixed_asset 嵌套对象），而非新增并行端点。
AI_CAPABILITIES: list[Capability] = [
    # ── 商品 / 合作伙伴 ──
    Capability("POST",   "/api/products",            "创建商品", params_hint="name,sku,unit,purchase_price,sale_price,min_stock,track_inventory,initial_stock; sku 必填且同账本唯一; initial_stock>0 时必填 initial_stock_date(YYYY-MM-DD); 可选 category,description", canonical=True, replaces=[]),
    Capability("PUT",    "/api/products/{id}",       "更新商品", params_hint="可部分更新", canonical=True, replaces=[]),
    Capability("POST",   "/api/suppliers",           "创建供应商", params_hint="name; 可选 tax_id(同账本唯一),contact,phone,address,notes; confirm_duplicate_name 必填：先传 false，遇 409 PARTNER_NAME_SUSPECTED_DUPLICATE 由用户确认后再传 true 重试", canonical=True, replaces=[]),
    Capability("POST",   "/api/customers",           "创建客户", params_hint="name; 可选 tax_id(同账本唯一),contact,phone,address,notes; confirm_duplicate_name 必填：先传 false，遇 409 PARTNER_NAME_SUSPECTED_DUPLICATE 由用户确认后再传 true 重试", canonical=True, replaces=[]),
    Capability("PUT",    "/api/suppliers/{id}",      "更新供应商", canonical=True, replaces=[]),
    Capability("PUT",    "/api/customers/{id}",      "更新客户", canonical=True, replaces=[]),
    # ── 资料收件：上传只生成草稿，不自动记账 ──
    Capability("POST",   "/api/intakes/upload",      "上传发票原件并创建收件草稿", params_hint="multipart/form-data: file", canonical=True, replaces=[]),
    Capability("PATCH",  "/api/intakes/{id}",        "补全收件票面草稿或关联已有发票，不自动记账", canonical=True, replaces=[]),
    # ── 采购 / 销售 ──
    Capability("POST",   "/api/purchases/no-invoice",
               "无票采购入库（个体户/小规模常见）：按实际成交金额计入存货成本，不生成发票、不产生进项税；"
               "同一 idempotency_key 重复提交返回原采购单，不重复入库或过账",
               params_hint="supplier_id,business_date(YYYY-MM-DD),payment_method(company/private_advance),"
                           "payment_status(unpaid/partial/paid),purpose(materials/resale),"
                           "items[{product_id,quantity,unit_price}],idempotency_key(必填); 可选 evidence,notes。"
                           "只收实物商品（track_inventory=True），服务类走费用或项目归集；不带任何票面税额字段",
               canonical=True, replaces=[]),
    Capability("PUT",    "/api/purchases/{id}",      "更新采购单（含付款状态）", canonical=True, replaces=[]),
    Capability("POST",   "/api/purchases/{id}/cancel", "取消采购单（冲红凭证+回退库存，保留审计轨迹）", canonical=True, replaces=[]),
    Capability("POST",   "/api/purchases/{id}/return", "采购退货（部分冲红+库存退回，支持多次部分退货）", params_hint="return_date,reason,items[{product_id,quantity}]", canonical=True, replaces=[]),
    Capability("POST",   "/api/sales/no-invoice",
               "无票销售（个体户/小规模常见）：按实际成交含税金额确认收入并价税分离，不生成发票、不写票号；"
               "同一 idempotency_key 重复提交返回原销售单，不重复出库或过账",
               params_hint="business_date(YYYY-MM-DD),payment_status(unpaid/partial/paid),"
                           "items[{product_id,quantity,gross_unit_price}],idempotency_key(必填); "
                           "可选 customer_id(空=散客),tax_rate(小规模不填，按政策征收率；一般纳税人必填),evidence,notes。"
                           "gross_unit_price 是顾客实付的含税单价；不带 invoice_no/tax_amount 字段",
               canonical=True, replaces=[]),
    Capability("PUT",    "/api/sales/{id}",          "更新销售单（含付款状态）", canonical=True, replaces=[]),
    Capability("POST",   "/api/sales/{id}/cancel",   "取消销售单（冲红凭证+回退库存，保留审计轨迹）", canonical=True, replaces=[]),
    Capability("POST",   "/api/sales/{id}/return",   "销售退货（部分冲红+库存回补，支持多次部分退货）", params_hint="return_date,reason,items[{product_id,quantity}]", canonical=True, replaces=[]),
    # ── 发票（创建对 AI 只走 /quick，变体已合并）──
    Capability(
        "POST", "/api/invoices/quick", "AI 快捷录发票（规范入口，支持 fixed_asset 嵌套对象）",
        replaces=["POST /api/invoices", "POST /api/invoices/with-fixed-asset"],
        params_hint="invoice_no,direction,invoice_type,is_red_invoice(红字发票传 true),amount_with_tax,tax_amount(必须手动填写、系统不推导，红字为负),tax_rate,counterparty_name,seller_name,buyer_name,issue_date,items[]; 可选 fixed_asset{},sale_order_action,purchase_order_action,purpose(materials/resale，采购用途，维修材料传 materials),related_order_id; 进项采购 personal_advance 时必填 business_date(实际采购日期),advancer_name(实际垫付人),advance_date(垫付日期)，系统自动生成垫付明细且不扣公司银行，日期不明时先问用户", canonical=True),
    Capability("PUT",    "/api/invoices/{id}",       "更新发票（字段级 patch）", canonical=True, replaces=[]),
    Capability("POST",   "/api/invoices/{id}/certify", "认证进项专票", canonical=True, replaces=[]),
    # ── 库存 ──
    Capability("PUT",    "/api/inventory/{product_id}", "调整库存（默认挂 1901 待处理财产损溢，approve=true 可同步转销）", params_hint="quantity,adjust_date,reason,unit_cost,approved", canonical=True, replaces=[]),
    Capability("POST",   "/api/inventory/{product_id}/approve", "库存盘盈盘亏审批转销（1901 → 损益/应收）", params_hint="adj_id,disposition(management|compensation|abnormal|gain),approve_date,gain_account_code?", canonical=True, replaces=[]),
    # ── 费用 / 财务 ──
    Capability("POST",   "/api/expenses",            "创建费用", params_hint="category,functional_category,amount(>0),expense_date,payment_method,payment_status; 可选 description,image_url,advancer_name,advance_date,currency(仅 CNY)", canonical=True, replaces=[]),
    Capability("PUT",    "/api/expenses/{id}",       "更新费用", canonical=True, replaces=[]),
    # ── 其他应付款/个人垫付 ──
    Capability("POST",   "/api/personal-advances",   "创建个人垫付（其他应付款 2241）；payment_id 用于给既有付款补建明细，不重复过账", params_hint="advancer_name,amount,advance_date,debit_account_code,default=6601; 补建旧付款时 payment_id+advancer_name+amount+advance_date", canonical=True, replaces=[]),
    Capability("POST", "/api/historical-tax-evidence", "登记历史税务证据（仅存事实，不申报或过账）", params_hint="record_type(declaration/payment),tax_name,source_reference; 可选 payment_nature(tax/late_fee/other/unknown),period_start+period_end(须成对),amount,reported_date,payer_date,payer_name(填则须 payer_basis),source_key/source_position(无 source_key 时须 source_position),verification_status(pending/verified),supersedes_id(更正须 notes),notes", canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/{id}/repay", "偿还个人垫付（支持部分偿还，自动扣银行/现金）", params_hint="amount,repayment_date,bank_account_id?", canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/{id}/reverse", "红冲垫付单（须先红冲所有偿还记录）", canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/{id}/repayments/{repayment_id}/reverse", "红冲单笔偿还记录", canonical=True, replaces=[]),
    Capability("GET",    "/api/personal-advances/repayments/unallocated",
               "待分配偿还清单：已关联银行流水并过账、但尚未指定冲哪张垫付单的偿还记录",
               canonical=True, params_hint="无入参；返回 advance_id 为空且未冲红的偿还记录", replaces=[]),
    Capability("POST",   "/api/personal-advances/repayments/unallocated",
               "关联一条已登记的支出银行流水生成待分配偿还凭证（借 2241 其他应付款 / 贷 1002 银行存款）；"
               "金额、日期、银行账户一律取流水真相源，绝不新建银行支出；同一流水重复提交返回原记录。"
               "垫付台账不推进，差额以待分配偿还款显式展示，分配到具体垫付单另行处理",
               params_hint="bank_transaction_id(已登记的支出流水ID); 可选 description。不接受 amount/repayment_date，金额日期只能来自流水",
               canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/repayments/{repayment_id}/reverse",
               "红冲待分配偿还凭证：只冲凭证，银行流水原样保留、不新建镜像支出（钱确实付出去了，撤销的只是偿还认定）；已分配的偿还红冲时同步回滚全部分配明细",
               canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/repayments/{repayment_id}/allocations",
               "偿还分配明细（#305）：把一笔偿还拆多行分配到多张垫付单，每行可部分金额；"
               "分配合计不得超过偿还的剩余可分配额，单张不得超过该垫付单未还余额；"
               "分配只改明细归属，不产生凭证、不动 2241 总账、不新建银行流水",
               params_hint="allocations[{advance_id,amount}]（每行=一张垫付单及分配金额，同一垫付单只允许一行）",
               canonical=True, replaces=[]),
    Capability("POST",   "/api/personal-advances/repayments/{repayment_id}/allocations/{allocation_id}/reverse",
               "撤销一条偿还分配明细：翻 is_reversed 保留审计轨迹，不产生反向凭证、不动总账；"
               "受影响垫付单的已还金额按明细重算，偿还的待分配额回升",
               canonical=True, replaces=[]),
    # ── 项目成本归集（#165/#166/#183/#167）──
    # 五端点对 AI 开放：与前端同一批正式业务接口（校验、幂等、审计一致），能力发现接口同列。
    Capability("GET",    "/api/projects/collectable-advances",
               "可关联到项目的硬件垫付单候选（借方 4001、未冲红、有已过账凭证、尚未被归集）；关联前先读它，不要手填金额或单据号",
               canonical=True, params_hint="无入参；返回 items[].id/advance_no/amount/advance_date/voucher_ref/collectable", replaces=[]),
    Capability("POST",   "/api/projects", "创建项目主档（同账套重名明确拒绝，不自动改名）",
               canonical=True, params_hint="name,status(active/closed，必填)", replaces=[]),
    Capability("POST",   "/api/projects/issues", "项目领用出库：存货 → 4001 生产成本，金额取移动加权实际成本",
               canonical=True, params_hint="project_id,product_id,quantity,issue_date,idempotency_key?,notes?", replaces=[]),
    Capability("POST",   "/api/projects/cost-entries",
               "项目成本归集行（借 4001）：外包/人工自带付款通道过账，或引用已过账未冲红、借方为 4001 的个人垫付单沿用其凭证（不重复过账）；"
               "无票硬件（hardware_no_invoice，明细待核）只做关联，不生成付款/应付款/第二张生产成本凭证",
               canonical=True,
               params_hint="project_id,entry_type(outsource_services/labor/hardware_no_invoice),amount(引用垫付单时可省略，取垫付单金额),"
                           "entry_date,channel(payable/cash/bank/payroll，引用垫付单时不填),personal_advance_id?,"
                           "withholding_tax_amount?(引用垫付单必须为 0),bank_account_id?(bank),partner_id+partner_type?,"
                           "labor 必填 labor_engagement(一次性劳务/长期雇佣/用工性质待核)+labor_evidence_source+labor_evidence_detail,"
                           "用工性质待核只许 personal_advance_id 形态（不新开付款、代扣必须 0），确认前禁结转,"
                           "hardware_no_invoice 必填 personal_advance_id 且 notes 写明「暂称/日期暂估/明细及票据待核」,idempotency_key?", replaces=[]),
    Capability("POST",   "/api/projects/cost-entries/{entry_id}/confirm-labor",
               "确认待核人工行的最终用工性质：只写业务事实与解锁结转，不改任何凭证；同值重复确认返回原结果，已确认性质改判走业务事实更正入口",
               canonical=True,
               params_hint="labor_engagement(一次性劳务/长期雇佣),labor_evidence_source(user_statement/screenshot/system_query/file_recognition),"
                           "labor_evidence_detail(必填，写明谁、何时、如何确认)", replaces=[]),
    Capability("POST",   "/api/projects/transfers", "项目完工结转（借 6401 主营业务成本/贷 4001 生产成本），整项目或按归集行勾选；用工性质待核的人工行拒绝结转并点名，先走 confirm-labor 确认",
               canonical=True, params_hint="project_id,transfer_date,entry_ids?(缺省结转全部未结转行，空列表拒绝),expected_amount?(提供则写库前逐分勾稽)", replaces=[]),
    Capability("POST",   "/api/projects/transfers/reverse", "红冲一次结转批次：归集行重新未结转，原凭证与明细保留",
               canonical=True, params_hint="transfer_id,reversal_date?,notes?", replaces=[]),
    Capability("POST",   "/api/opening-balances",    "创建期初余额", params_hint="date(YYYY-MM-DD),cash_balance,bank_balance,accounts_receivable,inventory_value,fixed_assets_original,accumulated_depreciation,intangible_assets_original,accumulated_amortization,accounts_payable,tax_payable,long_term_borrowings,paid_in_capital,retained_earnings(以上金额均>=0),force(账套已有凭证时新建期初会遮蔽原期初，须显式确认)", canonical=True, replaces=[]),
    # ── 小微资格期间事实（所属期资格资料；取数入口 GET /api/accounts/{account_id}/qualification?ref_date=YYYY-MM-DD，接口/前端/助手共用，不再各自判优惠）──
    Capability("POST",   "/api/accounts/{account_id}/qualification-facts",
               "新增所属期小微资格事实行（同口径同所属期唯一，重复录入 409；资产值+单位成对传入，万元自动换算成元落库并保留原表表述；缺项留空标待核，不用 0 顶替）",
               params_hint="caliber(prepayment=季度预缴/annual=年度汇算清缴),year,verify_status(qualified/disqualified/pending_review),"
                           "quarter?(预缴口径必填 1-4，annual 留空),employee_count?(从业人数，缺则不传),"
                           "asset_input_value?+asset_input_unit?(元/万元，成对传入),asset_input_text?(原表原样表述),"
                           "industry_restricted?(true=限制禁止行业/false=非限制/不传=未核实),industry_source?,"
                           "small_micro_declared?(原表已申报小微勾选),source_file?,source_location?,verify_note?",
               canonical=True, replaces=[]),
    Capability("PUT",    "/api/accounts/{account_id}/qualification-facts/{fact_id}",
               "整行更新资格事实行（口径/年度/季度变更时重查唯一键，撞键 409；资产值+单位仍须成对）",
               params_hint="caliber(prepayment/annual),year,verify_status(qualified/disqualified/pending_review),"
                           "quarter?,employee_count?,asset_input_value?+asset_input_unit?,asset_input_text?,"
                           "industry_restricted?,industry_source?,small_micro_declared?,source_file?,source_location?,verify_note?",
               canonical=True, replaces=[]),
    Capability("DELETE", "/api/accounts/{account_id}/qualification-facts/{fact_id}",
               "删除一条资格事实行（误录入清理；判定结论用 verify_status 表达，不靠删行改史）",
               canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions', '保存报表版本（仅保存快照，不报送）', params_hint="report_type(monthly/quarterly/annual),date(YYYY-MM-DD),basis_note,expected_fingerprint(64位十六进制)", canonical=True, replaces=[]),
    Capability('POST', '/api/business-todos/decision', '记录用户待办决定及已核对期限，不改变余额（resolve_invoice_discrepancy 除外：把后补发票差额登记行置已处理）', params_hint="as_of,key,expected_fingerprint(64位十六进制),expected_revision,action(defer/resume/set_deadline/resolve_invoice_discrepancy),reason; action=set_deadline 时必须带 deadline{due_on,source,confirmed=true,tax_kind(none/vat/income_tax),period_start,period_end,taxpayer_type(general/small_scale/unverified)}，其他动作不带 deadline", canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions/{version_id}/evidence', '登记固定版本原件，不表示外部成功', params_hint="multipart/form-data: file,kind(historical_report/submission_receipt/payment_receipt)", canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions/evidence/review', '追加原件人工核对，保留旧记录', params_hint="version_id,evidence_id,expected_revision,taxpayer_name,period_start,period_end,note; 可选 taxpayer_id,values[],asset_quarters[],tax_metrics,receipt_no,occurred_on,outcome(success/failure),submission_kind(financial_report/income_tax),tax_kind(income_tax/vat/surcharge/other),amount+amount_unit(元/万元，须成对)", canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions/declaration', '记录用户报送声明，不替代回执', params_hint="version_id,submission_kind(financial_report/income_tax),submitted_on,note", canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions/{version_id}/export/preview', '预检固定版本模板', params_hint="multipart/form-data: template(官方模板文件)", canonical=True, replaces=[]),
    Capability('POST', '/api/report-versions/{version_id}/export', '导出回读并保存固定版本文件，不报送', params_hint="multipart/form-data: template(官方模板文件),expected_fingerprint(64位十六进制)", canonical=True, replaces=[]),
    Capability("POST",   "/api/cash-flows/transactions", "创建现金流水", params_hint="type(inflow/outflow),amount(>0),transaction_date,counter_account_code(对方科目编码，现金流分类按它派生); 可选 description,related_entity_type,related_entity_id", canonical=True, replaces=[]),
    Capability("POST",   "/api/fixed-assets",        "创建固定资产（独立入账）", params_hint="asset_code,name,original_value,salvage_rate(L3政策配置),useful_life(月),depreciation_method(年限平均法/双倍余额递减法/年数总和法),start_date(YYYY-MM-DD),accumulated_depreciation,status(在用/停用/报废/已冲红),tax_rate(0=不分离),payment_method(company/private_advance); 可选 category(合法值见 /api/enums 的 asset_categories),advancer_name(payment_method=private_advance 时必填)", canonical=True, replaces=[]),
    Capability("PUT",    "/api/fixed-assets/{id}",   "更新固定资产", canonical=True, replaces=[]),
    Capability("POST",   "/api/fixed-assets/{id}/depreciate", "计提单个资产折旧", canonical=True, replaces=[]),
    Capability("POST",   "/api/fixed-assets/batch-depreciate", "批量计提折旧", canonical=True, replaces=[]),
    Capability("POST",   "/api/fixed-assets/{id}/dispose", "处置固定资产", canonical=True, replaces=[]),
    # ── 个人流水 ──
    Capability("POST",   "/api/personal",            "创建个人流水记录", params_hint="type(income/expense),amount(>0),date(YYYY-MM-DD); 可选 category,description,image_url", canonical=True, replaces=[]),
    Capability("PUT",    "/api/personal/{tx_id}",    "更新个人流水记录", canonical=True, replaces=[]),
    # ── 付款 / 收款 ──
    Capability("POST",   "/api/payments",            "创建付款（按该费用/采购单累计剩余应付核对；已付清或超额阻断；idempotency_key 为付款唯一标识，重试只落一笔）", params_hint="payment_type(expense/purchase/salary/tax),related_entity_type(expense/purchase_order/fixed_asset/tax_payable),related_entity_id,amount,payment_date,payment_method,withholding_tax_amount(无代扣必须显式传 0)；payment_method=private_advance 时必须提供 advancer_name（实际垫付人），系统自动生成垫付明细且不扣公司银行；idempotency_key 可选，用于重试去重；别名输入 client_request_id_l1 接收并映射为 client:<值>；一笔付款覆盖多张费用时传 expense_allocations=[{expense_id,amount}]（合计=付款金额，逐张不超过剩余应付，主费用须在分摊内），系统按分摊逐条核销并逐张重算费用状态", canonical=True, replaces=[]),
    Capability("POST",   "/api/receipts",            "创建收款", params_hint="amount(>0),receipt_method(company/private_advance),receipt_date; 关联销售单传 sale_order_id(捷径)，或 receipt_type+related_entity_type+related_entity_id 三者齐全; 可选 bank_account_id,description,idempotency_key(同键只落一笔)", canonical=True, replaces=[]),
    Capability("POST",   "/api/finance/receivable-reconciliation/apply", "执行已逐笔确认的应收核销（重复执行幂等）", params_hint="as_of,plan_hash,confirmations[]", canonical=True, replaces=[]),
    Capability("POST",   "/api/finance/receivable-reconciliation/revert", "按核销记录ID回退应收核销", params_hint="record_ids[],reason,plan_hash?", canonical=True, replaces=[]),
    Capability("POST",   "/api/receipts/{id}/reverse", "红冲收款", canonical=True, replaces=[]),
    Capability("POST",   "/api/payments/{id}/reverse", "红冲付款", canonical=True, replaces=[]),
    # ── 冲红（危险操作，放行后由 ConfirmMiddleware 二次确认）──
    Capability("POST",   "/api/invoices/{id}/reverse", "发票红冲（红字发票+级联冲红凭证库存）", canonical=True, replaces=[]),
    Capability("POST",   "/api/expenses/{id}/reverse", "费用冲红（冲红总账凭证）", canonical=True, replaces=[]),
    Capability("POST",   "/api/cash-flows/transactions/{id}/reverse", "现金流水冲红", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank-transactions/{id}/reverse", "银行流水红冲（手录流水镜像冲红；利息/手续费凭证+流水双冲）", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank-transactions/{id}/recognize",
               "确认已有银行流水的业务性质并生成利息/手续费凭证（关联已有流水，仅生成凭证："
               "不新建银行流水、不改银行余额；金额/日期/方向一律取流水真相源；"
               "同一流水重复确认返回原凭证）",
               params_hint="entry_type(interest_income=利息收入,只能配inflow流水/bank_fee=手续费,只能配outflow流水); "
                           "可选 basis(确认依据),note(必要说明)。不接受金额/日期/账户/方向",
               canonical=True, replaces=[]),
    # ── 银行管理 ──
    Capability("POST",   "/api/bank-accounts",       "创建银行账户", params_hint="bank_name,account_number,balance(>=0); 可选 description,currency(仅 CNY)", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank-transactions",   "录入银行流水（手动流水按经营收付口径派生现金流；投资/筹资类应走关联单据路径）", params_hint="bank_account_id,transaction_type(inflow/outflow),amount,transaction_date; 可选 description,reference_no(为空自动分配)", canonical=True, replaces=[]),
    # ── 月末结账 ──
    Capability("GET",    "/api/finance/month-close/preview",
               "月结预检（只读：不出凭证、不改状态；返回阻断项/资格待核/预计计提/预计损益结转/未结转项目/"
               "银行对账状态/已月结状态/待核事项汇总；执行月结前先读它，不要用 month-close 当预演）。"
               "银行对账 state 五态：no_accounts 无账户、not_started 未对账（不阻断月结）、"
               "unconfirmed 有调节表未确认（阻断）、confirmed 已对账、unavailable 读取失败；"
               "不得把 not_started 说成已对账",
               params_hint="无 body；query period=YYYY-MM", canonical=True, replaces=[]),
    # ── 周期费用计划（防漏录）──
    Capability("GET",    "/api/recurring-expense-plans",
               "周期费用计划清单（只读）：金额未知原样为空，不填 0",
               params_hint="无 body", canonical=True, replaces=[]),
    Capability("POST",   "/api/recurring-expense-plans",
               "登记周期费用计划（房租/水电等每月应发生的费用）：只写计划，不生成费用/凭证/流水；"
               "金额性质 confirmed 已确认 / estimated 估计 / unknown 未知（未知必须不传金额）；"
               "fact_source 必填",
               params_hint="category,functional_category,period_start(YYYY-MM),amount_kind,fact_source; "
                           "可选 period_end(空=长期),amount(unknown 时不得传),notes,"
                           "request_id(幂等请求号：重试须复用原号并逐字节复用第一次请求体，"
                           "请求体任何字节差异复用原号都会被拒；新建计划另发新号)",
               canonical=True, replaces=[]),
    Capability("GET",    "/api/recurring-expense-plans/gaps",
               "某属期的周期费用漏录提示（只读）：只检查用户登记过的计划，没有计划不猜该有什么支出；"
               "估计金额不是实付",
               params_hint="query period=YYYY-MM", canonical=True, replaces=[]),
    Capability("POST",   "/api/recurring-expense-plans/periods",
               "用户显式判定某属期：not_applicable 本月不适用 / missing 本月确认未发生；"
               "这不是把金额记成 0，已落实费用由费用单自动判定",
               params_hint="plan_id,period,state(not_applicable/missing); 可选 notes",
               canonical=True, replaces=[]),
    Capability("POST",   "/api/finance/month-close",
               "月末结账（自动算税+生成凭证）；小型微利资格待核且所得税测算差额非零时硬阻断"
               "（INCOME_TAX_QUALIFICATION_PENDING，无确认通道），先到账本设置补录资格事实再月结",
               params_hint="period:YYYY-MM", canonical=True, replaces=[]),
    # ── 税务申报（月结前后需要 AI 可调）──
    Capability("POST",   "/api/tax/surcharge-declaration",
               "申报附加税（城建税/教育费附加/地方教育附加）；所得税资格待核且差额非零时级联修正同闸阻断",
               params_hint="period,urban_construction_tax_l1,education_surcharge_l1,local_education_surcharge_l1", canonical=True, replaces=[]),
    Capability("POST",   "/api/tax/declare",               "增值税申报（小规模按季，一般纳税人按月）", params_hint="period,taxpayer_type", canonical=True, replaces=[]),
    Capability("POST",   "/api/tax/income-tax-declaration",
               "企业所得税申报快照（本地官方申报事实：季度预缴 A200000 / 年度汇算清缴 A100000，不报送税务机关、不生成凭证）：官方金额字段传入即按官方事实原样保存，不传保持为空并标缺项待核（不由账本测算顶替）；官方实际应纳、累计已预缴、应补退齐全时按官方字段自洽核验应补公式（应补=累计实际应纳−累计已预缴−特定业务预缴，年度按第36行−第37行），矛盾即拒；系统测算只在响应 system_estimate 单列返回，差异保留不凑平；已存在同属期快照返回 409，覆盖须用户明确确认后传 force=true（删旧留审计）；不为匹配缴款修改历史数值",
               params_hint="period(YYYY-Qn 季度预缴/YYYY 年度汇算清缴),special_business_prepaid,"
                           "actual_tax_payable?(实际应纳：季度 A200000（2021年版）第27−28行/年度 A100000（现行表样）第36行，官方事实传入原样保存),"
                           "declared_prepaid_cumulative?(本年累计已预缴：季度 A200000（2021年版）第30行/年度 A100000（现行表样）第37行，官方事实传入原样保存),"
                           "tax_supplement?(应补退：季度 A200000（2021年版）第32行/年度 A100000（现行表样）第38行分摊前、无调整时等于第45行；官方字段齐全时须等于官方累计实际应纳-官方累计已预缴-特定业务预缴（年度36−37）),"
                           "reduction_amount?,form_version?,source_evidence?(原始来源),"
                           "declared_at?(实际申报日期，缺证留空不写今天),notes?",
               canonical=True, replaces=[]),
    # ── 缴款登记（事实层，登记≠过账；转正护栏在命令层：未核实拒/快照闸与防重，所得税按实缴入账 #298）──
    Capability("POST",   "/api/tax/payment-registrations",
               "登记一笔外部缴款事实（登记≠过账，不生成凭证不写 Payment）：幂等键同账本唯一，重复提交返回原登记",
               params_hint="tax_type(vat/surcharge/income_tax/iit),tax_period(YYYY-MM/YYYY-Qn/YYYY),amount_l1(>0),"
                           "declared_amount_l1?(缺证不传),tax_office_query_date_l1?(电子税务局查得的缴款日),"
                           "personal_payment_date_l1?(个人付款日),payer_name_l1?,source_evidence?,"
                           "declared_source_evidence?,declared_date?,idempotency_key?", canonical=True, replaces=[]),
    Capability("PATCH",  "/api/tax/payment-registrations/{registration_id}",
               "核实订正：填了即移出 unverified_fields，不支持清空与删除；amount_l1/status/payment_id 传了即拒；date_relation_note 为日期关系确认说明（双日期不同时必填才可转正，空白拒绝）",
               params_hint="declared_amount_l1?,tax_office_query_date_l1?,personal_payment_date_l1?,"
                           "payer_name_l1?,source_evidence?,declared_source_evidence?,declared_date?,"
                           "date_relation_note?(双日期不同的关系确认说明)", canonical=True, replaces=[]),
    Capability("POST",   "/api/tax/payment-registrations/{registration_id}/convert",
               "核实转正：已核实即生成正式缴款（Payment+个人垫付+凭证）；所得税按登记实缴金额入账，少缴多缴都放行，申报与实缴差异保留展示不冲平（#298）；增值税/附加税仍须与快照剩余等额；双日期不同须先经订正填写日期关系确认说明，否则拒绝；无入参（传任何字段都拒，金额日期不可被外部指定），重复转正返回原缴款",
               canonical=True, replaces=[]),
    # ── 银行对账 ──
    Capability("POST",   "/api/bank/statement",      "导入银行对账单", params_hint="bank_account_id,period_start,period_end,basis_source_type(user_statement/screenshot/system_query/file_recognition),basis_source_detail(原件路径与SHA256、观察时点),basis_confirmed; opening_balance/closing_balance 至少给银行原文的一端，没给的那端留空不是0; 可选 lines[{transaction_date,amount,description}]", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank/reconcile",      "执行银行对账", params_hint="period:YYYY-MM", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank/reconciliation/{id}/match", "强制匹配未达项", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank/reconciliation/{id}/generate-entry", "生成手续费/利息凭证", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank/reconciliation/{id}/confirm", "确认调节表", canonical=True, replaces=[]),
    Capability("POST",   "/api/bank/entry",         "录入银行利息收入/手续费", params_hint="entry_type(interest_income/bank_fee),amount,transaction_date(YYYY-MM-DD); 可选 description,bank_account_id(为空自动选首个账户)", canonical=True, replaces=[]),
    # ── 备份 ──
    Capability("POST",   "/api/backup/hot",          "热备份", canonical=True, replaces=[]),
    # ── 删除类（危险操作，放行后由 ConfirmMiddleware 二次确认）──
    Capability("DELETE", "/api/products/{id}",       "删除商品", canonical=True, replaces=[]),
    Capability("DELETE", "/api/suppliers/{id}",      "删除供应商", canonical=True, replaces=[]),
    Capability("DELETE", "/api/customers/{id}",      "删除客户", canonical=True, replaces=[]),
    Capability("DELETE", "/api/purchases/{id}",      "删除采购单", canonical=True, replaces=[]),
    Capability("DELETE", "/api/sales/{id}",          "删除销售单", canonical=True, replaces=[]),
    Capability("DELETE", "/api/invoices/{id}",       "删除发票", canonical=True, replaces=[]),
    Capability("DELETE", "/api/expenses/{id}",       "删除费用", canonical=True, replaces=[]),
    Capability("DELETE", "/api/personal/{tx_id}",    "删除个人流水记录", canonical=True, replaces=[]),
]


# 预编译所有规范路径正则
_COMPILED = [(c, _compile(c.path)) for c in AI_CAPABILITIES]

# 永远放行的路径前缀（基础设施接口，AI 与前端共用）
_SKIP_PREFIXES = (
    "/api/_ai",        # 能力发现接口本身
    "/api/bootstrap",  # 首次初始化
    "/api/confirm",    # 确认流程接口
    "/api/health",
    "/api/enums",
    "/api/accounts",
    "/api/auth",       # 登录认证（不设 X-Operator）
)

WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

# HTTP 方法 → 操作类型
_METHOD_TO_OPERATION = {
    "POST": "created",
    "PUT": "updated",
    "DELETE": "deleted",
    "PATCH": "updated",
}


def _match(method: str, path: str) -> Optional[Capability]:
    """在白名单中查找匹配的 Capability，未命中返回 None"""
    for cap, pat in _COMPILED:
        if cap.method == method and pat.match(path):
            return cap
    return None


def _suggest(method: str, path: str) -> Optional[str]:
    """对被拦截的写请求，给出应使用的规范端点提示"""
    # /api/invoices 变体 → 统一指向 /quick
    if path.startswith("/api/invoices"):
        return "POST /api/invoices/quick（发票创建/带固定资产入账请用 quick + fixed_asset 字段）"
    # 采购/销售直接创建已停用：AI 应改走发票驱动入口
    if path in ("/api/purchases", "/api/sales"):
        direction = "in" if path == "/api/purchases" else "out"
        action = "purchase_order_action" if direction == "in" else "sale_order_action"
        return (f"创建采购/销售单请用 POST /api/invoices/quick"
                f"（direction='{direction}', {action}='auto_create'）")
    # 通用：找同前缀的规范写接口
    segs = path.strip("/").split("/")
    prefix = segs[1] if len(segs) > 1 else ""
    full_prefix = "/api/" + prefix
    # 只列 canonical=True：登记未开放的条目不得被当成可用出口，否则提示自相矛盾
    candidates = [f"{c.method} {c.path}" for c in AI_CAPABILITIES
                  if c.canonical and c.path.startswith(full_prefix)]
    if candidates:
        return "可用规范接口：" + "；".join(sorted(set(candidates)))
    return None


def _send_json(send, status: int, payload: dict):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    async def _go():
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                [b"content-type", b"application/json; charset=utf-8"],
                [b"content-length", str(len(body)).encode()],
            ],
        })
        await send({"type": "http.response.body", "body": body})
    return _go()


def _build_snapshot(inner: dict) -> dict:
    """解析 OperationResult，查数据库构建当前状态快照"""
    entity_type = inner.get("entity_type") if isinstance(inner, dict) else None
    entity_id = inner.get("entity_id")
    if not entity_type or not entity_id:
        return {}

    from database import SessionLocal
    db = SessionLocal()
    try:
        snapshot = {}

        if entity_type in (EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value):
            # 查订单详情
            if entity_type == EntityType.SALE_ORDER.value:
                order = db.query(models.SaleOrder).filter(models.SaleOrder.id == entity_id).first()
            else:
                order = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == entity_id).first()
            if order:
                snapshot["order"] = {
                    "id": order.id,
                    "order_no": getattr(order, "order_no", ""),
                    "total_price": float(order.total_price_l1) if order.total_price_l1 else 0,
                    "status": order.status,
                }

            # 查本次操作涉及的库存（从 response data 找 product_id）
            data = inner.get("data", {}) if isinstance(inner, dict) else {}
            items = data.get("items", []) if isinstance(data, dict) else []
            product_ids = []
            if items and isinstance(items, list):
                product_ids = [it.get("product_id") for it in items if isinstance(it, dict)]
            if product_ids:
                inventory = []
                for pid in product_ids:
                    inv = db.query(models.Inventory).filter(
                        models.Inventory.product_id == pid,
                    ).first()
                    product = db.query(models.Product).filter(models.Product.id == pid).first()
                    if inv is not None:
                        inventory.append({
                            "product_id": pid,
                            "product_name": product.name if product else f"商品{pid}",
                            "remaining": inv.quantity_l4,
                        })
                if inventory:
                    snapshot["inventory"] = inventory

        elif entity_type == EntityType.PRODUCT.value:
            inv = db.query(models.Inventory).filter(
                models.Inventory.product_id == entity_id,
            ).first()
            if inv is not None:
                snapshot["inventory"] = [{
                    "product_id": entity_id,
                    "remaining": inv.quantity_l4,
                }]

        return snapshot
    except Exception:
        return {}
    finally:
        db.close()


class AIGatewayMiddleware:
    """ASGI 中间件：校验写操作 + 白名单端点响应统一包装。

    注册（main.py，CORS 之后、ConfirmMiddleware 之前）：
        app.add_middleware(AIGatewayMiddleware)
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope["method"]
        path = scope.get("path", "")

        # 非写操作一律放行（查询不约束）
        if method not in WRITE_METHODS:
            _gateway_authorized.set(True)
            await self.app(scope, receive, send)
            return

        # 基础设施接口放行
        if path.startswith(_SKIP_PREFIXES):
            _gateway_authorized.set(True)
            await self.app(scope, receive, send)
            return

        # 识别调用者
        operator = ""
        for key, val in scope.get("headers", []):
            if key.decode("latin-1").lower() == "x-operator":
                operator = val.decode("latin-1")
                break

        # user（前端正常操作）→ 全部放行
        if operator == "user":
            _gateway_authorized.set(True)
            await self.app(scope, receive, send)
            return

        # 无 X-Operator → 403（curl 直调拦截）
        if not operator:
            logger.info("[AIGateway] 拦截无头写请求: %s %s", method, path)
            await _send_json(send, 403, BusinessError(
                code=ErrorCode.ENDPOINT_NOT_ALLOWED_FOR_AI,
                message=f"写操作需要 X-Operator 头：user（前端）或 ai（白名单）：{method} {path}",
                ai_instruction="STOP_RETRYING. 写操作必须带 X-Operator 头。前端页面自动带 user，AI Agent 应设 ai。",
                data={"method": method, "path": path},
            ).to_dict())
            return

        # ai / 其他 → 白名单校验
        cap = _match(method, path)
        if cap is not None and cap.canonical:
            _gateway_authorized.set(True)
            captured = {"status": None, "headers": [], "body": bytearray()}

            async def wrapped_send(event):
                if event["type"] == "http.response.start":
                    captured["status"] = event["status"]
                    captured["headers"] = event.get("headers", [])
                elif event["type"] == "http.response.body":
                    captured["body"].extend(event.get("body", b""))
                    if not event.get("more_body", False):
                        wrapped = self._wrap_ai_response(method, captured)
                        await send({
                            "type": "http.response.start",
                            "status": captured["status"],
                            "headers": [[b"content-type", b"application/json; charset=utf-8"]],
                        })
                        await send({"type": "http.response.body", "body": wrapped})
                else:
                    await send(event)

            await self.app(scope, receive, wrapped_send)
            return

        # 非白名单写接口 → 403
        suggestion = _suggest(method, path)
        ai_instruction = (
            f"STOP_RETRYING. AI 不允许调用 {method} {path}。"
            + (suggestion + "。" if suggestion else "请调用 GET /api/_ai/capabilities 查看可用规范接口。")
        )
        logger.info("[AIGateway] 拦截 AI 非规范写接口: %s %s", method, path)
        payload = BusinessError(
            code=ErrorCode.ENDPOINT_NOT_ALLOWED_FOR_AI,
            ai_instruction=ai_instruction,
            data={"method": method, "path": path, "suggested_endpoint": suggestion},
        ).to_dict()
        await _send_json(send, 403, payload)

    @staticmethod
    def _wrap_ai_response(method: str, captured: dict) -> bytes:
        """将白名单端点的 200 响应包装为 AI 统一格式"""
        raw_body = bytes(captured["body"])
        operation = _METHOD_TO_OPERATION.get(method, "unknown")
        try:
            inner = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return raw_body

        if not isinstance(inner, dict):
            return raw_body

        # handler 可用 _idempotent / _state_after 显式标记
        idempotent = inner.pop("_idempotent", False)
        state_after = inner.pop("_state_after", {})

        # OperationResult 格式：提取 changes → state_after（inventory / cash / payable 等）
        if not state_after and "changes" in inner and isinstance(inner["changes"], dict):
            state_after = inner.pop("changes")

        # 补充系统真实快照（查数据库）
        snapshot = _build_snapshot(inner)
        if snapshot:
            state_after.update(snapshot)

        wrapped = {
            "ok": captured["status"] in (200, 202),
            "entity": inner,
            "operation": operation,
            "idempotent": idempotent,
            "state_after": state_after,
        }
        # 202 确认响应：将 confirm_token 提到顶层，方便调用者提取
        if captured["status"] == 202 and isinstance(inner, dict):
            token = inner.get("confirm_token")
            if token:
                wrapped["confirm_token"] = token
        return json.dumps(wrapped, ensure_ascii=False, default=str).encode("utf-8")

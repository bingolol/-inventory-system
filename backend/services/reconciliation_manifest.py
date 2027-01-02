"""核对检查清单：登记每类检查的身份、覆盖范围与解除方式。

历史回放判断旧差异能否解除时只认这里登记的规则：
- object_evidence：必须拿到同对象、同截止日、独立、范围完整的相符证据才解除；
- verified_path：该类别既有核对路径在本次正常执行（声明已核对且未被整类跳过），
  且差异未再出现，才解除；空结果或未声明执行都不能解除。

严格逐项解除接入：分客户应收 receivable_by_customer、总账存货 inventory_gl_value，
采购凭证往来对象 order_voucher_partner、分供应商应付 payable_by_supplier、收付款核销对象 settlement_target，采购范围总账应付和销售范围总账应收；
收款凭证与现金流缺凭证两项的冲红复核在 correction_flow 按原凭证冲红单独取证。
其余检查保留既有可验证路径，覆盖边界在此登记，不宣称已完成全系统逐笔验证。
"""
from __future__ import annotations

from typing import Optional

from services.reconciliation_types import (
    SECTION_CASH_FLOW,
    SECTION_FUNDS,
    SECTION_INVENTORY,
    SECTION_OPENING,
    SECTION_ORDERS,
)

RELEASE_OBJECT_EVIDENCE = "object_evidence"
RELEASE_VERIFIED_PATH = "verified_path"

# (分类, 所属分项, 解除方式, 覆盖说明)
CHECKS = (
    # 销售、采购、退货
    ("order_status_unverified", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "原单状态是否明确且在唯一状态词表内；未知状态与受影响汇总待核，不推断为完成或未完成"),
    ("purchase_quantity", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "按采购原单明细与有效退货推导净入库数量，与出入库流水逐单逐商品比较"),
    ("sale_quantity", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "按销售原单明细与有效退货推导净出库数量，与出入库流水逐单逐商品比较"),
    ("order_voucher_amount", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "按原单价税合计与状态推导生效凭证结算侧金额，与按来源生效的分录比较"),
    ("order_voucher_partner", SECTION_ORDERS, RELEASE_OBJECT_EVIDENCE,
     "按采购单逐张核对公司采购的供应商编号或个人垫付的往来对象类型，与生效凭证分录比较"),
    ("sale_return_quantity", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "销售退货单明细与来源退货入库流水逐单逐商品比较"),
    ("return_allocation_missing", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "销售退货商品缺少退货分摊记录时单列"),
    ("sale_return_cost", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "销售退货按原单成本口径重算应退成本，与退货出库流水成本比较"),
    ("return_voucher_amount", SECTION_ORDERS, RELEASE_OBJECT_EVIDENCE,
     "同账同原单退货事实与生效结算凭证独立比较，采购按原责任2202/2241、原分摊及明确凭证引用"),
    ("return_voucher_partner", SECTION_ORDERS, RELEASE_OBJECT_EVIDENCE,
     "采购退货原供应商与实际原责任往来逐笔核对，缺编号/原凭证不宣称相符"),
    ("return_exceeds_order", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "退货数量不得超过原单已入库/已出库数量"),
    ("return_exceeds_order_amount", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "退货金额不得超过原单对应商品金额"),
    ("purchase_return_quantity", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "采购退货单明细与来源退货出库流水逐单逐商品比较"),
    ("purchase_return_cost", SECTION_ORDERS, RELEASE_VERIFIED_PATH,
     "采购退货按原采购成本重算应退成本，与退货出库流水成本比较"),
    # 库存成本
    ("inbound_cost", SECTION_INVENTORY, RELEASE_VERIFIED_PATH,
     "按采购原单明细与含税/抵扣事实推导入库成本，与入库流水成本比较"),
    ("outbound_cost", SECTION_INVENTORY, RELEASE_VERIFIED_PATH,
     "按加权平均与结转口径重算销售出库成本，与出库流水成本比较"),
    ("inventory_temporal_balance", SECTION_INVENTORY, RELEASE_VERIFIED_PATH,
     "按商品实际业务日流水确定历日数量/价值，检测负值或零数量残值；仅为源事实不变量"),
    ("inventory_cache_value", SECTION_INVENTORY, RELEASE_VERIFIED_PATH,
     "按期初、有效入库、成本调整与已结转成本重算剩余价值，与库存明细缓存比较"),
    ("inventory_gl_value", SECTION_INVENTORY, RELEASE_OBJECT_EVIDENCE,
     "按商品独立重算的库存剩余价值合计加未分摊期初，与总账存货科目（1403/1405）余额比较"),
    # 资金与往来
    ("settlement_target", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按收付款指定订单与有效核销行对应的原单逐笔比较，挂票收款按截止日追溯销售单"),
    ("settlement_voucher_partner", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按原单客商和生效收付款凭证逐行核对，并按原凭证的往来对象核对冲红是否完整"),
    ("receipt_voucher", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "收款单金额与按来源生效的收款凭证分录比较；冲红复核另见更正复核"),
    ("receipt_bank_flow", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "收款单与对应银行或现金流水逐笔比较"),
    ("payment_voucher", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "付款单金额与按来源生效的付款凭证分录比较"),
    ("payment_bank_flow", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "付款单与对应银行或现金流水逐笔比较"),
    ("cash_flow_voucher", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "现金流水与按来源生效的凭证分录比较"),
    ("bank_account_balance", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "银行账户余额缓存与银行流水逐笔推导余额比较"),
    ("bank_fee_source", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "原银行原件费用/利息独立对真实原次银行流水和1002凭证，未知原件或历史GL-only保留待核"),
    ("bank_account_book_movement", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "同银行原始发生额与实际来源明确的1002凭证净发生额独立比较；未知期初分户不猜"),
    ("gl_bank_balance", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "明确原始银行来源独立重算与全账1002比较；未核原件费用不拿本身凭证作预期"),
    ("gl_cash_balance", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "现金流水净额与总账库存现金科目余额比较"),
    ("sale_order_payment_status", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "按有效收款净额与有效退货推导销售单收款状态，与单据记录状态比较"),
    ("gl_receivable_balance", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按销售单、销售退货与收款净额推导应收余额，与总账应收科目余额比较"),
    ("receivable_by_customer", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按客户汇总有效销售单、销售退货、直接挂订单收款及经有效销项发票追溯归属的收款净额，"
     "与总账应收分户余额比较；并逐单比较原单客户与该单生效应收凭证往来对象"),
    ("purchase_order_payment_status", SECTION_FUNDS, RELEASE_VERIFIED_PATH,
     "按有效付款净额与有效退货推导采购单付款状态，与单据记录状态比较"),
    ("gl_payable_balance", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按采购单、采购退货与采购付款净额推导应付余额，与总账应付科目采购来源余额比较；不等同于全科目，其他来源未覆盖时全科目待核"),
    ("payable_by_supplier", SECTION_FUNDS, RELEASE_OBJECT_EVIDENCE,
     "按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较"),
    # 现金流
    ("cash_flow_unclassified", SECTION_CASH_FLOW, RELEASE_VERIFIED_PATH,
     "银行或现金流水未确认分类时单列，不按已分类处理"),
    ("cash_flow_voucher_missing", SECTION_CASH_FLOW, RELEASE_VERIFIED_PATH,
     "已确认分类的流水应有对应凭证；冲红复核另见更正复核"),
    ("cash_flow_voucher_mismatch", SECTION_CASH_FLOW, RELEASE_VERIFIED_PATH,
     "已确认分类的流水金额与凭证分录金额比较"),
    ("cash_balance_diff_unexplained", SECTION_CASH_FLOW, RELEASE_VERIFIED_PATH,
     "现金流量表期末现金差额与流水及未分类流水逐项解释"),
    # 期初与报表
    ("opening_multiple_active", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "同一账本只能有一份未冲红有效期初"),
    ("opening_voucher_line", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "按期初字段推导的分录净额与按来源生效的期初凭证科目净额比较"),
    ("opening_amount_only", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "仅有金额的期初单列，不假定数量为零"),
    ("opening_inventory_items", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "期初库存明细与期初商品入库流水比较"),
    ("opening_bank_unallocated", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "期初银行余额应有对应银行账户承接"),
    ("opening_report_explanation", SECTION_OPENING, RELEASE_VERIFIED_PATH,
     "报表解释按期初生效凭证计算的期初数，与按期初字段推导的应有数比较"),
)

CATEGORY_SPECS = {
    category: {
        "category": category,
        "section": section,
        "release_mode": mode,
        "coverage": note,
    }
    for category, section, mode, note in CHECKS
}

OBJECT_EVIDENCE_CATEGORIES = frozenset(
    category for category, _section, mode, _note in CHECKS
    if mode == RELEASE_OBJECT_EVIDENCE
)

# 更正后复核按原凭证冲红证据单独取证的两项
REVERSAL_RECHECK_CATEGORIES = frozenset({"receipt_voucher", "cash_flow_voucher_missing"})


def release_mode_of(category: Optional[str]) -> Optional[str]:
    spec = CATEGORY_SPECS.get(category or "")
    return spec["release_mode"] if spec else None


def is_object_evidence_category(category: Optional[str]) -> bool:
    return category in OBJECT_EVIDENCE_CATEGORIES


def coverage_boundary() -> dict:
    """返回核对检查清单摘要：哪些严格逐项取证、哪些保留既有可验证路径。"""
    return {
        "object_evidence_categories": sorted(OBJECT_EVIDENCE_CATEGORIES),
        "verified_path_categories": sorted(
            category for category, spec in CATEGORY_SPECS.items()
            if spec["release_mode"] == RELEASE_VERIFIED_PATH
        ),
        "reversal_recheck_categories": sorted(REVERSAL_RECHECK_CATEGORIES),
        "checks": [
            {
                "category": spec["category"],
                "section": spec["section"],
                "release_mode": spec["release_mode"],
                "coverage": spec["coverage"],
            }
            for spec in CATEGORY_SPECS.values()
        ],
        "note": (
            "分客户应收、总账存货、采购凭证往来对象、分供应商应付、收付款核销对象按同一对象逐项解除；"
            "收款凭证与现金流缺凭证的冲红复核在更正后复核单独取证；"
            "其余检查保留既有可验证路径，不宣称已完成全系统逐笔验证。"
        ),
    }

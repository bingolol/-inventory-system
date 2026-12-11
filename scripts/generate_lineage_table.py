#!/usr/bin/env python3
"""全链路数据血缘追溯表生成脚本

从真实代码实时提取两头血缘，同步生成：
1. Markdown 权威总表：docs/架构/血缘追溯表.md
2. 单文件可交互工作台：docs/架构/血缘追溯表.html（离线双击可用，支持搜索/筛选/上下游下钻）

提取源（全部直接读代码，不手抄）：
- 字段级血缘：backend/lineage (REGISTRY / load_declarations / coverage_gaps / validate_invariants) + SQLAlchemy ORM 模型
- 财务报表逐行：backend/reports (cwbb_lines / cash_flow_lines / definitions/{balance_sheet,income_statement,cash_flow}) + account_codes
- 税务申报逐栏：backend/policy (vat_form_2027 / vat_declaration_2027 / declaration_mapper) + models_finance (VatBusinessInfo / 申报快照)

用法：
    python scripts/generate_lineage_table.py                     # 生成默认 md + html
    python scripts/generate_lineage_table.py --json out.json     # 额外导出 JSON
    python scripts/generate_lineage_table.py --check             # 校验落盘 Markdown 与代码一致
"""
from __future__ import annotations

import argparse
import html as html_mod
import inspect
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ═══════════════════════════════════════════════════════════════════════════════
# 业务映射常量：中文译名 & 科目→原始单据追溯字典
# ═══════════════════════════════════════════════════════════════════════════════

TIER_LABELS = {
    "L1": "L1 外部输入",
    "L2": "L2 引擎计算",
    "L3": "L3 政策配置",
    "L4": "L4 派生汇总",
}

FORMULA_LABELS = {
    "CUM_BALANCE": "累计余额（借-贷）",
    "CUM_CREDIT": "累计余额（贷-借）",
    "PERIOD_NET": "期间发生净额（借-贷）",
    "COMPOSITE": "多科目组合",
    "SUM_FIELDS": "引用其他行汇总",
    "INVOICE_TAX_NET": "发票销项减进项净额",
    "STOCK_MOVES": "库存流水聚合",
    "BANK_TXNS": "银行流水余额",
    "CASH_TXNS": "现金流水余额",
    "CLASSIFIED_SUM": "现金流分类汇总",
    "EXPENSE_CATEGORY": "费用单按类别汇总",
    "BANK_FINANCIAL": "银行确认利息分录",
    "OPENING": "期初余额直取",
    "ESCAPE_HATCH": "专用解析函数",
    "DUAL_SOURCE": "双口径对账",
    "SQL_SOURCE": "独立 SQL 直查",
}

BUCKET_LABELS = {
    "all": "全部凭证",
    "pnl_excluded": "排除月结/年结",
    "business_only": "仅业务凭证",
    "internal_only": "仅内部结转",
}

# 科目编码前缀 → (底层关键表字段, 原始单据/业务入口)
# 按编码长度降序匹配，先精确后前缀
SUBJECT_ORIGIN_MAP: list[tuple[str, str, str]] = [
    ("1001", "AccountMoveLine.debit_l2/credit_l2 + OpeningBalance.cash_balance_l1", "现金收付款（Receipt/Payment）及期初现金"),
    ("1002", "AccountMoveLine.debit_l2/credit_l2 + BankTransaction.amount_l1", "银行收付款、银行流水（BankEngine.record_transaction）及期初银行余额"),
    ("1122", "AccountMoveLine.debit_l2/credit_l2 + SaleOrder.total_price_l1 + Receipt.amount_l1", "销售单过账（record_sale）借方、收款单（CreateReceipt）贷方"),
    ("1123", "AccountMoveLine.debit_l2/credit_l2 + Payment.amount_l1", "预付账款/应付借方重分类（采购预付）"),
    ("1221", "AccountMoveLine.debit_l2/credit_l2", "其他应收款手工凭证/往来挂账"),
    ("1403", "StockMove.total_cost_l2 + AccountMoveLine.debit_l2/credit_l2", "原材料采购入库/领用出库（InventoryEngine）与期初存货"),
    ("1405", "StockMove.total_cost_l2 + AccountMoveLine.debit_l2/credit_l2", "库存商品采购入库/销售出库 COGS（InventoryEngine）与期初存货"),
    ("1406", "StockMove.total_cost_l2 + AccountMoveLine.debit_l2/credit_l2", "周转材料采购入库/领用（本账套如未建科目则不适用）"),
    ("1411", "AccountMoveLine.debit_l2/credit_l2（未建账科目）", "周转材料（官方表样固有科目；本账套未建该科目时标记 not_applicable）"),
    ("4001", "AccountMoveLine.debit_l2/credit_l2", "生产成本归集与结转（在产品）"),
    ("1601", "FixedAsset.original_value_l1 + AccountMoveLine.debit_l2/credit_l2", "固定资产购置/建卡（fixed_asset_purchase）与处置核销"),
    ("1602", "FixedAssetDepreciation.amount_l2 + AccountMoveLine.credit_l2", "月结/手工计提折旧（FixedAssetEngine.record_depreciation）与折旧冲红"),
    ("1701", "IntangibleAsset.original_value_l1 + AccountMoveLine.debit_l2", "无形资产购置/建卡与处置"),
    ("1702", "IntangibleAssetAmortization.amount_l2 + AccountMoveLine.credit_l2", "无形资产摊销（IntangibleAssetEngine.record_amortization）"),
    ("1901", "AccountMoveLine.debit_l2/credit_l2", "待处理财产损溢（资产盘盈/盘亏）"),
    ("2001", "AccountMoveLine.credit_l2/debit_l2", "短期借款取得与偿还凭证"),
    ("2202", "AccountMoveLine.credit_l2/debit_l2 + PurchaseOrder.total_price_l1 + Payment.amount_l1", "采购单/费用单挂账贷方、付款单（CreatePayment）借方"),
    ("2203", "AccountMoveLine.credit_l2/debit_l2 + Receipt.amount_l1", "客户预收款（含应收贷方重分类）"),
    ("2211", "Expense.amount_l1 + Payment.amount_l1 + AccountMoveLine", "工资费用计提（CreateExpense）与工资发放付款"),
    ("222101", "Invoice.tax_amount_l1 + AccountMoveLine.credit_l2", "销项发票/销售单过账（一般纳税人销项税额）"),
    ("222102", "Invoice.tax_amount_l1 + AccountMoveLine.debit_l2", "已认证进项专票/采购单/固资购置（可抵扣进项税额）"),
    ("222103", "Invoice.tax_amount_l1 + Payment.amount_l1 + AccountMoveLine", "小规模纳税人销项计提与缴税付款"),
    ("222105", "IncomeTaxDeclaration + Payment.amount_l1 + AccountMoveLine", "月结所得税计提（EngineTax）与所得税缴款"),
    ("222106", "AccountMoveLine.debit_l2", "月末转出未交增值税（vat_transfer_out 借方）"),
    ("222107", "VATDeclaration + Payment.amount_l1 + AccountMoveLine", "未交增值税转出（月结/申报）与增值税缴款"),
    ("222108", "Payment.withholding_tax_amount_l1 + AccountMoveLine", "代扣代缴个人所得税与缴款"),
    ("222110", "SurchargeDeclaration.urban_construction_tax_l1 + Payment.amount_l1", "附加税申报过账（DeclareSurcharge）与城建税缴款"),
    ("222111", "SurchargeDeclaration.education_surcharge_l1 + Payment.amount_l1", "附加税申报过账（DeclareSurcharge）与教育费附加缴款"),
    ("222112", "SurchargeDeclaration.local_education_surcharge_l1 + Payment.amount_l1", "附加税申报过账（DeclareSurcharge）与地方教育附加缴款"),
    ("2221", "AccountMoveLine.credit_l2/debit_l2 + Payment.amount_l1", "各税种计提/申报过账与缴税付款"),
    ("2241", "PersonalAdvance.amount_l1/amount_l2 + PersonalAdvanceRepayment.amount_l1 + AccountMoveLine", "个人垫付（费用/采购/付款/固资）挂账与偿还（RepayPersonalAdvance）"),
    ("2501", "AccountMoveLine.credit_l2/debit_l2", "长期借款取得与偿还凭证"),
    ("3001", "AccountMoveLine.credit_l2 + OpeningBalance", "实收资本注资/期初余额"),
    ("3002", "AccountMoveLine.credit_l2", "资本公积凭证/期初余额"),
    ("3101", "AccountMoveLine.credit_l2", "盈余公积提取/期初余额"),
    ("3103", "AccountMoveLine.credit_l2/debit_l2", "本年利润（月结损益结转 PeriodCloseEngine）"),
    ("3104", "AccountMoveLine.credit_l2/debit_l2", "利润分配（年结 3103→3104 及期初未分配利润）"),
    ("4103", "AccountMoveLine.credit_l2/debit_l2", "本年利润结转凭证"),
    ("4104", "AccountMoveLine.credit_l2/debit_l2", "利润分配凭证"),
    ("5001", "Invoice.amount_without_tax_l1 + SaleOrder.total_price_l1 + AccountMoveLine.credit_l2", "销项发票/销售单过账（record_sale）主营业务收入"),
    ("5051", "AccountMoveLine.credit_l2", "其他业务收入凭证"),
    ("5301", "AccountMoveLine.credit_l2", "营业外收入（小规模增值税减免、固资处置收益等）"),
    ("5401", "SaleItem.unit_cost_l2 + StockMove.total_cost_l2 + AccountMoveLine.debit_l2", "销售出库结转主营业务成本（COGS）"),
    ("540302", "SurchargeDeclaration.urban_construction_tax_l1 + AccountMoveLine.debit_l2", "附加税申报过账（城建税）"),
    ("540303", "SurchargeDeclaration.education_surcharge_l1 + AccountMoveLine.debit_l2", "附加税申报过账（教育费附加）"),
    ("540304", "SurchargeDeclaration.local_education_surcharge_l1 + AccountMoveLine.debit_l2", "附加税申报过账（地方教育附加）"),
    ("5403", "SurchargeDeclaration + Expense.amount_l1 + AccountMoveLine.debit_l2", "税金及附加（附加税申报/印花税等费用单）"),
    ("5601", "Expense.amount_l1 + AccountMoveLine.debit_l2", "销售费用单（含商品维修费/广告费类别）与服务类采购"),
    ("5602", "Expense.amount_l1 + FixedAssetDepreciation.amount_l2 + AccountMoveLine.debit_l2", "管理费用单（含开办费/业务招待费/研究费用）、折旧与摊销"),
    ("5603", "BankTransaction.amount_l1 + Expense.amount_l1 + AccountMoveLine", "财务费用（银行手续费/利息对账生成凭证与费用单）"),
    ("571101", "PersonalAdvance.amount_l1/amount_l2 + Expense.amount_l1 + AccountMoveLine.debit_l2", "税收滞纳金专项凭证（仅认已确认来源）"),
    ("5711", "AccountMoveLine.debit_l2", "营业外支出（固资处置损失、滞纳金等）"),
    ("5801", "IncomeTaxDeclaration + AccountMoveLine.debit_l2", "月结企业所得税计提/冲回（EngineTax / EngineIncomeTax）"),
    ("6001", "Invoice.amount_without_tax_l1 + SaleOrder.total_price_l1 + AccountMoveLine.credit_l2", "销项发票/销售单过账（record_sale）主营业务收入"),
    ("6051", "AccountMoveLine.credit_l2", "其他业务收入凭证"),
    ("6301", "AccountMoveLine.credit_l2", "营业外收入（小规模增值税减免、固资处置收益等）"),
    ("6401", "SaleItem.unit_cost_l2 + StockMove.total_cost_l2 + AccountMoveLine.debit_l2", "销售出库结转主营业务成本（COGS）"),
    ("640302", "SurchargeDeclaration.urban_construction_tax_l1 + AccountMoveLine.debit_l2", "附加税申报过账（城建税）"),
    ("640303", "SurchargeDeclaration.education_surcharge_l1 + AccountMoveLine.debit_l2", "附加税申报过账（教育费附加）"),
    ("640304", "SurchargeDeclaration.local_education_surcharge_l1 + AccountMoveLine.debit_l2", "附加税申报过账（地方教育附加）"),
    ("6403", "SurchargeDeclaration + Expense.amount_l1 + AccountMoveLine.debit_l2", "税金及附加（附加税申报/印花税等费用单）"),
    ("6601", "Expense.amount_l1 + FixedAssetDepreciation.amount_l2 + AccountMoveLine.debit_l2", "管理费用单、折旧与摊销、服务类采购"),
    ("6602", "Expense.amount_l1 + AccountMoveLine.debit_l2", "销售费用单（含商品维修费/广告费类别）"),
    ("6603", "BankTransaction.amount_l1 + Expense.amount_l1 + AccountMoveLine", "财务费用（银行手续费/利息对账凭证与费用单）"),
    ("6711", "PersonalAdvance.amount_l1/amount_l2 + AccountMoveLine.debit_l2", "营业外支出 / 税收滞纳金"),
    ("6801", "IncomeTaxDeclaration + AccountMoveLine.debit_l2", "月结企业所得税计提/冲回（EngineTax / EngineIncomeTax）"),
]

# 2027 版增值税主表行次中文名与原始取数链路说明
VAT_2027_ROW_META: dict[str, tuple[str, str, str, str]] = {
    # row: (行名, 计算公式/来源说明, 底层字段/表, 原始单据入口)
    "0A00": ("全部销售额", "DeclarationFacts.total_revenue（销项发票不含税额 + 无票收入）", "Invoice.amount_without_tax_l1 + SaleOrder(无票)", "销项发票录入（POST /api/invoices）、无票销售单"),
    "0A00a": ("其中：线上交易销售额", "缺口（FormFieldGap，不写 0）", "无输入源", "本账套未采集销售渠道"),
    "0B01": ("销项税额", "DeclarationFacts.output_tax（销项发票票面税额 + 无票税额）", "Invoice.tax_amount_l1 + SaleOrder.tax_amount_l1", "销项发票录入 / 销售单开票"),
    "0B02": ("进项税额", "DeclarationFacts.input_tax（本期已认证可抵扣专票税额）", "Invoice.tax_amount_l1 + Invoice.certification_status_l3 + Invoice.input_tax_deducted_l1", "进项专票录入与认证状态确认"),
    "0B03": ("上期留抵税额", "compute_carry_forward（一般纳税人上期期末留抵；小规模为 0）", "VATDeclaration + AccountMoveLine(222101/222102/222106)", "上期增值税申报快照与 2221 明细账"),
    "0B04": ("进项税额转出", "DeclarationFacts.input_tax_transfer_out；未提供时落缺口（公式内显式按 0 参与并保留缺口提示）", "无自动转出凭证源", "需外部事实提供，否则落缺口"),
    "0B05": ("应抵扣税额合计", "compute_deductible_total = 0B02 + 0B03 - 0B04", "派生自 0B02/0B03/0B04", "公式行（vat_form_2027.py）"),
    "0B06": ("实际抵扣税额", "compute_actual_deduction = min(0B05, 0B01)", "派生自 0B05/0B01", "公式行（vat_form_2027.py）"),
    "0B07": ("按一般计税方法计算的应纳税额", "compute_general_method_tax = 0B01 - 0B06", "派生自 0B01/0B06", "公式行（vat_form_2027.py）"),
    "0B08": ("期末留抵税额", "compute_ending_carry_forward = 0B05 - 0B06", "派生自 0B05/0B06", "公式行（vat_form_2027.py）"),
    "0B09": ("加计抵减额", "缺口（FormFieldGap，不写 0）", "无输入源", "本账套无加计抵减业务事实"),
    "0B10": ("按简易计税方法计算的应纳税额", "缺口（FormFieldGap；小规模本身走 0B01/0B07 口径）", "无一般纳税人简易计税源", "本账套无一般纳税人简易计税项目"),
    "0B11": ("应纳税额减征额", "DeclarationFacts.tax_reduction；无减征事实时落缺口（不写 0）", "policy_engine.calculate_vat 减征结果", "需具备政策依据与减免性质代码"),
    "0B20": ("应纳税额合计", "compute_total_tax_payable = 0B07 - 0B09 + 0B10 - 0B11（缺口项在返回值 gaps 中并列显露）", "派生自 0B07/0B09/0B10/0B11", "公式行（vat_form_2027.py）"),
    "0C01": ("本期抵减预缴税额", "DeclarationFacts.prepaid_offset（compute_vat_prepaid）；无记录时落缺口", "VATDeclaration / Payment(tax_type=vat)", "前期预缴申报/缴税付款记录"),
    "0C02": ("本期应补（退）税额", "compute_supplement_or_refund = 0B20 - 0C01", "派生自 0B20/0C01；落库 VATDeclaration.declared_vat_l1", "公式行 → DeclareVATHandler 落申报快照并过账 vat_transfer_out"),
    "0D01": ("城市维护建设税本期应补（退）税额", "随附列资料（三）附加税费情况表（SurchargeDeclaration）", "SurchargeDeclaration.urban_construction_tax_l1 + Account.urban_tax_rate_tier_l3 + Account.surcharge_halved_l3", "附加税申报（POST /api/tax/surcharge-declaration）→ 借 540302/640302 贷 222110"),
    "0D02": ("教育费附加本期应补（退）费额", "随附列资料（三）附加税费情况表（SurchargeDeclaration）", "SurchargeDeclaration.education_surcharge_l1 + Account.surcharge_halved_l3", "附加税申报（POST /api/tax/surcharge-declaration）→ 借 540303/640303 贷 222111"),
    "0D03": ("地方教育附加本期应补（退）费额", "随附列资料（三）附加税费情况表（SurchargeDeclaration）", "SurchargeDeclaration.local_education_surcharge_l1 + Account.surcharge_halved_l3", "附加税申报（POST /api/tax/surcharge-declaration）→ 借 540304/640304 贷 222112"),
}


# ═══════════════════════════════════════════════════════════════════════════════
# 提取器 1：全库字段级血缘（ORM + REGISTRY + coverage_gaps + violations）
# ═══════════════════════════════════════════════════════════════════════════════

def collect_field_lineage() -> dict[str, Any]:
    from sqlalchemy import inspect as sqla_inspect

    import models
    import models_finance
    import models_knowledge
    import models_reporting
    from lineage.coverage_gaps import GAP_ROWS
    from lineage.loader import DECLARATION_MODULES, load_declarations
    from lineage.registry import REGISTRY, SUFFIX_TIER, validate_invariants

    failures = load_declarations()
    backend_failures = [f for f in failures if not f.startswith("mcp_server")]
    if backend_failures:
        raise RuntimeError(f"血缘声明加载失败: {backend_failures}")

    violations = validate_invariants()
    violations_by_field: dict[str, list[dict[str, str]]] = defaultdict(list)
    violation_list = []
    for v in violations:
        item = {
            "code": v.code,
            "severity": v.severity,
            "rule": v.rule,
            "field": v.field,
            "message": v.message,
        }
        violation_list.append(item)
        violations_by_field[v.field].append(item)
    violation_list.sort(key=lambda v: (v["code"], v["field"], v["message"]))
    for v_items in violations_by_field.values():
        v_items.sort(key=lambda v: (v["code"], v["field"], v["message"]))

    gaps_by_col = {
        g.column: {
            "column": g.column,
            "conclusion": g.conclusion,
            "reason": g.reason,
            "evidence": g.evidence,
        }
        for g in GAP_ROWS
    }

    # 扫描全部 ORM 模型列
    seen_models: set[str] = set()
    tiered_cols: dict[str, dict[str, Any]] = {}
    untagged_numeric_cols: list[dict[str, Any]] = []

    for mod in (models, models_finance, models_reporting, models_knowledge):
        for attr in dir(mod):
            obj = getattr(mod, attr)
            if not (isinstance(obj, type) and hasattr(obj, "__tablename__")):
                continue
            mname = obj.__name__
            if mname in seen_models:
                continue
            seen_models.add(mname)
            mapper = sqla_inspect(obj)
            for col in mapper.columns:
                cname = col.key
                full = f"{mname}.{cname}"
                ctype = type(col.type).__name__
                comment = (col.comment or "").strip()
                suffix = next((s for s in SUFFIX_TIER if cname.endswith(s)), None)
                if suffix is not None:
                    tiered_cols[full] = {
                        "field": full,
                        "model": mname,
                        "table": obj.__tablename__,
                        "column": cname,
                        "tier": SUFFIX_TIER[suffix],
                        "type": ctype,
                        "nullable": bool(col.nullable),
                        "comment": comment,
                    }
                else:
                    # 也保留在 GAP_ROWS 里明确登记的无后缀列（如 Payment.tax_type / tax_period）
                    if full in gaps_by_col:
                        tiered_cols[full] = {
                            "field": full,
                            "model": mname,
                            "table": obj.__tablename__,
                            "column": cname,
                            "tier": "无后缀",
                            "type": ctype,
                            "nullable": bool(col.nullable),
                            "comment": comment,
                        }
                    elif (
                        ctype in ("Numeric", "Float", "Decimal", "Date", "DateTime")
                        and not cname.endswith(("_at", "_id"))
                        and cname not in ("created_at", "updated_at", "deleted_at")
                    ):
                        untagged_numeric_cols.append({
                            "field": full,
                            "model": mname,
                            "table": obj.__tablename__,
                            "column": cname,
                            "type": ctype,
                            "nullable": bool(col.nullable),
                            "comment": comment or "—",
                            "category": _classify_untagged_column(mname, cname),
                        })

    # 整理 REGISTRY 读写与派生关系
    writes_by_field: dict[str, list[dict[str, Any]]] = defaultdict(list)
    reads_by_field: dict[str, list[dict[str, Any]]] = defaultdict(list)
    upstream_map: dict[str, set[str]] = defaultdict(set)
    downstream_map: dict[str, set[str]] = defaultdict(set)

    for w in REGISTRY.writes:
        fp = w.field.path
        rec = {
            "func": f"{w.func_module}.{w.func_qualname}",
            "module": w.func_module,
            "qualname": w.func_qualname,
            "is_derived": bool(w.is_derived),
            "from_fields": list(w.from_fields or []),
            "source": w.source,
        }
        writes_by_field[fp].append(rec)
        for src in rec["from_fields"]:
            upstream_map[fp].add(src)
            downstream_map[src].add(fp)

    for r in REGISTRY.reads:
        fp = r.field.path
        reads_by_field[fp].append({
            "func": f"{r.func_module}.{r.func_qualname}",
            "module": r.func_module,
            "qualname": r.func_qualname,
            "source": r.source,
        })

    # 确保所有在 REGISTRY 出现过的字段也纳入
    all_field_keys = sorted(
        set(tiered_cols.keys()) | set(writes_by_field.keys()) | set(reads_by_field.keys()),
        key=lambda k: (k.split(".")[0], k.split(".")[1]),
    )

    fields_rows: list[dict[str, Any]] = []
    status_counts: dict[str, int] = defaultdict(int)
    tier_counts: dict[str, int] = defaultdict(int)

    for fp in all_field_keys:
        meta = tiered_cols.get(fp) or {
            "field": fp,
            "model": fp.split(".")[0],
            "table": "—",
            "column": fp.split(".")[1] if "." in fp else fp,
            "tier": next((t for s, t in SUFFIX_TIER.items() if fp.endswith(s)), "无后缀"),
            "type": "—",
            "nullable": True,
            "comment": "",
        }
        ws = _dedup_records(writes_by_field.get(fp, []))
        rs = _dedup_records(reads_by_field.get(fp, []))
        gap = gaps_by_col.get(fp)
        vs = violations_by_field.get(fp, [])

        if gap:
            status = gap["conclusion"]
        elif vs:
            status = f"预期告警({vs[0]['code']})"
        elif ws and rs:
            status = "完整闭环"
        elif ws and not rs:
            status = "已写未声明读"
        elif rs and not ws:
            status = "已读未声明写"
        else:
            status = "未覆盖"

        status_counts[status] += 1
        tier_counts[meta["tier"]] += 1

        fields_rows.append({
            **meta,
            "status": status,
            "writers": ws,
            "readers": rs,
            "upstream": sorted(upstream_map.get(fp, set())),
            "downstream": sorted(downstream_map.get(fp, set())),
            "gap": gap,
            "violations": vs,
            "report_refs": [],  # 稍后由报表/税务提取器反向回填
        })

    untagged_numeric_cols.sort(key=lambda x: x["field"])

    return {
        "declaration_module_count": len(DECLARATION_MODULES),
        "model_count": len(seen_models),
        "total_write_decls": len(REGISTRY.writes),
        "total_read_decls": len(REGISTRY.reads),
        "unique_written_fields": len(writes_by_field),
        "unique_read_fields": len(reads_by_field),
        "status_counts": dict(status_counts),
        "tier_counts": dict(tier_counts),
        "violations": violation_list,
        "gaps": [gaps_by_col[g.column] for g in GAP_ROWS],
        "fields": fields_rows,
        "untagged_numeric_cols": untagged_numeric_cols,
    }


def _dedup_records(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    out = []
    for r in recs:
        from_fields = sorted(r.get("from_fields", ()))
        key = (r["func"], r.get("is_derived", False), tuple(from_fields))
        if key not in seen:
            seen.add(key)
            item = dict(r)
            if "from_fields" in item:
                item["from_fields"] = from_fields
            out.append(item)
    out.sort(key=lambda x: (x["func"], bool(x.get("is_derived", False)), tuple(x.get("from_fields", ()))))
    return out


def _classify_untagged_column(model: str, col: str) -> str:
    if model == "InvoiceIntake":
        return "收件箱草稿（确认后写入正式 Invoice.*_l1）"
    if model == "ReturnAllocation":
        return "退货分摊台账（内部累计差额核算表）"
    if model == "HistoricalTaxEvidence":
        return "历史外部税务证据（不记账）"
    if model in ("ReportSourceLink", "ReportWarning"):
        return "报表快照/告警元记录（只读留痕）"
    if model in ("AccountPeriod", "VATDeclaration", "IncomeTaxDeclaration"):
        return "期间起止边界（属期元数据）"
    if model == "VatBusinessInfo":
        return "2027 增值税业务信息采集字段"
    if model == "EntityQualificationFact":
        return "小微企业资格事实采集（带 L1 注释，单位元）"
    if model in ("ProjectCostTransfer", "TaxPaymentRegistration", "TaxpayerTypeHistory"):
        return "业务/申报/生效日期（辅助审计日）"
    if model in ("Inventory", "User"):
        return "系统维护时间戳"
    return "非层级辅助列"


# ═══════════════════════════════════════════════════════════════════════════════
# 提取器 2：三大财务报表逐行溯源（会小企 01 / 02 / 03 表）
# ═══════════════════════════════════════════════════════════════════════════════

def collect_financial_reports() -> dict[str, Any]:
    from account_codes import CHART_OF_ACCOUNTS
    from reports.cash_flow_lines import CASH_FLOW_ITEMS
    from reports.cwbb_lines import (
        CWBB_BALANCE_SHEET_LINES,
        CWBB_CASH_FLOW_LINES,
        CWBB_INCOME_STATEMENT_LINES,
    )
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.definitions.income_statement import INCOME_STATEMENT

    coa_map = {code: name for code, name, *_ in CHART_OF_ACCOUNTS}
    coa_map.setdefault("1411", "周转材料（未建账科目）")
    cf_item_map = {item.code: item for item in CASH_FLOW_ITEMS}

    bs_map = {f.key: f for f in BALANCE_SHEET}
    is_map = {f.key: f for f in INCOME_STATEMENT}
    cf_map = {f.key: f for f in CASH_FLOW}

    def explain_field(field_map: dict[str, Any], key: str, visited: set[str] | None = None) -> dict[str, Any]:
        visited = set(visited or ())
        f = field_map.get(key)
        if f is None:
            return {
                "formula_text": f"未在 DSL 定义（{key}）",
                "codes": [],
                "deps_chain": [],
                "tables_fields": [],
                "origins": [],
                "transform": "",
                "has_dual": False,
                "dual_desc": "",
            }
        if key in visited:
            return {"formula_text": f"(循环引用 {key})", "codes": [], "deps_chain": [], "tables_fields": [], "origins": [], "transform": "", "has_dual": False, "dual_desc": ""}
        visited.add(key)

        src = f.source
        fname = src.formula.name
        codes: list[str] = []
        tables_fields: list[str] = []
        origins: list[str] = []
        deps_chain: list[str] = []
        has_dual = False
        dual_desc = ""

        if fname == "DUAL_SOURCE":
            has_dual = True
            p_desc = _describe_source_brief(src.primary, coa_map)
            s_desc = _describe_source_brief(src.secondary, coa_map)
            dual_desc = f"主源：{p_desc}；对账源：{s_desc}"
            # 继续剖析 primary
            src = src.primary
            fname = src.formula.name

        formula_cn = FORMULA_LABELS.get(fname, fname)
        bucket_cn = BUCKET_LABELS.get(src.bucket.value, src.bucket.value)

        if fname in ("CUM_BALANCE", "CUM_CREDIT", "PERIOD_NET"):
            codes.extend(src.codes)
            prefix_tag = "（含子科目）" if src.prefix_match else "（精确科目）"
            formula_text = f"{formula_cn} [{bucket_cn}]{prefix_tag}"
        elif fname == "COMPOSITE":
            part_descs = []
            for p in src.parts:
                codes.extend(p.codes)
                sign_s = "+" if p.sign > 0 else "-"
                side_cn = "借方" if p.side == "debit" else "贷方"
                part_descs.append(f"{sign_s}({'/'.join(p.codes)} {side_cn})")
            formula_text = f"{formula_cn} [{bucket_cn}]：{' '.join(part_descs)}"
        elif fname == "SUM_FIELDS":
            expr_parts = []
            for dep in src.deps:
                sign = src.signs.get(dep, 1)
                expr_parts.append(f"{'+' if sign > 0 else '-'}{dep}")
                sub = explain_field(field_map, dep, visited)
                codes.extend(sub["codes"])
                tables_fields.extend(sub["tables_fields"])
                origins.extend(sub["origins"])
                deps_chain.append(dep)
            formula_text = f"{formula_cn}：{' '.join(expr_parts)}"
        elif fname == "EXPENSE_CATEGORY":
            codes.extend(src.codes)
            cats = "、".join(src.expense_categories)
            formula_text = f"{formula_cn}（科目 {'/'.join(src.codes)} + 费用类别∈{{{cats}}}）"
            tables_fields.append("Expense.category + Expense.amount_l1 + AccountMoveLine.debit_l2")
            origins.append(f"费用单（CreateExpense，选定类别：{cats}）→ 过账分录")
        elif fname == "BANK_FINANCIAL":
            codes.extend(src.codes)
            formula_text = f"{formula_cn}（科目 {'/'.join(src.codes)}，仅认银行流水确认的利息）"
            tables_fields.append("BankTransaction.amount_l1 + AccountMoveLine.debit_l2/credit_l2")
            origins.append("银行流水利息/对账确认生成凭证（不含未分类财务费用）")
        elif fname == "CLASSIFIED_SUM":
            cf_codes = list(src.codes)
            formula_text = f"{formula_cn}（项目码 {', '.join(cf_codes)}）"
            tables_fields.append("BankTransaction.amount_l1 + BankTransaction.cash_flow_item_code_l2 + BankTransactionClassification + CashFlowTransaction.amount_l1")
            origins.append("银行流水自动分类 / 人工认领分类（#384）/ 现金收付款流水")
        elif fname == "OPENING":
            formula_text = f"{formula_cn}（OpeningBalance.{src.key}）"
            tables_fields.append(f"OpeningBalance.{src.key}_l1")
            origins.append("期初余额录入（POST /api/opening-balances）")
        elif fname == "ESCAPE_HATCH":
            rname = getattr(src.resolver, "__name__", str(src.resolver))
            rmod = getattr(src.resolver, "__module__", "")
            formula_text = f"{formula_cn}（{rmod}.{rname}）"
            tf, orig, extra_codes = _explain_escape_hatch(rname)
            codes.extend(extra_codes)
            tables_fields.extend(tf)
            origins.extend(orig)
        elif fname == "INVOICE_TAX_NET":
            formula_text = formula_cn
            tables_fields.append("Invoice.tax_amount_l1 + Invoice.certification_status_l3")
            origins.append("销项发票税额 − 已认证进项专票税额")
        else:
            formula_text = f"{formula_cn} ({fname})"

        # Transform 说明
        transform_text = ""
        if f.transform is not None:
            tf_name = f.transform.formula.name
            if tf_name == "POSITIVE_PART":
                transform_text = "取正部 max(值, 0)"
            elif tf_name == "NEGATIVE_PART":
                transform_text = "取负部绝对值 |min(值, 0)|" if f.transform.abs else "取负部 min(值, 0)"
            elif tf_name == "OPENING_FALLBACK":
                transform_text = f"无凭证时回退期初 OpeningBalance.{f.transform.opening_key}"
                tables_fields.append(f"OpeningBalance.{f.transform.opening_key}")
            elif tf_name == "SUBACCOUNT_FALLBACK":
                subs = f.transform.subaccount_codes
                codes.extend(subs)
                transform_text = f"主科目为 0 时回退 {len(subs)} 个子科目合计"
            elif tf_name == "NEGATE":
                transform_text = "符号取反（-值）"
            else:
                transform_text = tf_name

        # 根据科目自动补齐底层表与原始单据入口
        uniq_codes = _dedup_list(codes)
        for c in uniq_codes:
            tf_s, orig_s = _origin_for_subject(c)
            if tf_s:
                tables_fields.append(tf_s)
            if orig_s:
                origins.append(orig_s)

        return {
            "formula_text": formula_text,
            "codes": uniq_codes,
            "deps_chain": _dedup_list(deps_chain),
            "tables_fields": _dedup_list(tables_fields),
            "origins": _dedup_list(origins),
            "transform": transform_text,
            "has_dual": has_dual,
            "dual_desc": dual_desc,
        }

    def build_statement(statement_id: str, statement_name: str, lines: tuple, field_map: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for ln in lines:
            dsl_keys = tuple(getattr(ln, "dsl_keys", ()))
            missing_dsl = tuple(getattr(ln, "missing_dsl", ()))
            flags = []
            if getattr(ln, "display_abs", False):
                flags.append("展示取正(display_abs)")
            if getattr(ln, "display_negate", False):
                flags.append("支出正数列示(display_negate)")
            if getattr(ln, "exclude_opening", False):
                flags.append("排除未分类期初(exclude_opening)")
            if getattr(ln, "inventory_gap_pending", False):
                flags.append("缺分类转待确认")
            if getattr(ln, "financial_detail_moves", False):
                flags.append("附财务费用明细凭证")
            if missing_dsl:
                flags.append(f"DSL缺口: {', '.join(missing_dsl)}")

            if not dsl_keys and not missing_dsl:
                rows.append({
                    "statement_id": statement_id,
                    "statement_name": statement_name,
                    "line_no": ln.line_no,
                    "line_name": ln.name,
                    "dsl_keys": [],
                    "status": "官方固有空行",
                    "formula": "官方表样固有行，本账套无取数",
                    "transform": "—",
                    "subjects": [],
                    "tables_fields": [],
                    "origins": ["本账套无此类业务（留空 / not_applicable，不猜 0）"],
                    "flags": flags,
                    "note": getattr(ln, "source_note", "") or "",
                })
                continue

            formulas, transforms, codes, tfs, origs = [], [], [], [], []
            for k in dsl_keys:
                info = explain_field(field_map, k)
                prefix = f"{k}: " if len(dsl_keys) > 1 else ""
                formulas.append(f"{prefix}{info['formula_text']}")
                if info["transform"]:
                    transforms.append(f"{prefix}{info['transform']}")
                codes.extend(info["codes"])
                tfs.extend(info["tables_fields"])
                origs.extend(info["origins"])

            if missing_dsl:
                formulas.append(f"【已登记缺口】legacy 含 {', '.join(missing_dsl)}，DSL 暂未定义")

            uniq_codes = _dedup_list(codes)
            subjects = [f"{c} {coa_map.get(c, '（子科目/未建账）')}" for c in uniq_codes]
            status = "含已登记缺口" if missing_dsl else "DSL 已接入"
            if statement_id == "cash_flow":
                cf_code = getattr(ln, "code", "")
                item = cf_item_map.get(cf_code)
                if item and not item.classifiable:
                    status = "汇总计算行"

            rows.append({
                "statement_id": statement_id,
                "statement_name": statement_name,
                "line_no": ln.line_no,
                "line_name": ln.name,
                "dsl_keys": list(dsl_keys),
                "status": status,
                "formula": "；".join(formulas),
                "transform": "；".join(transforms) if transforms else "—",
                "subjects": subjects,
                "tables_fields": _dedup_list(tfs),
                "origins": _dedup_list(origs),
                "flags": flags,
                "note": getattr(ln, "source_note", "") or "",
            })
        return rows

    bs_rows = build_statement("balance_sheet", "资产负债表（会小企01表）", CWBB_BALANCE_SHEET_LINES, bs_map)
    is_rows = build_statement("income_statement", "利润表（会小企02表）", CWBB_INCOME_STATEMENT_LINES, is_map)
    cf_rows = build_statement("cash_flow", "现金流量表（会小企03表）", CWBB_CASH_FLOW_LINES, cf_map)

    return {
        "balance_sheet": bs_rows,
        "income_statement": is_rows,
        "cash_flow": cf_rows,
        "all_rows": bs_rows + is_rows + cf_rows,
    }


def _describe_source_brief(src: Any, coa_map: dict[str, str]) -> str:
    if src is None:
        return "—"
    fname = src.formula.name
    if fname == "SQL_SOURCE":
        return f"独立 SQL（{src.sql_label}）"
    if src.codes:
        return f"{FORMULA_LABELS.get(fname, fname)}({','.join(src.codes)})"
    return FORMULA_LABELS.get(fname, fname)


def _explain_escape_hatch(resolver_name: str) -> tuple[list[str], list[str], list[str]]:
    if resolver_name == "_resolve_ending_cash":
        return (
            ["AccountMoveLine(1001)", "OpeningBalance.cash_balance_l1", "Receipt.amount_l1", "Payment.amount_l1"],
            ["优先 1001 科目分录余额；无凭证无银行账户时回退 期初现金+收款-付款"],
            ["1001"],
        )
    if resolver_name == "_resolve_ending_bank":
        return (
            ["AccountMoveLine(1002)", "OpeningBalance.bank_balance_l1", "BankTransaction.amount_l1"],
            ["优先 1002 科目分录余额；无凭证时回退 期初银行+银行流水净额"],
            ["1002"],
        )
    if resolver_name == "inventory_value":
        return (
            ["AccountMoveLine(1403/1405/4001)", "StockMove.total_cost_l2", "OpeningBalance.inventory_value_l1"],
            ["总账存货科目余额（1403/1405/4001）与 StockMove 流水核对"],
            ["1403", "1405"],
        )
    if resolver_name == "_resolve_cumulative_profit":
        return (
            ["AccountMoveLine(损益全科目)"],
            ["crud/finance/_profit.py::compute_cumulative_profit，与月结所得税税基同源"],
            ["6001", "6051", "6401", "6403", "6601", "6602", "6603", "6301", "6711"],
        )
    return ([f"resolver:{resolver_name}"], [f"自定义解析函数 {resolver_name}"], [])


def _origin_for_subject(code: str) -> tuple[str, str]:
    for prefix, tf, orig in SUBJECT_ORIGIN_MAP:
        if code == prefix or code.startswith(prefix):
            return tf, orig
    return ("AccountMoveLine.debit_l2/credit_l2", f"科目 {code} 总账分录")


def _dedup_list(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# 提取器 3：税务申报表逐栏溯源（2027 新版 / 2026 旧版 / 附加税 / 所得税 / 折旧 / 业务信息）
# ═══════════════════════════════════════════════════════════════════════════════

def collect_tax_declarations() -> dict[str, Any]:
    from sqlalchemy import inspect as sqla_inspect

    import models_finance
    from policy.vat_form_2027 import (
        COLUMN_GENERAL,
        COLUMN_IMMEDIATE_REFUND,
        KNOWN_GAPS,
        MAIN_FORM_ROWS,
        SURCHARGE_ROWS,
    )

    # 3.1 2027 版增值税及附加税费申报表主表（程序化读 MAIN_FORM_ROWS + KNOWN_GAPS）
    vat_2027_rows = []
    for rcode in MAIN_FORM_ROWS:
        name, formula, tf, orig = VAT_2027_ROW_META.get(rcode, (rcode, "—", "—", "—"))
        gen_gap = KNOWN_GAPS.get((rcode, COLUMN_GENERAL))
        imm_gap = KNOWN_GAPS.get((rcode, COLUMN_IMMEDIATE_REFUND))
        if rcode in SURCHARGE_ROWS:
            imm_status = "表样不填（——）"
        elif imm_gap:
            imm_status = f"显式缺口：{imm_gap}"
        else:
            imm_status = "显式缺口：本账套无即征即退业务事实"

        if gen_gap:
            status = "结构性缺口(KNOWN_GAPS)"
        elif rcode in ("0B04", "0B11", "0C01"):
            status = "有事实填报/缺事实落缺口"
        elif rcode in ("0B05", "0B06", "0B07", "0B08", "0B20", "0C02"):
            status = "公式派生行"
        elif rcode in SURCHARGE_ROWS:
            status = "联动附加税表"
        else:
            status = "事实直取"

        vat_2027_rows.append({
            "form": "2027版增值税主表（公告2026年第24号）",
            "row_no": rcode,
            "row_name": name,
            "status": status,
            "formula": formula,
            "tables_fields": tf,
            "origins": orig,
            "gap_note": f"一般项目：{gen_gap}" if gen_gap else f"即征即退列：{imm_status}",
        })

    # 3.2 2026 版增值税旧表与申报快照
    vat_2026_rows = [
        ("row_1 / row_2", "按适用税率计税销售额", "事实直取", "VATResult.total_revenue_l1（发票汇总）", "Invoice.amount_without_tax_l1 + SaleOrder(无票)", "销项发票 + 无票销售单", "2026 及以前属期适用（resolve_form_version）"),
        ("row_11", "销项税额", "事实直取", "VATResult.tax_payable_gross", "Invoice.tax_amount_l1", "销项发票票面税额", "—"),
        ("row_12", "进项税额", "事实直取", "input_tax_l1（必传，缺值报 TRUTH_SOURCE_FIELD_MISSING）", "Invoice.tax_amount_l1 + Invoice.certification_status_l3", "已认证可抵扣进项专票", "—"),
        ("row_13", "上期留抵税额", "事实直取", "carry_forward_l1（compute_carry_forward，必传）", "VATDeclaration + AccountMoveLine(2221)", "上期申报留抵 / 总账 2221", "—"),
        ("row_17", "应抵扣税额合计", "公式派生行", "row_12 + row_13", "派生自进项税额与上期留抵", "policy/declaration_mapper.py", "—"),
        ("row_18", "实际抵扣税额", "公式派生行", "min(row_17, row_11)", "派生自 row_17 / row_11", "policy/declaration_mapper.py", "—"),
        ("row_19 / row_24 / row_32 / row_34", "应纳税额 / 本期应补（退）税额", "公式派生行", "VATResult.tax_payable（扣除预缴 tax_paid）", "VATDeclaration.declared_vat_l1 / VATDeclaration.system_vat_l1", "DeclareVATHandler 落申报快照并过账 vat_transfer_out", "旧表 row_3~5/14/21~23/25/27/30 恒 0（历史口径）"),
        ("row_20", "期末留抵税额", "公式派生行", "max(row_17 - row_18, 0)", "派生自 row_17 / row_18", "policy/declaration_mapper.py", "—"),
    ]

    # 3.3 附加税费申报表
    surcharge_rows = [
        ("城建税", "城市维护建设税", "事实直取+政策计算", "实缴增值税 × 城建税率（7%/5%/1%）× 六税两费减半系数", "VATDeclaration.declared_vat_l1 + Account.urban_tax_rate_tier_l3 + Account.surcharge_halved_l3 → SurchargeDeclaration.urban_construction_tax_l1", "DeclareSurcharge（必须先有 VATDeclaration）→ 借 540302/640302 贷 222110", "修改重报会冲红旧凭证并级联修正月结与所得税"),
        ("教育费附加", "教育费附加", "事实直取+政策计算", "实缴增值税 × 3% × 六税两费减半系数（月≤10万/季≤30万免征）", "VATDeclaration.declared_vat_l1 + Account.surcharge_halved_l3 → SurchargeDeclaration.education_surcharge_l1", "DeclareSurcharge → 借 540303/640303 贷 222111", "同上"),
        ("地方教育附加", "地方教育附加", "事实直取+政策计算", "实缴增值税 × 2% × 六税两费减半系数（月≤10万/季≤30万免征）", "VATDeclaration.declared_vat_l1 + Account.surcharge_halved_l3 → SurchargeDeclaration.local_education_surcharge_l1", "DeclareSurcharge → 借 540304/640304 贷 222112", "同上"),
    ]

    # 3.4 企业所得税预缴申报表 A200000
    income_tax_rows = [
        ("row_1", "营业收入", "联动利润表", "generate_income_statement.revenue（会计准则口径）", "AccountMoveLine(6001/6051)", "销项发票/销售单 → 利润表第1行", "必传，缺值报 TRUTH_SOURCE_FIELD_MISSING"),
        ("row_2", "营业成本", "联动利润表", "generate_income_statement.cost_of_goods_sold", "AccountMoveLine(6401) + SaleItem.unit_cost_l2", "销售出库 COGS → 利润表第2行", "必传"),
        ("row_3", "期间费用（不含税金及附加）", "联动利润表", "total_operating_expenses - tax_surcharges", "AccountMoveLine(6601/6602/6603)", "费用单/折旧/银行手续费 → 利润表第11/14/18行", "必传"),
        ("row_4 / row_9", "利润总额 / 实际利润额", "联动利润表", "generate_income_statement.gross_profit_total", "AccountMoveLine(损益全科目)", "利润表第30行（与月结所得税同源）", "简化口径，不自动做纳税调增/调减"),
        ("row_10", "税率", "政策判定", "policy_income_tax（小微 5% / 标准 25%，需核验小微三项资格）", "EntityQualificationFact.total_assets_yuan + Account.employee_count_l3 + Account.total_assets_l3", "资格事实采集 + 利润额判定（未确认时返回 small_micro_unconfirmed）", "缺资格时不猜小微优惠"),
        ("row_11", "应纳所得税额", "公式派生行", "实际利润额 × 法定税率", "policy_engine.calculate_income_tax", "IncomeTaxResult.tax_payable", "—"),
        ("row_12", "减免所得税额", "政策计算", "小微企业应纳税所得额减按 25% 计入、20% 税率差额", "EntityQualificationFact + policy_income_tax", "IncomeTaxResult.reduction_amount", "—"),
        ("row_14 (A200000第30行)", "本年累计已预缴所得税额", "申报快照累计", "同年此前各期最新 IncomeTaxDeclaration 的 (declared_prepaid_cumulative_l1 + tax_supplement_l1)", "IncomeTaxDeclaration.declared_prepaid_cumulative_l1 + IncomeTaxDeclaration.tax_supplement_l1", "历史所得税申报快照（不拿账面计提代替实缴）", "—"),
        ("A200000第32行 / A100000第38行", "本期应补（退）所得税额", "公式派生行", "年初至今累计实际应纳 − 本年累计已预缴", "IncomeTaxDeclaration.tax_supplement_l1（落库快照）", "DeclareIncomeTax（不直接过账；计提在月结 EngineTax）", "按 1月1日 至本属期末重算累计税基"),
    ]

    # 3.5 资产加速折旧明细表 A201020
    depreciation_rows = [
        ("资产名称/类别", "资产名称与类别", "事实直取", "FixedAsset.name + _require_asset_category(asset)", "FixedAsset.name + FixedAsset.category", "固定资产卡片（缺类别直接报 TRUTH_SOURCE_FIELD_MISSING，不填中性值）", "—"),
        ("原值", "资产原值", "事实直取", "FixedAsset.original_value_l1", "FixedAsset.original_value_l1", "固定资产购置发票/建卡入口", "—"),
        ("折旧方法与年限", "折旧方法 / 预计使用年限 / 残值率", "政策配置", "FixedAsset.depreciation_method_l3 / useful_life_l3 / salvage_rate_l3", "FixedAsset.*_l3", "固定资产卡片配置", "—"),
        ("本期折旧额", "本期折旧额", "引擎计算", "AccountingEngine.calculate_depreciation_straight_line", "FixedAsset.original_value_l1/start_date_l1/*_l3", "在用资产按启用日至季末月数测算", "—"),
        ("累计折旧额", "期末累计折旧", "引擎计算/流水", "在折旧期内用测算累计；超期取 MAX(FixedAssetDepreciation.accumulated_after_l2)", "FixedAssetDepreciation.accumulated_after_l2", "固定资产折旧流水表", "—"),
    ]

    # 3.6 2027 增值税业务信息表采集面（动态读 ORM 列）
    vbi_rows = []
    vbi_mapper = sqla_inspect(models_finance.VatBusinessInfo)
    vbi_skip = {"id", "account_id", "period", "created_at", "updated_at"}
    for col in vbi_mapper.columns:
        if col.key in vbi_skip:
            continue
        is_derived = col.key == "taxpayer_qualification"
        vbi_rows.append({
            "form": "2027增值税业务信息表（VatBusinessInfo）",
            "row_no": col.key,
            "row_name": (col.comment or col.key).split("；")[0][:40],
            "status": "支持身份历史推导+人工覆写" if is_derived else "人工采集（未填保持 NULL）",
            "formula": "derive_taxpayer_qualification(TaxpayerTypeHistory) 或人工录入" if is_derived else "POST / PUT 增值税业务信息表直存，绝不给默认值",
            "tables_fields": f"VatBusinessInfo.{col.key}" + (" ← TaxpayerTypeHistory.taxpayer_type_l3" if is_derived else ""),
            "origins": "身份历史表推导或业务信息表采集入口（crud/vat_business_info.py）" if is_derived else "增值税业务信息表采集入口（crud/vat_business_info.py）",
            "gap_note": (col.comment or "未采集保持 NULL，不给默认值"),
        })

    def _pack(form_name: str, items: list[tuple]) -> list[dict[str, Any]]:
        return [
            {
                "form": form_name,
                "row_no": r[0],
                "row_name": r[1],
                "status": r[2],
                "formula": r[3],
                "tables_fields": r[4],
                "origins": r[5],
                "gap_note": r[6],
            }
            for r in items
        ]

    all_tax = (
        vat_2027_rows
        + _pack("2026版增值税主表（旧表）", vat_2026_rows)
        + _pack("附加税费申报表", surcharge_rows)
        + _pack("企业所得税预缴申报表（A200000）", income_tax_rows)
        + _pack("资产加速折旧明细表（A201020）", depreciation_rows)
        + vbi_rows
    )

    return {
        "vat_2027": vat_2027_rows,
        "vat_2026": _pack("2026版增值税主表（旧表）", vat_2026_rows),
        "surcharge": _pack("附加税费申报表", surcharge_rows),
        "income_tax": _pack("企业所得税预缴申报表（A200000）", income_tax_rows),
        "depreciation": _pack("资产加速折旧明细表（A201020）", depreciation_rows),
        "vat_business_info": vbi_rows,
        "all_rows": all_tax,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# 双向打通：把报表/税务行次反向挂回字段级血缘，实现「改一个字段影响哪些报表」
# ═══════════════════════════════════════════════════════════════════════════════

def link_fields_to_reports(field_data: dict[str, Any], fin_data: dict[str, Any], tax_data: dict[str, Any]) -> None:
    for f in field_data["fields"]:
        fp = f["field"]
        col_short = f["column"]
        model_name = f["model"]
        refs: list[str] = []

        # 匹配三大财务报表行
        for r in fin_data["all_rows"]:
            joined = " ".join(r["tables_fields"])
            if fp in joined or (model_name in joined and col_short in joined):
                refs.append(f"{r['statement_name']} 第{r['line_no']}行「{r['line_name']}」")

        # 匹配税务申报表栏次
        for t in tax_data["all_rows"]:
            tf = t["tables_fields"]
            if fp in tf or (model_name in tf and col_short in tf):
                refs.append(f"{t['form']} {t['row_no']}「{t['row_name']}」")

        f["report_refs"] = _dedup_list(refs)


# ═══════════════════════════════════════════════════════════════════════════════
# 渲染器 1：Markdown 权威总表
# ═══════════════════════════════════════════════════════════════════════════════

def _md_esc(text: str) -> str:
    return (text or "—").replace("|", "\\|").replace("\n", " ").strip() or "—"


def render_markdown(data: dict[str, Any]) -> str:
    fl = data["field_lineage"]
    fin = data["financial_reports"]
    tax = data["tax_declarations"]

    lines: list[str] = []
    lines.append("---")
    lines.append("doc-type: snapshot")
    lines.append("---")
    lines.append("")
    lines.append("# 全链路数据血缘追溯表")
    lines.append("")
    lines.append("> **职责范围**：项目唯一的全链路血缘追溯总表（snapshot），同源打通两头——")
    lines.append("> ① 数据库字段级血缘（全部带层级 `_l1~_l4` 列与显式退出列的写入、派生、读取关系）；")
    lines.append("> ② 对外报表与税务申报逐行溯源（三大财务报表 107 行 + 税务申报 6 张表逐栏倒推至公式、科目、源表与原始单据入口）。")
    lines.append("> **生成方式**：本文件与同目录交互式工作台 [血缘追溯表.html](血缘追溯表.html) 均由 `python scripts/generate_lineage_table.py` 直接从真实代码提取生成，禁止手工修改表格数据；代码变更后重新运行该命令更新。")
    lines.append("> **关联权威**：分层原则见 [单一真相源原则.md](单一真相源原则.md)；差额口径见 [差额可解释原则.md](差额可解释原则.md)；业务传播链见 [数据因果链.md](数据因果链.md)；字段空/0 允许状态见 [字段状态矩阵.md](字段状态矩阵.md)。")
    lines.append("")
    lines.append("---")
    lines.append("")

    # ── 一、总览与健康指标 ──
    lines.append("## 一、总览与健康指标")
    lines.append("")
    lines.append("| 维度 | 指标 | 当前数值 | 说明 |")
    lines.append("|---|---|---:|---|")
    lines.append(f"| 字段血缘 | 扫描数据模型数 | {fl['model_count']} | `models*.py` 全部 SQLAlchemy ORM 模型 |")
    lines.append(f"| 字段血缘 | 已接入声明模块数 | {fl['declaration_module_count']} | `backend/lineage/loader.py::DECLARATION_MODULES` |")
    lines.append(f"| 字段血缘 | 总追踪字段数（含退出） | {len(fl['fields'])} | 全库带 `_l1~_l4` 列 + 显式退出列 |")
    lines.append(f"| 字段血缘 | 写入/派生声明（`@writes`/`@derives`） | {fl['total_write_decls']} | 覆盖 {fl['unique_written_fields']} 个唯一写入字段 |")
    lines.append(f"| 字段血缘 | 读取声明（`@reads`） | {fl['total_read_decls']} | 覆盖 {fl['unique_read_fields']} 个唯一读取字段 |")
    lines.append(f"| 字段血缘 | 显式退出项（`coverage_gaps.py`） | {len(fl['gaps'])} | 与不变量门禁同源，无第二套豁免 |")
    lines.append(f"| 字段血缘 | 不变量告警（TS01–TS05） | {len(fl['violations'])} | 0 ERROR，{len(fl['violations'])} 条已登记预期 WARNING（银行余额 L1→L4 跳层） |")
    lines.append(f"| 财务报表 | 资产负债表（会小企01表） | {len(fin['balance_sheet'])} 行 | 来自 `reports/cwbb_lines.py` + `definitions/balance_sheet.py` |")
    lines.append(f"| 财务报表 | 利润表（会小企02表） | {len(fin['income_statement'])} 行 | 来自 `reports/cwbb_lines.py` + `definitions/income_statement.py` |")
    lines.append(f"| 财务报表 | 现金流量表（会小企03表） | {len(fin['cash_flow'])} 行 | 来自 `reports/cash_flow_lines.py` + `definitions/cash_flow.py` |")
    lines.append(f"| 税务申报 | 税务申报追踪栏次合计 | {len(tax['all_rows'])} 栏 | 2027 新版主表 {len(tax['vat_2027'])} + 2026 旧表 {len(tax['vat_2026'])} + 附加税 {len(tax['surcharge'])} + 所得税 {len(tax['income_tax'])} + 折旧明细 {len(tax['depreciation'])} + 业务信息表 {len(tax['vat_business_info'])} |")
    lines.append(f"| 盘点附录 | 无层级后缀数值/日期列 | {len(fl['untagged_numeric_cols'])} 列 | 草稿、分摊台账、外部证据、属期边界等（见 §2.2） |")
    lines.append("")

    # 状态分布小表
    lines.append("### 1.1 字段血缘覆盖状态分布")
    lines.append("")
    lines.append("| 状态 | 字段数 | 含义 |")
    lines.append("|---|---:|---|")
    status_explain = {
        "完整闭环": "同时具备写入（`@writes`/`@derives`）与读取（`@reads`）声明",
        "已写未声明读": "已有写入声明；下游多为列表/详情回显或报表通过总账间接取数",
        "已读未声明写": "已有读取声明，写入路径需结合原始建账/迁移或外部录入确认",
        "预期告警(TS04)": "已在 `test_lineage_registry.py::ACK_TS04_FIELDS` 显式确认的 L1→L4 缓存派生",
        "退出-非真相源": "状态位或主数据文本，不参与数值推导，永久退出血缘",
        "退出-候选退役": "生产代码零引用或遗留形状，待重建评估退役",
    }
    for st, cnt in sorted(fl["status_counts"].items(), key=lambda x: (-x[1], x[0])):
        lines.append(f"| {_md_esc(st)} | {cnt} | {_md_esc(status_explain.get(st, '—'))} |")
    lines.append("")

    # ── 二、视角一：全库字段级血缘总表 ──
    lines.append("---")
    lines.append("")
    lines.append("## 二、视角一：全库字段级血缘总表（自底向上）")
    lines.append("")
    lines.append("### 2.1 带层级字段与显式退出列全表")
    lines.append("")
    lines.append("| 模型.字段 | 层级 | 状态 | 写入入口 / 派生上游（`@writes`/`@derives`） | 读取去向（`@reads`） | 直接关联报表/税务行 | 字段说明 |")
    lines.append("|---|---|---|---|---|---|---|")
    for f in fl["fields"]:
        w_parts = []
        for w in f["writers"]:
            if w["is_derived"] and w["from_fields"]:
                w_parts.append(f"`{w['func']}` ← {', '.join(w['from_fields'])}")
            else:
                w_parts.append(f"`{w['func']}`")
        w_str = "<br>".join(w_parts) if w_parts else "—"
        r_str = "<br>".join(f"`{r['func']}`" for r in f["readers"]) if f["readers"] else "—"
        if f["report_refs"]:
            shown = f["report_refs"][:4]
            extra = f"（共 {len(f['report_refs'])} 处，详见 HTML）" if len(f["report_refs"]) > 4 else ""
            ref_str = "；".join(shown) + extra
        else:
            ref_str = "—"
        comment = f["comment"]
        if f["gap"]:
            comment = f"【{f['gap']['conclusion']}】{f['gap']['reason']}"
        lines.append(
            f"| `{f['field']}` | {_md_esc(TIER_LABELS.get(f['tier'], f['tier']))} | {_md_esc(f['status'])} "
            f"| {_md_esc(w_str)} | {_md_esc(r_str)} | {_md_esc(ref_str)} | {_md_esc(comment)} |"
        )
    lines.append("")

    # 2.2 附录：无层级后缀的数值/日期列
    lines.append("### 2.2 附录：无 `_l1~_l4` 后缀的数值与日期列盘点（排除系统时间戳）")
    lines.append("")
    lines.append("| 模型.字段 | 数据类型 | 归类说明 | 列注释 |")
    lines.append("|---|---|---|---|")
    for u in fl["untagged_numeric_cols"]:
        lines.append(f"| `{u['field']}` | `{u['type']}` | {_md_esc(u['category'])} | {_md_esc(u['comment'])} |")
    lines.append("")

    # ── 三、视角二：三大财务报表逐行溯源 ──
    lines.append("---")
    lines.append("")
    lines.append("## 三、视角二：三大财务报表逐行溯源（自顶向下）")
    lines.append("")
    for sec_no, title, rows in (
        ("3.1", "资产负债表（会小企01表，第 1–53 行）", fin["balance_sheet"]),
        ("3.2", "利润表（会小企02表，第 1–32 行）", fin["income_statement"]),
        ("3.3", "现金流量表（会小企03表，第 1–22 行）", fin["cash_flow"]),
    ):
        lines.append(f"### {sec_no} {title}")
        lines.append("")
        lines.append("| 行次 | 官方行名 | DSL 字段键 | 状态与口径标记 | 取数公式 | 变换规则 | 涉及会计科目 | 底层表/字段 | 原始单据/业务入口 |")
        lines.append("|---:|---|---|---|---|---|---|---|---|")
        for r in rows:
            dsl_str = ", ".join(f"`{k}`" for k in r["dsl_keys"]) if r["dsl_keys"] else "—"
            st_str = r["status"] + ("；" + "、".join(r["flags"]) if r["flags"] else "")
            subj_str = "、".join(r["subjects"]) if r["subjects"] else "—"
            tf_str = "；".join(r["tables_fields"]) if r["tables_fields"] else "—"
            orig_str = "；".join(r["origins"]) if r["origins"] else "—"
            lines.append(
                f"| {r['line_no']} | {_md_esc(r['line_name'])} | {dsl_str} | {_md_esc(st_str)} "
                f"| {_md_esc(r['formula'])} | {_md_esc(r['transform'])} | {_md_esc(subj_str)} "
                f"| {_md_esc(tf_str)} | {_md_esc(orig_str)} |"
            )
        lines.append("")

    # ── 四、视角三：税务申报表逐栏溯源 ──
    lines.append("---")
    lines.append("")
    lines.append("## 四、视角三：税务申报表逐栏溯源")
    lines.append("")
    for sec_no, title, rows in (
        ("4.1", "2027 版增值税及附加税费申报表主表（国家税务总局公告 2026 年第 24 号，属期 ≥ 2027-01-01）", tax["vat_2027"]),
        ("4.2", "2026 版增值税主表（旧表，属期 ≤ 2026-12-31）", tax["vat_2026"]),
        ("4.3", "附加税费申报表（SurchargeDeclaration）", tax["surcharge"]),
        ("4.4", "企业所得税预缴申报表（A200000）", tax["income_tax"]),
        ("4.5", "资产加速折旧明细表（A201020）", tax["depreciation"]),
        ("4.6", "2027 版增值税业务信息表采集面（VatBusinessInfo）", tax["vat_business_info"]),
    ):
        lines.append(f"### {sec_no} {title}")
        lines.append("")
        lines.append("| 行次/栏次 | 栏次名称 | 状态 | 取数公式与口径 | 底层表/字段 | 原始业务入口 | 缺口/补充说明 |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in rows:
            lines.append(
                f"| `{r['row_no']}` | {_md_esc(r['row_name'])} | {_md_esc(r['status'])} "
                f"| {_md_esc(r['formula'])} | {_md_esc(r['tables_fields'])} "
                f"| {_md_esc(r['origins'])} | {_md_esc(r['gap_note'])} |"
            )
        lines.append("")

    # ── 五、显式退出清单、结构性缺口与预期告警 ──
    lines.append("---")
    lines.append("")
    lines.append("## 五、显式退出清单、结构性缺口与预期告警")
    lines.append("")
    lines.append("### 5.1 不变量告警（TS01–TS05）")
    lines.append("")
    if fl["violations"]:
        lines.append("| 规则码 | 级别 | 涉及字段 | 说明 | 处置状态 |")
        lines.append("|---|---|---|---|---|")
        for v in fl["violations"]:
            lines.append(
                f"| `{v['code']}` | {v['severity']} | `{v['field']}` | {_md_esc(v['message'])} "
                f"| 已在 `tests/invariants/test_lineage_registry.py::ACK_TS04_FIELDS` 双向锁定为预期形状 |"
            )
    else:
        lines.append("当前 0 条告警。")
    lines.append("")

    lines.append("### 5.2 显式退出血缘清单（`backend/lineage/coverage_gaps.py`，共 " + str(len(fl["gaps"])) + " 条）")
    lines.append("")
    lines.append("| 列名 | 结论档位 | 原因 | 核实依据 |")
    lines.append("|---|---|---|---|")
    for g in fl["gaps"]:
        lines.append(f"| `{g['column']}` | {_md_esc(g['conclusion'])} | {_md_esc(g['reason'])} | {_md_esc(g['evidence'])} |")
    lines.append("")

    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# 渲染器 2：单文件离线交互式 HTML 工作台
# ═══════════════════════════════════════════════════════════════════════════════

def render_html(data: dict[str, Any]) -> str:
    # 防止 JSON 内嵌进 <script> 时出现 </script>
    payload_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    fl = data["field_lineage"]
    fin = data["financial_reports"]
    tax = data["tax_declarations"]

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>全链路数据血缘追溯工作台 — inventory-system</title>
<style>
  :root {{
    --bg: #f6f8fa;
    --card: #ffffff;
    --border: #d8dee4;
    --text: #1f2328;
    --muted: #656d76;
    --accent: #0969da;
    --accent-soft: #ddf4ff;
    --ok: #1a7f37;
    --ok-bg: #dafbe1;
    --warn: #9a6700;
    --warn-bg: #fff8c5;
    --danger: #cf222e;
    --danger-bg: #ffebe9;
    --gray-bg: #eaeef2;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--text); font-size: 13px; line-height: 1.5;
  }}
  header {{
    background: #0d1117; color: #f0f6fc; padding: 14px 24px;
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
    position: sticky; top: 0; z-index: 30;
  }}
  header h1 {{ margin: 0; font-size: 17px; font-weight: 600; }}
  header .sub {{ color: #8b949e; font-size: 12px; }}
  .search-box {{
    display: flex; gap: 8px; align-items: center; flex: 1; max-width: 520px;
  }}
  .search-box input {{
    width: 100%; padding: 7px 12px; border-radius: 6px; border: 1px solid #30363d;
    background: #161b22; color: #f0f6fc; font-size: 13px; outline: none;
  }}
  .search-box input:focus {{ border-color: #58a6ff; }}
  nav.tabs {{
    background: var(--card); border-bottom: 1px solid var(--border);
    padding: 0 24px; display: flex; gap: 4px; overflow-x: auto;
    position: sticky; top: 56px; z-index: 20;
  }}
  nav.tabs button {{
    background: none; border: none; border-bottom: 2px solid transparent;
    padding: 11px 16px; cursor: pointer; font-size: 13px; color: var(--muted); font-weight: 500;
    white-space: nowrap;
  }}
  nav.tabs button.active {{ color: var(--accent); border-bottom-color: var(--accent); font-weight: 600; }}
  nav.tabs button .cnt {{
    background: var(--gray-bg); color: var(--text); border-radius: 10px;
    padding: 1px 7px; font-size: 11px; margin-left: 5px;
  }}
  main {{ padding: 18px 24px 60px; max-width: 1680px; margin: 0 auto; }}
  .kpi-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 12px; margin-bottom: 18px;
  }}
  .kpi {{
    background: var(--card); border: 1px solid var(--border); border-radius: 8px;
    padding: 14px 16px;
  }}
  .kpi .label {{ color: var(--muted); font-size: 12px; }}
  .kpi .val {{ font-size: 24px; font-weight: 700; margin: 4px 0; }}
  .kpi .hint {{ color: var(--muted); font-size: 11px; }}
  .toolbar {{
    display: flex; gap: 10px; flex-wrap: wrap; align-items: center;
    margin-bottom: 12px; background: var(--card); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 14px;
  }}
  .toolbar label {{ font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 6px; }}
  .toolbar select {{
    padding: 4px 8px; border: 1px solid var(--border); border-radius: 5px; background: #fff; font-size: 12px;
  }}
  .toolbar .count {{ margin-left: auto; color: var(--muted); font-size: 12px; }}
  .table-wrap {{
    background: var(--card); border: 1px solid var(--border); border-radius: 8px; overflow: auto;
  }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{
    padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top;
  }}
  th {{
    background: #f6f8fa; font-weight: 600; font-size: 12px; color: var(--muted);
    position: sticky; top: 0; z-index: 5; white-space: nowrap;
  }}
  tbody tr:hover {{ background: #f0f7ff; cursor: pointer; }}
  code {{
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px;
    background: #f3f4f6; padding: 1px 4px; border-radius: 3px; word-break: break-all;
  }}
  .badge {{
    display: inline-block; padding: 1px 7px; border-radius: 10px; font-size: 11px; font-weight: 600; white-space: nowrap;
  }}
  .b-l1 {{ background: #ddf4ff; color: #0969da; }}
  .b-l2 {{ background: #fbefff; color: #8250df; }}
  .b-l3 {{ background: #fff8c5; color: #9a6700; }}
  .b-l4 {{ background: #dafbe1; color: #1a7f37; }}
  .b-ok {{ background: var(--ok-bg); color: var(--ok); }}
  .b-warn {{ background: var(--warn-bg); color: var(--warn); }}
  .b-danger {{ background: var(--danger-bg); color: var(--danger); }}
  .b-gray {{ background: var(--gray-bg); color: var(--muted); }}
  .panel {{ display: none; }}
  .panel.active {{ display: block; }}
  .drawer-backdrop {{
    position: fixed; inset: 0; background: rgba(0,0,0,0.35); display: none; z-index: 40;
  }}
  .drawer {{
    position: fixed; top: 0; right: 0; width: min(640px, 95vw); height: 100vh;
    background: #fff; box-shadow: -4px 0 24px rgba(0,0,0,0.18); z-index: 50;
    display: none; flex-direction: column;
  }}
  .drawer.open, .drawer-backdrop.open {{ display: flex; }}
  .drawer-head {{
    padding: 14px 18px; border-bottom: 1px solid var(--border);
    display: flex; justify-content: space-between; align-items: center;
  }}
  .drawer-head h2 {{ margin: 0; font-size: 15px; }}
  .drawer-body {{ padding: 16px 18px; overflow-y: auto; flex: 1; }}
  .drawer-sec {{ margin-bottom: 16px; }}
  .drawer-sec h3 {{ margin: 0 0 6px; font-size: 12px; color: var(--muted); text-transform: uppercase; }}
  .chip-list {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .chip {{
    background: #f3f4f6; border: 1px solid var(--border); border-radius: 5px;
    padding: 3px 8px; font-size: 12px; cursor: pointer;
  }}
  .chip:hover {{ border-color: var(--accent); color: var(--accent); }}
  .small-list {{ margin: 0; padding-left: 18px; }}
  .small-list li {{ margin-bottom: 4px; }}
  .btn-close {{
    border: 1px solid var(--border); background: #fff; border-radius: 5px;
    padding: 4px 10px; cursor: pointer; font-size: 12px;
  }}
</style>
</head>
<body>
<header>
  <div>
    <h1>全链路数据血缘追溯工作台</h1>
    <div class="sub">由 scripts/generate_lineage_table.py 从代码实时提取（字段血缘 + 三大财务报表 + 税务申报表）</div>
  </div>
  <div class="search-box">
    <input id="globalSearch" type="search" placeholder="搜索字段名、科目号(如6001)、报表行(如存货/0B05)、函数名..." />
  </div>
</header>

<nav class="tabs" id="tabBar">
  <button class="active" data-tab="overview">总览</button>
  <button data-tab="fields">字段血缘全表 <span class="cnt">{len(fl['fields'])}</span></button>
  <button data-tab="reports">三大财务报表溯源 <span class="cnt">{len(fin['all_rows'])}</span></button>
  <button data-tab="tax">税务申报表溯源 <span class="cnt">{len(tax['all_rows'])}</span></button>
  <button data-tab="gaps">缺口、退出与告警 <span class="cnt">{len(fl['gaps']) + len(fl['violations'])}</span></button>
  <button data-tab="untagged">无后缀数值/日期列 <span class="cnt">{len(fl['untagged_numeric_cols'])}</span></button>
</nav>

<main>
  <!-- 总览 -->
  <section id="panel-overview" class="panel active">
    <div class="kpi-grid">
      <div class="kpi"><div class="label">数据模型 / 声明模块</div><div class="val">{fl['model_count']} / {fl['declaration_module_count']}</div><div class="hint">SQLAlchemy ORM / loader.py</div></div>
      <div class="kpi"><div class="label">追踪字段总数</div><div class="val">{len(fl['fields'])}</div><div class="hint">已声明写 {fl['unique_written_fields']} · 已声明读 {fl['unique_read_fields']}</div></div>
      <div class="kpi"><div class="label">血缘声明总条数</div><div class="val">{fl['total_write_decls']} 写 / {fl['total_read_decls']} 读</div><div class="hint">@writes / @derives / @reads</div></div>
      <div class="kpi"><div class="label">不变量告警 (TS01–TS05)</div><div class="val">{len(fl['violations'])}</div><div class="hint">0 ERROR · 2 条已登记 TS04 预期跳层</div></div>
      <div class="kpi"><div class="label">财务报表法定行次</div><div class="val">{len(fin['all_rows'])}</div><div class="hint">资产负债表 {len(fin['balance_sheet'])} · 利润表 {len(fin['income_statement'])} · 现金流 {len(fin['cash_flow'])}</div></div>
      <div class="kpi"><div class="label">税务申报追踪栏次</div><div class="val">{len(tax['all_rows'])}</div><div class="hint">2027 新表 · 2026 旧表 · 附加税 · 所得税 · 折旧 · 业务信息</div></div>
    </div>
    <div class="table-wrap" style="padding:16px">
      <h3 style="margin-top:0">快速使用指南</h3>
      <ul class="small-list">
        <li><b>全局搜索</b>：顶部搜索框支持任意中英文关键词，比如输入 <code>6001</code>、<code>unit_cost_l2</code>、<code>0B05</code>、<code>应收账款</code>，各页签会同步实时过滤。</li>
        <li><b>字段下钻</b>：在「字段血缘全表」里点击任意一行，右侧会弹出详情抽屉，展示该字段的<b>完整上游派生链</b>、<b>下游派生链</b>、<b>所有读写函数</b>和<b>关联的财务报表/税务申报行</b>；点击链上节点可继续跳转。</li>
        <li><b>报表倒推</b>：在「三大财务报表溯源」或「税务申报表溯源」里按表名、状态筛选，直接看到每一行从公式 → 会计科目 → 底层表字段 → 原始单据入口的完整路径。</li>
        <li><b>更新方式</b>：代码改动后执行 <code>python scripts/generate_lineage_table.py</code> 即可同步刷新本 HTML 与 <code>docs/架构/血缘追溯表.md</code>。</li>
      </ul>
    </div>
  </section>

  <!-- 字段血缘 -->
  <section id="panel-fields" class="panel">
    <div class="toolbar">
      <label>层级
        <select id="fTier">
          <option value="">全部</option>
          <option value="L1">L1 外部输入</option>
          <option value="L2">L2 引擎计算</option>
          <option value="L3">L3 政策配置</option>
          <option value="L4">L4 派生汇总</option>
          <option value="无后缀">无后缀</option>
        </select>
      </label>
      <label>状态
        <select id="fStatus"><option value="">全部</option></select>
      </label>
      <label>模型
        <select id="fModel"><option value="">全部</option></select>
      </label>
      <span class="count" id="fCount"></span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th>模型.字段</th><th>层级</th><th>状态</th><th>写入入口 / 派生上游</th><th>读取去向</th><th>关联报表/税务</th><th>说明</th></tr>
        </thead>
        <tbody id="fieldsBody"></tbody>
      </table>
    </div>
  </section>

  <!-- 三大财务报表 -->
  <section id="panel-reports" class="panel">
    <div class="toolbar">
      <label>报表
        <select id="rStmt">
          <option value="">全部三张表</option>
          <option value="balance_sheet">资产负债表（会小企01表）</option>
          <option value="income_statement">利润表（会小企02表）</option>
          <option value="cash_flow">现金流量表（会小企03表）</option>
        </select>
      </label>
      <label>状态
        <select id="rStatus">
          <option value="">全部</option>
          <option value="DSL 已接入">DSL 已接入</option>
          <option value="汇总计算行">汇总计算行</option>
          <option value="含已登记缺口">含已登记缺口</option>
          <option value="官方固有空行">官方固有空行</option>
        </select>
      </label>
      <span class="count" id="rCount"></span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th>报表</th><th>行次</th><th>官方行名</th><th>DSL 键</th><th>状态/口径</th><th>取数公式</th><th>变换</th><th>涉及科目</th><th>底层表/字段</th><th>原始单据入口</th></tr>
        </thead>
        <tbody id="reportsBody"></tbody>
      </table>
    </div>
  </section>

  <!-- 税务申报 -->
  <section id="panel-tax" class="panel">
    <div class="toolbar">
      <label>申报表
        <select id="tForm"><option value="">全部申报表</option></select>
      </label>
      <span class="count" id="tCount"></span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th>申报表</th><th>行次/栏次</th><th>栏次名称</th><th>状态</th><th>取数公式与口径</th><th>底层表/字段</th><th>原始业务入口</th><th>缺口/说明</th></tr>
        </thead>
        <tbody id="taxBody"></tbody>
      </table>
    </div>
  </section>

  <!-- 缺口与告警 -->
  <section id="panel-gaps" class="panel">
    <h3>一、不变量告警（TS01–TS05）</h3>
    <div class="table-wrap" style="margin-bottom:18px">
      <table>
        <thead><tr><th>规则码</th><th>级别</th><th>字段</th><th>说明</th></tr></thead>
        <tbody id="violBody"></tbody>
      </table>
    </div>
    <h3>二、显式退出清单（backend/lineage/coverage_gaps.py）</h3>
    <div class="table-wrap">
      <table>
        <thead><tr><th>列名</th><th>结论档位</th><th>原因</th><th>依据</th></tr></thead>
        <tbody id="gapsBody"></tbody>
      </table>
    </div>
  </section>

  <!-- 无后缀数值/日期列 -->
  <section id="panel-untagged" class="panel">
    <div class="table-wrap">
      <table>
        <thead><tr><th>模型.字段</th><th>类型</th><th>归类说明</th><th>列注释</th></tr></thead>
        <tbody id="untaggedBody"></tbody>
      </table>
    </div>
  </section>
</main>

<div class="drawer-backdrop" id="drawerBg"></div>
<aside class="drawer" id="drawer">
  <div class="drawer-head">
    <h2 id="drawerTitle">详情</h2>
    <button class="btn-close" id="drawerClose">关闭</button>
  </div>
  <div class="drawer-body" id="drawerBody"></div>
</aside>

<script>
const DATA = {payload_json};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));

// 初始化下拉选项
const fieldMap = new Map(DATA.field_lineage.fields.map(f => [f.field, f]));
const addOpts = (id, vals) => {{
  const sel = document.getElementById(id);
  [...new Set(vals)].sort().forEach(v => {{
    const o = document.createElement('option'); o.value = v; o.textContent = v; sel.appendChild(o);
  }});
}};
addOpts('fStatus', DATA.field_lineage.fields.map(f => f.status));
addOpts('fModel', DATA.field_lineage.fields.map(f => f.model));
addOpts('tForm', DATA.tax_declarations.all_rows.map(r => r.form));

const tierBadge = t => {{
  const cls = t === 'L1' ? 'b-l1' : t === 'L2' ? 'b-l2' : t === 'L3' ? 'b-l3' : t === 'L4' ? 'b-l4' : 'b-gray';
  return `<span class="badge ${{cls}}">${{esc(t)}}</span>`;
}};
const statusBadge = s => {{
  const cls = s.includes('闭环') || s.includes('已接入') || s === '事实直取' ? 'b-ok'
    : s.includes('告警') || s.includes('缺口') ? 'b-warn'
    : s.includes('退出') || s.includes('空行') ? 'b-gray' : 'b-l1';
  return `<span class="badge ${{cls}}">${{esc(s)}}</span>`;
}};

function queryMatch(haystack, q) {{
  if (!q) return true;
  return haystack.toLowerCase().includes(q);
}}

function renderAll() {{
  const q = document.getElementById('globalSearch').value.trim().toLowerCase();

  // 1. 字段表
  const ft = document.getElementById('fTier').value;
  const fs = document.getElementById('fStatus').value;
  const fm = document.getElementById('fModel').value;
  const fRows = DATA.field_lineage.fields.filter(f => {{
    if (ft && f.tier !== ft) return false;
    if (fs && f.status !== fs) return false;
    if (fm && f.model !== fm) return false;
    const text = [f.field, f.tier, f.status, f.comment, ...(f.writers||[]).map(w=>w.func + ' ' + (w.from_fields||[]).join(' ')), ...(f.readers||[]).map(r=>r.func), ...(f.report_refs||[])].join(' ');
    return queryMatch(text, q);
  }});
  document.getElementById('fCount').textContent = `显示 ${{fRows.length}} / ${{DATA.field_lineage.fields.length}} 条`;
  document.getElementById('fieldsBody').innerHTML = fRows.map(f => {{
    const ws = (f.writers || []).map(w => w.is_derived && w.from_fields?.length
      ? `<code>${{esc(w.func)}}</code> ← ${{w.from_fields.map(x=>`<code>${{esc(x)}}</code>`).join(', ')}}`
      : `<code>${{esc(w.func)}}</code>`).join('<br>') || '—';
    const rs = (f.readers || []).map(r => `<code>${{esc(r.func)}}</code>`).join('<br>') || '—';
    const refs = (f.report_refs || []).slice(0, 3).map(esc).join('<br>') + ((f.report_refs||[]).length > 3 ? `<br><span style="color:#656d76">…共 ${{f.report_refs.length}} 处</span>` : '') || '—';
    const desc = f.gap ? `[${{f.gap.conclusion}}] ${{f.gap.reason}}` : (f.comment || '—');
    return `<tr data-field="${{esc(f.field)}}"><td><code>${{esc(f.field)}}</code></td><td>${{tierBadge(f.tier)}}</td><td>${{statusBadge(f.status)}}</td><td>${{ws}}</td><td>${{rs}}</td><td>${{refs}}</td><td>${{esc(desc)}}</td></tr>`;
  }}).join('');

  // 2. 财务报表
  const rsStmt = document.getElementById('rStmt').value;
  const rsSt = document.getElementById('rStatus').value;
  const rRows = DATA.financial_reports.all_rows.filter(r => {{
    if (rsStmt && r.statement_id !== rsStmt) return false;
    if (rsSt && r.status !== rsSt) return false;
    const text = [r.statement_name, r.line_no, r.line_name, ...r.dsl_keys, r.status, r.formula, r.transform, ...r.subjects, ...r.tables_fields, ...r.origins, ...r.flags].join(' ');
    return queryMatch(text, q);
  }});
  document.getElementById('rCount').textContent = `显示 ${{rRows.length}} / ${{DATA.financial_reports.all_rows.length}} 行`;
  document.getElementById('reportsBody').innerHTML = rRows.map(r => `
    <tr>
      <td>${{esc(r.statement_name)}}</td>
      <td><b>${{r.line_no}}</b></td>
      <td>${{esc(r.line_name)}}</td>
      <td>${{r.dsl_keys.map(k=>`<code>${{esc(k)}}</code>`).join('<br>') || '—'}}</td>
      <td>${{statusBadge(r.status)}}${{r.flags.length ? '<br><small style="color:#656d76">'+esc(r.flags.join('；'))+'</small>' : ''}}</td>
      <td>${{esc(r.formula)}}</td>
      <td>${{esc(r.transform)}}</td>
      <td>${{r.subjects.map(esc).join('<br>') || '—'}}</td>
      <td>${{r.tables_fields.map(esc).join('<br>') || '—'}}</td>
      <td>${{r.origins.map(esc).join('<br>') || '—'}}</td>
    </tr>`).join('');

  // 3. 税务申报
  const tf = document.getElementById('tForm').value;
  const tRows = DATA.tax_declarations.all_rows.filter(r => {{
    if (tf && r.form !== tf) return false;
    const text = [r.form, r.row_no, r.row_name, r.status, r.formula, r.tables_fields, r.origins, r.gap_note].join(' ');
    return queryMatch(text, q);
  }});
  document.getElementById('tCount').textContent = `显示 ${{tRows.length}} / ${{DATA.tax_declarations.all_rows.length}} 栏`;
  document.getElementById('taxBody').innerHTML = tRows.map(r => `
    <tr>
      <td>${{esc(r.form)}}</td>
      <td><code>${{esc(r.row_no)}}</code></td>
      <td>${{esc(r.row_name)}}</td>
      <td>${{statusBadge(r.status)}}</td>
      <td>${{esc(r.formula)}}</td>
      <td>${{esc(r.tables_fields)}}</td>
      <td>${{esc(r.origins)}}</td>
      <td>${{esc(r.gap_note)}}</td>
    </tr>`).join('');

  // 4. 告警与退出
  const vs = DATA.field_lineage.violations.filter(v => queryMatch(JSON.stringify(v), q));
  document.getElementById('violBody').innerHTML = vs.length
    ? vs.map(v => `<tr><td><code>${{esc(v.code)}}</code></td><td>${{statusBadge(v.severity)}}</td><td><code>${{esc(v.field)}}</code></td><td>${{esc(v.message)}}</td></tr>`).join('')
    : '<tr><td colspan="4" style="color:#656d76">无匹配告警</td></tr>';
  const gs = DATA.field_lineage.gaps.filter(g => queryMatch(JSON.stringify(g), q));
  document.getElementById('gapsBody').innerHTML = gs.map(g => `<tr><td><code>${{esc(g.column)}}</code></td><td>${{statusBadge(g.conclusion)}}</td><td>${{esc(g.reason)}}</td><td>${{esc(g.evidence)}}</td></tr>`).join('');

  // 5. 无后缀列
  const us = DATA.field_lineage.untagged_numeric_cols.filter(u => queryMatch(JSON.stringify(u), q));
  document.getElementById('untaggedBody').innerHTML = us.map(u => `<tr><td><code>${{esc(u.field)}}</code></td><td><code>${{esc(u.type)}}</code></td><td>${{esc(u.category)}}</td><td>${{esc(u.comment)}}</td></tr>`).join('');
}}

// 递归追踪完整上游/下游
function traceGraph(start, dir) {{
  const visited = new Set([start]);
  const res = [];
  const queue = [[start, 0]];
  while (queue.length) {{
    const [cur, depth] = queue.shift();
    const f = fieldMap.get(cur);
    if (!f) continue;
    const nexts = dir === 'up' ? (f.upstream || []) : (f.downstream || []);
    for (const n of nexts) {{
      if (!visited.has(n)) {{
        visited.add(n);
        res.push({{ field: n, depth: depth + 1 }});
        queue.push([n, depth + 1]);
      }}
    }}
  }}
  return res;
}}

function openFieldDrawer(fp) {{
  const f = fieldMap.get(fp);
  if (!f) return;
  document.getElementById('drawerTitle').innerHTML = `<code>${{esc(f.field)}}</code> ${{tierBadge(f.tier)}} ${{statusBadge(f.status)}}`;
  const up = traceGraph(fp, 'up');
  const down = traceGraph(fp, 'down');
  const html = `
    <div class="drawer-sec"><h3>字段元数据</h3>
      <div>数据表：<code>${{esc(f.table)}}</code> · 类型：<code>${{esc(f.type)}}</code> · 可空：${{f.nullable ? '是' : '否'}}</div>
      <div style="margin-top:4px;color:#444">${{esc(f.comment || '—')}}</div>
    </div>
    <div class="drawer-sec"><h3>完整上游派生链 (${{up.length}})</h3>
      ${{up.length ? `<div class="chip-list">${{up.map(x => `<span class="chip" data-jump="${{esc(x.field)}}">L-${{x.depth}}: ${{esc(x.field)}}</span>`).join('')}}</div>` : '<span style="color:#656d76">无声明的派生上游（属原始输入或政策源）</span>'}}
    </div>
    <div class="drawer-sec"><h3>完整下游派生链 (${{down.length}})</h3>
      ${{down.length ? `<div class="chip-list">${{down.map(x => `<span class="chip" data-jump="${{esc(x.field)}}">+${{x.depth}}: ${{esc(x.field)}}</span>`).join('')}}</div>` : '<span style="color:#656d76">无声明的派生下游</span>'}}
    </div>
    <div class="drawer-sec"><h3>写入/派生函数 (${{(f.writers||[]).length}})</h3>
      <ul class="small-list">${{(f.writers||[]).map(w => `<li><code>${{esc(w.func)}}</code>${{w.is_derived && w.from_fields?.length ? ' ← ' + w.from_fields.map(x=>`<code>${{esc(x)}}</code>`).join(', ') : ''}}</li>`).join('') || '<li>无</li>'}}</ul>
    </div>
    <div class="drawer-sec"><h3>读取函数 (${{(f.readers||[]).length}})</h3>
      <ul class="small-list">${{(f.readers||[]).map(r => `<li><code>${{esc(r.func)}}</code></li>`).join('') || '<li>无</li>'}}</ul>
    </div>
    <div class="drawer-sec"><h3>关联财务报表 / 税务申报行 (${{(f.report_refs||[]).length}})</h3>
      <ul class="small-list">${{(f.report_refs||[]).map(x => `<li>${{esc(x)}}</li>`).join('') || '<li>未直接命中报表/税务行（可能通过总账分录间接进入）</li>'}}</ul>
    </div>
    ${{f.gap ? `<div class="drawer-sec"><h3>显式退出说明</h3><div><b>${{esc(f.gap.conclusion)}}</b>：${{esc(f.gap.reason)}}</div><div style="color:#656d76;margin-top:4px">依据：${{esc(f.gap.evidence)}}</div></div>` : ''}}
  `;
  document.getElementById('drawerBody').innerHTML = html;
  document.getElementById('drawer').classList.add('open');
  document.getElementById('drawerBg').classList.add('open');
}}

function closeDrawer() {{
  document.getElementById('drawer').classList.remove('open');
  document.getElementById('drawerBg').classList.remove('open');
}}

document.getElementById('tabBar').addEventListener('click', e => {{
  const btn = e.target.closest('button[data-tab]');
  if (!btn) return;
  document.querySelectorAll('#tabBar button').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('panel-' + btn.dataset.tab).classList.add('active');
}});

['globalSearch', 'fTier', 'fStatus', 'fModel', 'rStmt', 'rStatus', 'tForm'].forEach(id => {{
  document.getElementById(id).addEventListener('input', renderAll);
  document.getElementById(id).addEventListener('change', renderAll);
}});

document.getElementById('fieldsBody').addEventListener('click', e => {{
  const tr = e.target.closest('tr[data-field]');
  if (tr) openFieldDrawer(tr.dataset.field);
}});
document.getElementById('drawerBody').addEventListener('click', e => {{
  const chip = e.target.closest('[data-jump]');
  if (chip) openFieldDrawer(chip.dataset.jump);
}});
document.getElementById('drawerClose').addEventListener('click', closeDrawer);
document.getElementById('drawerBg').addEventListener('click', closeDrawer);

renderAll();
</script>
</body>
</html>
"""


# ═══════════════════════════════════════════════════════════════════════════════
# 主入口
# ═══════════════════════════════════════════════════════════════════════════════

def collect_all() -> dict[str, Any]:
    field_data = collect_field_lineage()
    fin_data = collect_financial_reports()
    tax_data = collect_tax_declarations()
    link_fields_to_reports(field_data, fin_data, tax_data)
    return {
        "field_lineage": field_data,
        "financial_reports": fin_data,
        "tax_declarations": tax_data,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="生成全链路数据血缘追溯表（Markdown + 交互 HTML）")
    parser.add_argument("--md", default=str(REPO_ROOT / "docs/架构/血缘追溯表.md"), help="Markdown 输出路径")
    parser.add_argument("--html", default=str(REPO_ROOT / "docs/架构/血缘追溯表.html"), help="HTML 输出路径")
    parser.add_argument("--json", default="", help="可选：额外导出 JSON 数据路径")
    parser.add_argument("--check", action="store_true", help="校验现有 Markdown 文件是否与代码实时提取一致")
    args = parser.parse_args()

    data = collect_all()
    md_text = render_markdown(data)

    if args.check:
        md_path = Path(args.md)
        if not md_path.exists():
            print(f"[FAIL] 缺失文件：{md_path}")
            return 1
        current = md_path.read_text(encoding="utf-8")
        if current != md_text:
            print(f"[FAIL] {md_path} 与当前代码提取结果不一致，请重跑 python scripts/generate_lineage_table.py")
            return 1
        print(f"[OK] {md_path} 与当前代码完全一致")
        return 0

    md_path = Path(args.md)
    html_path = Path(args.html)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.parent.mkdir(parents=True, exist_ok=True)

    md_path.write_text(md_text, encoding="utf-8", newline="\n")
    html_text = render_html(data)
    html_path.write_text(html_text, encoding="utf-8", newline="\n")

    if args.json:
        Path(args.json).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    fl = data["field_lineage"]
    fin = data["financial_reports"]
    tax = data["tax_declarations"]
    print(f"已生成：{md_path} ({len(md_text.splitlines())} 行)")
    print(f"已生成：{html_path} ({len(html_text) // 1024} KB)")
    print(f"字段血缘：{len(fl['fields'])} 字段（{fl['total_write_decls']} 写 / {fl['total_read_decls']} 读 / {len(fl['gaps'])} 退出 / {len(fl['violations'])} 告警）")
    print(f"财务报表：{len(fin['all_rows'])} 行（资产负债表 {len(fin['balance_sheet'])} + 利润表 {len(fin['income_statement'])} + 现金流 {len(fin['cash_flow'])}）")
    print(f"税务申报：{len(tax['all_rows'])} 栏")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

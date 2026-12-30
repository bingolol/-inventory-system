"""凭证模板引擎 - 所有余额变更的唯一入口"""
from __future__ import annotations

from datetime import datetime, date
from decimal import Decimal
from sqlalchemy.orm import Session
from models import StockMove
from models_finance import (
    LedgerAccount, AccountMove, AccountMoveLine, generate_voucher_number,
)
from accounting_engine import AccountingError, AccountingErrorCode
from engine_ledger import LedgerEngine
from lineage import reads
from operation_result import EntityType
from rules import enforce_rules, enforce_journal_rules
from errors import BusinessError, ErrorCode
from utils.price import MONEY_TOLERANCE, line_amount_from, with_tax_from, zero_if_absent
from enums import INVOICE_DIRECTION_VALUES, InvoiceDirection
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ADMINISTRATIVE_EXPENSES, BANK_DEPOSITS, CASH_ON_HAND, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, FIXED_ASSETS, IIT_PAYABLE, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, INTANGIBLE_ASSETS, INVENTORY_GOODS, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_PAYABLES, PENDING_PROPERTY_GAINS_LOSSES, PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, PRODUCTION_COST, PROPERTY_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, STAMP_DUTY_PAYABLE, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_ENVIRONMENTAL, TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE


# 税金及附加明细科目 -> 应交税费对应科目
TAX_SURCHARGE_EXPENSE_TO_PAYABLE = {
    TAX_SURCHARGE_CONSUMPTION: CONSUMPTION_TAX_PAYABLE,  # 消费税
    TAX_SURCHARGE_CITY_CONSTRUCTION: CITY_CONSTRUCTION_TAX_PAYABLE,  # 城市维护建设税
    TAX_SURCHARGE_EDUCATION: EDUCATION_SURCHARGE_PAYABLE,  # 教育费附加
    TAX_SURCHARGE_LOCAL_EDUCATION: LOCAL_EDUCATION_SURCHARGE_PAYABLE,  # 地方教育附加
    TAX_SURCHARGE_RESOURCE: RESOURCE_TAX_PAYABLE,  # 资源税
    TAX_SURCHARGE_LAND_VALUE_ADDED: LAND_VALUE_ADDED_TAX_PAYABLE,  # 土地增值税
    TAX_SURCHARGE_PROPERTY: PROPERTY_TAX_PAYABLE,  # 房产税
    TAX_SURCHARGE_URBAN_LAND_USE: URBAN_LAND_USE_TAX_PAYABLE,  # 城镇土地使用税
    TAX_SURCHARGE_VEHICLE_AND_VESSEL: VEHICLE_AND_VESSEL_TAX_PAYABLE,  # 车船税
    TAX_SURCHARGE_STAMP_DUTY: STAMP_DUTY_PAYABLE,  # 印花税
    TAX_SURCHARGE_ENVIRONMENTAL: ENVIRONMENTAL_PROTECTION_TAX_PAYABLE,  # 环境保护税
}


# ═══════════════════════════════════════════════════════════
# 两行借贷镜像凭证 — 声明式注册表（新增凭证类型 = 注册一行）
# ═══════════════════════════════════════════════════════════
from dataclasses import dataclass
from typing import Any, Optional, Tuple


@dataclass(frozen=True)
class TwoLineVoucher:
    """两行借贷镜像凭证模板。

    debit/credit: 科目编码，或 source → 科目编码 的解析函数。
    required:     amount 字段之外的额外必填 source 键。
    swap_when:    (字段名, 触发互换值, 合法值集合) — source[字段]==触发值时借贷互换，
                  值不在合法集合内抛 VALIDATION_ERROR。
    extras:       {行号(0=借/1=贷): {行字段: (source键, 默认值)}} — 行级附加字段（partner 等）。
    """

    amount: str
    debit: Any
    credit: Any
    journal: str
    required: Tuple[str, ...] = ()
    swap_when: Optional[Tuple[str, str, Tuple[str, ...]]] = None
    extras: Optional[dict] = None


def _cash_credit_code(source: dict) -> str:
    """带银行账户 → 1002 银行存款；否则 1001 库存现金"""
    return BANK_DEPOSITS if source.get("bank_account_id") is not None else CASH_ON_HAND


def _require_truth(container: dict, field: str, label: str, *, parent: str | None = None):
    """真相源字段缺值：停下并抛 TRUTH_SOURCE_FIELD_MISSING，不拿别的字段或默认值顶替（§2.9）。

    与 _check_required 的分工：那个管「业务必填项」（AccountingError.FIELD_REQUIRED），
    这个管「会改账的真相源字段」——科目、付款方式、往来对象类型、纳税人身份、抵扣判定。
    凭证模板里按凭证类型固定的科目（借 6601 管理费用、贷 2202 应付账款、代扣个税 222108）
    仍写在模板里，不走本函数；只有「按业务事实取值」的位置才走。
    """
    holder = container if parent is None else container.get(parent)
    if not isinstance(holder, dict):
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": parent, "field_label": label},
        )
    value = holder.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": f"{parent}.{field}" if parent else field, "field_label": label},
        )
    return value


TWO_LINE_VOUCHERS = {
    # 计提所得税：借 6801 所得税费用，贷 222105 应交所得税
    EntityType.TAX_INCOME: TwoLineVoucher("amount", INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, "TAX"),
    # 冲回所得税：借贷互换
    EntityType.TAX_INCOME_REVERSAL: TwoLineVoucher("amount", INCOME_TAX_PAYABLE, INCOME_TAX_EXPENSE, "TAX"),
    # 以前年度补提所得税：借 6901 以前年度损益调整，贷 222105 应交所得税
    EntityType.TAX_INCOME_PRIOR_YEAR: TwoLineVoucher("amount", PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, INCOME_TAX_PAYABLE, "TAX"),
    # 以前年度冲回所得税：借贷互换
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL: TwoLineVoucher("amount", INCOME_TAX_PAYABLE, PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, "TAX"),
    # 以前年度损益调整结转未分配利润：借 3004，贷 6901
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE: TwoLineVoucher("amount", RETAINED_EARNINGS, PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, "GEN"),
    # 以前年度冲回后结转：借 6901，贷 3004
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL: TwoLineVoucher("amount", PRIOR_YEAR_INCOME_TAX_ADJUSTMENT, RETAINED_EARNINGS, "GEN"),
    # 库存盘亏过渡：借 1901 待处理财产损溢，贷 1405 库存商品
    EntityType.INVENTORY_LOSS: TwoLineVoucher("amount", PENDING_PROPERTY_GAINS_LOSSES, INVENTORY_GOODS, "GEN"),
    # 库存盘盈过渡：借 1405 库存商品，贷 1901 待处理财产损溢
    EntityType.INVENTORY_GAIN: TwoLineVoucher("amount", INVENTORY_GOODS, PENDING_PROPERTY_GAINS_LOSSES, "GEN"),
    # 盘亏审批转销：借 6601/1221/6701，贷 1901
    EntityType.INVENTORY_LOSS_APPROVED: TwoLineVoucher(
        "amount", lambda s: s["loss_account_code"], PENDING_PROPERTY_GAINS_LOSSES, "GEN",
        required=("loss_account_code",)),
    # 盘盈审批转销：借 1901，贷 6601/6301
    EntityType.INVENTORY_GAIN_APPROVED: TwoLineVoucher(
        "amount", PENDING_PROPERTY_GAINS_LOSSES, lambda s: s["gain_account_code"], "GEN",
        required=("gain_account_code",)),
    # 转出未交增值税（一般纳税人月结，手册 §12.3）：
    #   借 222106 转出未交增值税，贷 222107 未交增值税。
    #   222101/222102 为明细台账月结不清零；BS 应交税费 = (222101贷+222107贷)-(222102借+222106借)
    EntityType.VAT_TRANSFER_OUT: TwoLineVoucher("amount", VAT_UNPAID_TRANSFER, VAT_UNPAID, "VAT"),
    # 增值税减免结转（财税〔2008〕151号，减免额计入应税收入）：
    #   借 222103 应交增值税-小规模，贷 6301 营业外收入-税收减免
    EntityType.VAT_EXEMPTION: TwoLineVoucher("amount", VAT_SMALL_SCALE, NON_OPERATING_INCOME, "VAT"),
    # 折旧/摊销：借 6601 管理费用，贷方备抵科目按资产类型取（固定资产 1602 累计折旧、
    # 无形资产 1702 累计摊销），由资产引擎按资产类型显式传入，缺值即拒
    EntityType.DEPRECIATION: TwoLineVoucher(
        "amount", ADMINISTRATIVE_EXPENSES,
        lambda s: _require_truth(s, "contra_account_code", "折旧/摊销备抵科目"), "FA"),
    # 银行手续费/利息：out → 借 6603 财务费用 贷 1002；in → 借贷互换
    EntityType.BANK_FEE_ENTRY: TwoLineVoucher(
        "amount", FINANCIAL_EXPENSES, BANK_DEPOSITS, "BNK",
        required=("direction",), swap_when=("direction", InvoiceDirection.IN, INVOICE_DIRECTION_VALUES)),
    # 个人垫付（其他应付款）：借 debit_account_code（费用/存货/资产），贷 2241
    EntityType.PERSONAL_ADVANCE: TwoLineVoucher(
        "amount", lambda s: s["debit_account_code"], OTHER_PAYABLES, "GEN",
        required=("debit_account_code",),
        extras={
            0: {"partner_id": ("partner_id", None), "partner_type": ("partner_type", "advancer")},
            1: {"partner_id": ("partner_id", None), "partner_type": ("partner_type", "advancer")},
        }),
    # 偿还个人垫付：借 2241（挂 partner），贷 1002/1001（按银行账户有无）
    EntityType.PERSONAL_ADVANCE_REPAYMENT: TwoLineVoucher(
        "amount", OTHER_PAYABLES, _cash_credit_code, "BNK",
        extras={0: {"partner_id": ("partner_id", None), "partner_type": ("partner_type", "advancer")}}),
    # 项目领用出库（#165，ADR-0007 主链路时点 2a）：借 4001 生产成本，
    # 贷方按出库流水所在存货科目（1403 原材料/1405 库存商品）——由命令层从采购分类
    # 真相源取，不在模板里猜默认值（G-40）；金额 = StockMove.total_cost_l2 移动加权成本（BR-7）。
    EntityType.PROJECT_ISSUE: TwoLineVoucher(
        "amount", PRODUCTION_COST, lambda s: s["inventory_account_code"], "GEN",
        required=("inventory_account_code",)),
    # 项目完工结转（#166，ADR-0007 主链路时点 3）：借 6401 主营业务成本，贷 4001 生产成本。
    # 金额 = 本批次关联未结转归集行合计（命令层写库前逐分勾稽后传入），凭证模板只搬运金额，
    # 不在这里推科目集合或算金额（G-29/G-40）。红冲由 reverse_entry 借贷互换回补 4001。
    EntityType.PROJECT_TRANSFER: TwoLineVoucher(
        "amount", MAIN_BUSINESS_COST, PRODUCTION_COST, "GEN"),
}


class JournalEngine:
    """凭证模板引擎 - 每种凭证类型对应一个硬编码方法"""

    def __init__(self, db: Session):
        self.db = db
        self.ledger_engine = LedgerEngine(db)

    def post(self, ledger_id: int, move_type: str, source: dict) -> AccountMove:
        lines, journal_code, validation = self._build(move_type, source)
        if any(line["account_code"] == CASH_ON_HAND
               and (zero_if_absent(line.get("debit")) or zero_if_absent(line.get("credit")))
               for line in lines):
            from services.manual_cash_policy import require_manual_cash_writes_enabled
            require_manual_cash_writes_enabled()

        self._validate(lines, validation)

        date_val = source.get("date")
        if date_val is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "凭证日期不可为空，请确保源单据有业务日期"})
        if isinstance(date_val, date) and not isinstance(date_val, str):
            date_str = date_val.isoformat()
        else:
            date_str = str(date_val)

        # 来源引用必须成对且非空：来源单据类型缺失/为空拒绝过账，
        # 不允许写 source_type 为 NULL 的凭证（NULL 行会让对账两路径语义相反，#277）
        source_model = source.get("source_model")
        if source_model is None or not str(source_model).strip():
            raise BusinessError(
                code=ErrorCode.JOURNAL_SOURCE_MODEL_REQUIRED,
                data={"move_type": move_type},
            )

        declaration_id = source.get("tax_declaration_id")
        account_period_id=source.get("account_period_id")
        if account_period_id is not None:
            from services.period_voucher_source import require_period_voucher_source,invalid
            if declaration_id is not None:raise invalid("会计期间计提与正式申报凭证不可混用来源")
            require_period_voucher_source(self.db,ledger_id,source_model,source.get("source_id"),account_period_id,date_val,
                original_id=source.get("reversed_entry_id") if source.get("is_reversal") else None)
        if declaration_id is not None:
            from services.tax_voucher_source import require_tax_voucher_source
            require_tax_voucher_source(self.db, ledger_id, source_model, source.get("source_id"), declaration_id, date_val)

        move_name = source.get("move_name")
        name = move_name if move_name else generate_voucher_number(self.db, ledger_id, journal_code, date_str)
        move_date = date_val if isinstance(date_val, date) else datetime.strptime(date_str, "%Y-%m-%d").date()

        move = AccountMove(
            ledger_id=ledger_id,
            name=name,
            move_type=move_type,
            date_l1=move_date,
            state="draft",
            source_type=source_model,
            source_id=source.get("source_id"),
            tax_declaration_id=declaration_id,
            account_period_id=account_period_id,
            # 补账凭证携带采购单引用（#331），供部分唯一索引在 DB 层拦「一单一补账」；
            # 其他凭证 source 不带该键 → NULL，不受索引约束
            purchase_order_ref=source.get("purchase_order_ref"),
            amount_total_l2=sum(Decimal(str(l["debit"])) for l in lines),
            is_reversal=source.get("is_reversal", False),
            reversed_entry_id=source.get("reversed_entry_id"),
        )
        self.db.add(move)
        self.db.flush()

        for line_data in lines:
            debit_val = Decimal(str(line_data.get("debit", 0)))
            credit_val = Decimal(str(line_data.get("credit", 0)))
            residual = debit_val or credit_val

            line = AccountMoveLine(
                move_id=move.id,
                ledger_account_id=self._get_leaf_account_id(ledger_id, line_data["account_code"]),
                debit_l2=debit_val,
                credit_l2=credit_val,
                partner_id=line_data.get("partner_id"),
                partner_type=line_data.get("partner_type"),
                amount_residual_l2=residual,
            )
            self.db.add(line)
            # update_balance 只读行的 ledger_account_id/debit_l2/credit_l2 属性，
            # 不依赖行已落库（engine_ledger.update_balance），逐行 flush 改为循环后一次
            self.ledger_engine.update_balance(line)

        self.db.flush()

        # 封存前先写完明细，封存后只允许推进核销状态。整个过程共用调用方事务。
        move.state = "posted"
        self.db.flush()

        # AS-01 借贷平衡后写校验(纵深防御:即使 _validate 漏检,DB 层兜底)
        enforce_rules(self.db, ["AS-01"], {"move_id": move.id})

        # JR-01 凭证科目结构校验（补充 AS-01 盲区：科目是否正确）
        enforce_journal_rules(self.db, move.id)

        self._auto_reconcile(move)

        return move

    def _auto_reconcile(self, move: AccountMove):
        """应收应付自动核销：关联单据优先，其余按业务日期先发生先核销。"""
        from engine_receivable import ReceivableEngine

        ReceivableEngine(self.db).auto_reconcile(move)

    def _build(self, move_type: str, source: dict):
        spec = TWO_LINE_VOUCHERS.get(move_type)
        if spec:
            lines, journal, checks = self._build_two_line(spec, source)
            if move_type == EntityType.PERSONAL_ADVANCE and 'debit_partner_id' in source:
                # 代付原业务时，借方冲原供应商；贷方仍挂垫付人。旧模板保持原含义。
                lines[0].update(partner_id=source['debit_partner_id'], partner_type=source['debit_partner_type'])
            return lines, journal, checks

        builders = {
            EntityType.SALE_ORDER:              self._build_sale_order,
            EntityType.PURCHASE_ORDER:          self._build_purchase_order,
            EntityType.PURCHASE_INVOICE_SUPPLEMENT: self._build_purchase_invoice_supplement,
            EntityType.RECEIPT:                 self._build_receipt,
            EntityType.PAYMENT:                 self._build_payment,
            EntityType.EXPENSE:                 self._build_expense,
            EntityType.PROJECT_COST_ENTRY:      self._build_project_cost_entry,
            EntityType.ASSET_DISPOSAL:          self._build_asset_disposal,
            EntityType.FIXED_ASSET_PURCHASE:    lambda s: self._build_asset_purchase(s, FIXED_ASSETS),
            EntityType.INTANGIBLE_ASSET_PURCHASE: lambda s: self._build_asset_purchase(s, INTANGIBLE_ASSETS),
            EntityType.OPENING_BALANCE:         self._build_opening_balance,
            EntityType.CASH_FLOW:               self._build_cash_flow,
            EntityType.SALE_RETURN:             self._build_sale_return,
            EntityType.PURCHASE_RETURN:         self._build_purchase_return,
            EntityType.TAX_SURCHARGE:           self._build_tax_surcharge,
            EntityType.PERIOD_CLOSE:            self._build_period_close,
            EntityType.YEAR_CLOSE:              self._build_year_close,
            EntityType.REVERSE_ENTRY:           self._build_reverse_entry,
        }
        builder = builders.get(move_type)
        if not builder:
            # 支持清单动态取自两个模板注册表（builder 表 + 两行镜像表），
            # 不再手写列举——列举不全会让调用方拿着合法类型对不上提示（R2b/P-7）
            supported = sorted({m.value for m in builders} | {m.value for m in TWO_LINE_VOUCHERS})
            raise AccountingError(AccountingErrorCode.UNKNOWN_MOVE_TYPE,
                f"未知凭证类型: {move_type}。支持 {', '.join(supported)}")
        return builder(source)

    def _build_two_line(self, spec: TwoLineVoucher, source: dict):
        """按声明式模板生成两行借贷镜像凭证（单一实现，模板见 TWO_LINE_VOUCHERS）"""
        self._check_required(source, [spec.amount, *spec.required])
        amount = Decimal(str(source[spec.amount]))

        dr_code = spec.debit(source) if callable(spec.debit) else spec.debit
        cr_code = spec.credit(source) if callable(spec.credit) else spec.credit

        if spec.swap_when:
            field, swap_value, allowed = spec.swap_when
            value = source.get(field)
            if value not in allowed:
                raise AccountingError(AccountingErrorCode.VALIDATION_ERROR,
                    f"{field} 必须是 {' 或 '.join(repr(v) for v in allowed)}, 收到 '{value}'")
            if value == swap_value:
                dr_code, cr_code = cr_code, dr_code

        lines = [
            {"account_code": dr_code, "debit": amount, "credit": Decimal("0")},
            {"account_code": cr_code, "debit": Decimal("0"), "credit": amount},
        ]
        for idx, line_extras in (spec.extras or {}).items():
            for line_field, (src_key, default) in line_extras.items():
                lines[idx][line_field] = source.get(src_key, default)
        return lines, spec.journal, {"balance_check": True}

    def _build_sale_order(self, source):
        self._check_required(source, ["partner_id", "total_with_tax",
                                       "total_without_tax", "tax_amount", "items"])

        total_with_tax = Decimal(str(source["total_with_tax"]))
        total_without_tax = Decimal(str(source["total_without_tax"]))
        tax_amount = Decimal(str(source["tax_amount"]))

        self._validate_amount(total_without_tax, tax_amount, total_with_tax)

        # 销项科目由纳税人身份决定（222101 一般纳税人 / 222103 小规模）；
        # 身份是真相源，缺值不猜 general，停下等调用方按业务日期补身份记录
        taxpayer_type = _require_truth(
            source, "taxpayer_type", "纳税人身份", parent="account_config")
        tax_code = VAT_SMALL_SCALE if taxpayer_type == "small_scale" else VAT_OUTPUT

        lines = [
            {"account_code": ACCOUNTS_RECEIVABLE, "debit": total_with_tax, "credit": Decimal("0"),
             "partner_id": source["partner_id"], "partner_type": "customer"},
            {"account_code": MAIN_BUSINESS_INCOME, "debit": Decimal("0"), "credit": total_without_tax},
            {"account_code": tax_code, "debit": Decimal("0"), "credit": tax_amount},
        ]

        total_cost = Decimal("0")
        for item in source["items"]:
            # quantity 必填：缺值当 0 会让该行成本算成 0，销售成本被低估（G-54）。
            # 赠品等确实数量为 0 的行走不到这里（它们不产生库存变动）。
            if item.get("quantity") is None:
                raise AccountingError(
                    AccountingErrorCode.FIELD_REQUIRED,
                    f"销售订单行缺 quantity（product_id={item.get('product_id')}）："
                    "数量必须显式给出，缺值当 0 会把成本算成 0")
            quantity = Decimal(str(item["quantity"]))
            unit_cost = item.get("unit_cost")
            # 正式销售按出库流水结转整行金额。六位单价无法还原清仓时分摊的尾差。
            if unit_cost is None or Decimal(str(unit_cost)) == 0:
                move = self.db.query(StockMove).filter(
                    StockMove.source_type == EntityType.SALE_ORDER.value,
                    StockMove.source_id == source.get("source_id"),
                    StockMove.product_id == item["product_id"],
                ).order_by(StockMove.id.desc()).first()
                if move is not None:
                    # 流水即出库成本的真相源，取它自己的值（含合法 0 成本，如零成本库存）
                    if move.unit_cost_l2 is None:
                        # 缺值与合法 0 不可混谈：成本列缺值即真相源缺失，不折 0 记 COGS
                        # （折 0 会静默造出无 COGS 的销售凭证；引擎写入路径均写非 None）
                        raise BusinessError(
                            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "StockMove.unit_cost_l2",
                                  "field_label": "销售出库流水单位成本",
                                  "product_id": item["product_id"],
                                  "source_id": source.get("source_id", 0)},
                        )
                    if move.total_cost_l2 is None:
                        raise BusinessError(
                            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "StockMove.total_cost_l2",
                                  "field_label": "销售出库流水总成本",
                                  "product_id": item["product_id"],
                                  "source_id": source.get("source_id")},
                        )
                    if move.quantity_l1 != -quantity:
                        raise BusinessError(
                            code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"销售单商品 #{item['product_id']} 的出库数量与明细不一致，不能结转成本"},
                        )
                    total_cost += move.total_cost_l2
                    continue
                else:
                    tracked = item.get("track_inventory")
                    if tracked is None:
                        # 缺标记不等于「不追踪库存」：缺值走 falsy 分支会静默造出无 COGS 凭证
                        raise BusinessError(
                            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "source.items[].track_inventory",
                                  "field_label": "销售行追踪库存标记",
                                  "product_id": item["product_id"]},
                        )
                    if tracked:
                        # 追踪库存商品查无出库流水，说明库存事件没跑或写失败后继续；
                        # 按 0 成本过账会静默造出无 COGS 的销售凭证，毛利虚增售价全额
                        raise BusinessError(
                            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "StockMove.unit_cost_l2",
                                  "field_label": "销售出库流水单位成本",
                                  "product_id": item["product_id"],
                                  "source_id": source.get("source_id", 0)},
                        )
                    # 非追踪库存商品（track_inventory=False）本就没有流水，成本 0
                    unit_cost = Decimal("0")
            # 独立凭证模板显式传入单位成本时逐行取整。
            total_cost += line_amount_from(quantity, unit_cost)

        if total_cost > 0:
            lines.append({"account_code": MAIN_BUSINESS_COST, "debit": total_cost, "credit": Decimal("0")})
            lines.append({"account_code": INVENTORY_GOODS, "debit": Decimal("0"), "credit": total_cost})

        return lines, "SALE", {"balance_check": True}

    def _build_purchase_order(self, source):
        self._check_required(source, ["partner_id", "total_with_tax",
                                       "total_without_tax", "tax_amount", "items"])

        total_with_tax = Decimal(str(source["total_with_tax"]))
        total_without_tax = Decimal(str(source["total_without_tax"]))
        tax_amount = Decimal(str(source["tax_amount"]))

        self._validate_amount(total_without_tax, tax_amount, total_with_tax)

        # 进项税是否抵扣决定成本口径（抵扣=不含税进成本、不抵扣=价税合计进成本），
        # 由调用方按纳税人身份与票种派生；缺值不猜 True
        enable_vat_deduction = _require_truth(
            source, "enable_vat_deduction", "进项税抵扣判定", parent="account_config")

        items = source["items"]
        inventory_cost = Decimal("0")
        service_cost = Decimal("0")

        for item in items:
            if enable_vat_deduction:
                line_cost = Decimal(str(item["total_price"]))
            else:
                line_cost = Decimal(str(item["total_with_tax"]))
            if item["track_inventory"]:
                inventory_cost += line_cost
            else:
                service_cost += line_cost

        if inventory_cost == service_cost == Decimal("0"):
            raise AccountingError(AccountingErrorCode.AMOUNT_MISMATCH,
                                  "采购凭证 items 金额拆分结果均为 0")

        # 付款方式决定贷方是 2202 应付账款还是 2241 其他应付款，缺值不猜 company
        payment_method = _require_truth(source, "payment_method", "付款方式")
        ap_account = OTHER_PAYABLES if payment_method == "private_advance" else ACCOUNTS_PAYABLE

        lines = []
        if inventory_cost > 0:
            # 存货科目按采购用途登记（1403 原材料 / 1405 库存商品），缺值不猜 1405
            lines.append({"account_code": _require_truth(source, "inventory_account_code", "存货科目"),
                          "debit": inventory_cost, "credit": Decimal("0")})
        if service_cost > 0:
            lines.append({"account_code": ADMINISTRATIVE_EXPENSES, "debit": service_cost, "credit": Decimal("0")})
        if enable_vat_deduction and tax_amount > 0:
            lines.append({"account_code": VAT_INPUT, "debit": tax_amount, "credit": Decimal("0")})
        if payment_method == "private_advance":
            # 个人垫付贷 2241，往来维度是垫付人而非供应商（与 _build_payment/_build_asset_purchase 一致）
            lines.append({"account_code": ap_account, "debit": Decimal("0"), "credit": total_with_tax,
                          "partner_type": "advancer"})
        else:
            lines.append({"account_code": ap_account, "debit": Decimal("0"), "credit": total_with_tax,
                          "partner_id": source["partner_id"], "partner_type": "supplier"})

        return lines, "PURCHASE", {"balance_check": True}

    def _build_purchase_invoice_supplement(self, source):
        """无票采购后补专票的价税分离调整（GT-D07）。

        行结构与符号（金额正数=贷方，负数=借方）：
          借 222102 进项税（认证专票且可抵扣）
          存货/费用科目列表 inventory_adjustments（采购含税成本 → 票面成本口径）
          贷/借 2202 应付账款（票面含税 − 采购含税）
        金额由命令层从原始采购单/发票算好后传入，模板只搬运，不在凭证层重算。
        勾稽恒等式：进项税 = Σ存货/费用调整 + 应付调整。
        """
        self._check_required(source, ["partner_id", "vat_input",
                                      "inventory_adjustments", "payable_adjustment"])
        vat = Decimal(str(source["vat_input"]))
        payable_adjustment = Decimal(str(source["payable_adjustment"]))
        inventory_adjustments = [
            (entry["account_code"], Decimal(str(entry["amount"])))
            for entry in source["inventory_adjustments"]
        ]
        allocated = sum((amount for _, amount in inventory_adjustments), Decimal("0"))
        if abs(vat - allocated - payable_adjustment) > MONEY_TOLERANCE:
            raise AccountingError(
                AccountingErrorCode.AMOUNT_MISMATCH,
                f"补票调整不勾稽：进项税 {vat} ≠ 存货/费用调整 {allocated} "
                f"+ 应付调整 {payable_adjustment}")

        lines = []
        if vat > 0:
            lines.append({"account_code": VAT_INPUT, "debit": vat, "credit": Decimal("0")})
        for account_code, amount in inventory_adjustments:
            if amount > 0:
                lines.append({"account_code": account_code,
                              "debit": Decimal("0"), "credit": amount})
            elif amount < 0:
                lines.append({"account_code": account_code,
                              "debit": -amount, "credit": Decimal("0")})
        if payable_adjustment != 0:
            line = {"account_code": ACCOUNTS_PAYABLE,
                    "debit": -payable_adjustment if payable_adjustment < 0 else Decimal("0"),
                    "credit": payable_adjustment if payable_adjustment > 0 else Decimal("0"),
                    "partner_id": source["partner_id"], "partner_type": "supplier"}
            lines.append(line)
        if not lines:
            raise AccountingError(AccountingErrorCode.AMOUNT_MISMATCH,
                                  "补票调整金额全为 0，不应生成凭证")
        return lines, "PURCHASE", {"balance_check": True}

    def _build_receipt(self, source):
        self._check_required(source, ["amount"])

        amount = Decimal(str(source["amount"]))
        partner_id = source.get("partner_id")
        cr_line = {"account_code": ACCOUNTS_RECEIVABLE, "debit": Decimal("0"), "credit": amount}
        if partner_id is not None:
            cr_line["partner_id"] = partner_id
            cr_line["partner_type"] = "customer"

        bank_account_id = source.get("bank_account_id")
        if bank_account_id is not None:
            dr_line = {"account_code": BANK_DEPOSITS, "debit": amount, "credit": Decimal("0")}
        else:
            dr_line = {"account_code": CASH_ON_HAND, "debit": amount, "credit": Decimal("0")}

        return [
            dr_line,
            cr_line,
        ], "BNK", {"balance_check": True}

    def _build_payment(self, source):
        self._check_required(source, ["amount"])

        amount = Decimal(str(source["amount"]))
        withholding_tax = zero_if_absent(source.get("withholding_tax_amount"))
        partner_id = source.get("partner_id")
        # 往来对象类型由调用方按结算对象派生（供应商/费用单/垫付人），缺值不猜 supplier
        partner_type = source.get("partner_type")
        if partner_id is not None and partner_type is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "partner_type", "field_label": "付款往来对象类型"},
            )
        # 付款方式决定贷方是 2241 其他应付款还是银行/现金，缺值不猜 company
        payment_method = _require_truth(source, "payment_method", "付款方式")
        private_advance = payment_method == "private_advance"
        bank_account_id = source.get("bank_account_id")

        def credit_line(value):
            if private_advance:
                return {"account_code": OTHER_PAYABLES, "debit": Decimal("0"), "credit": value,
                        "partner_type": "advancer"}
            cash_code = BANK_DEPOSITS if bank_account_id is not None else CASH_ON_HAND
            return {"account_code": cash_code, "debit": Decimal("0"), "credit": value}

        # 缴税等场景可由申报快照派生多个借方科目（如附加税三税种一张缴款书）
        debit_lines = source.get("debit_lines")
        if debit_lines:
            lines = []
            debit_total = Decimal("0")
            for row in debit_lines:
                code = row.get("account_code")
                row_amount = Decimal(str(row.get("amount", 0)))
                if not code or row_amount <= 0:
                    raise AccountingError(AccountingErrorCode.VALIDATION_ERROR,
                        f"缴款借方行必须包含 account_code 和正数金额，收到 {row}")
                debit_total += row_amount
                line = {"account_code": code, "debit": row_amount, "credit": Decimal("0")}
                # 费用分摊付款一行一个往来键（expense+费用ID），逐条定向核销；
                # 缴税等未给行级往来键时沿用 source 级往来对象。
                line_partner_id = row.get("partner_id", partner_id)
                if line_partner_id is not None:
                    line["partner_id"] = line_partner_id
                    line["partner_type"] = row.get("partner_type", partner_type)
                lines.append(line)
            if debit_total != amount:
                raise AccountingError(AccountingErrorCode.VALIDATION_ERROR,
                    f"缴款借方合计 {debit_total} 与付款金额 {amount} 不一致")
            lines.append(credit_line(amount))
            return lines, "BNK", {"balance_check": True}

        # 借方:应付科目(应发金额 = 实发 + 代扣个税)。科目由结算对象派生
        # （费用/采购 2202、工资 2211、垫付偿还 2241），缺值不猜 2202
        debit_account = _require_truth(source, "debit_account_code", "付款借方科目")
        gross = amount + withholding_tax
        dr_line = {"account_code": debit_account, "debit": gross, "credit": Decimal("0")}
        if partner_id is not None:
            dr_line["partner_id"] = partner_id
            dr_line["partner_type"] = partner_type

        # 贷方1:公司付款走银行存款/库存现金；个人垫付走其他应付款(2241)
        lines = [dr_line, credit_line(amount)]

        # 贷方2:应交个人所得税(代扣金额) — 仅工资场景有值
        # 业务因果链 E:发放工资时借2211(应发)、贷1002(实发)、贷222108(代扣个税)。
        # 代扣税种由 schema 唯一限定为个人所得税，科目是凭证模板固定值，不由入参决定
        if withholding_tax > 0:
            lines.append({"account_code": IIT_PAYABLE, "debit": Decimal("0"), "credit": withholding_tax})

        return lines, "BNK", {"balance_check": True}

    def _build_project_cost_entry(self, source):
        """外包/人工归集行凭证（#165，ADR-0007 主链路时点 2b/2c）

            借 4001 生产成本       × 归集金额（调用方给的 L1 外部值，引擎不推导）
            贷 付款通道科目         × 归集金额 − 代扣额（2202 挂账 / 1001 现金 / 1002 银行 / 2211 计提工资）
            贷 222108 应交个人所得税 × 代扣额（可选；起征点由用户按主管税务机关口径判定，系统不判定）

        个人垫付（贷 2241）不在此处过账：那条线由垫付单自己过 借 4001/贷 2241，
        归集行只引用那张凭证，同一笔支出不得过两遍。
        """
        self._check_required(source, ["amount", "credit_account_code"])

        amount = Decimal(str(source["amount"]))
        withholding_tax = zero_if_absent(source.get("withholding_tax_amount"))
        credit_code = source["credit_account_code"]
        if withholding_tax < 0 or withholding_tax >= amount:
            raise AccountingError(AccountingErrorCode.VALIDATION_ERROR,
                f"代扣个税 {withholding_tax} 必须满足 0 ≤ 代扣额 < 归集金额 {amount}")

        lines = [{"account_code": PRODUCTION_COST, "debit": amount, "credit": Decimal("0")}]
        credit_line = {"account_code": credit_code, "debit": Decimal("0"),
                       "credit": amount - withholding_tax}
        partner_id = source.get("partner_id")
        if partner_id is not None:
            credit_line["partner_id"] = partner_id
            credit_line["partner_type"] = source["partner_type"]
        lines.append(credit_line)

        # 业务因果链 E 的项目版：发放/现结时借 4001（应发）、贷 通道（实付）、贷 222108（代扣）
        if withholding_tax > 0:
            lines.append({"account_code": IIT_PAYABLE, "debit": Decimal("0"), "credit": withholding_tax})

        return lines, "GEN", {"balance_check": True}

    def _build_expense(self, source):
        self._check_required(source, ["amount", "expense_account_code"])

        amount = Decimal(str(source["amount"]))
        bank_account_id = source.get("bank_account_id")
        # 贷方科目由费用结算事实派生（2202 应付 / 2211 计提工资 / 2241 个人垫付），
        # 只有「有银行账户直接付现」的分支不需要它；缺值不猜 2202
        credit_account = (None if bank_account_id is not None
                          else _require_truth(source, "credit_account_code", "费用贷方结算科目"))

        if bank_account_id is not None:
            lines = [
                {"account_code": source["expense_account_code"], "debit": amount, "credit": Decimal("0")},
                {"account_code": BANK_DEPOSITS, "debit": Decimal("0"), "credit": amount},
            ]
        else:
            # 往来对象类型由调用方按结算对象派生（供应商/费用单），缺值不猜 supplier
            partner_id = source.get("partner_id")
            partner_type = source.get("partner_type")
            if partner_id is not None and partner_type is None:
                raise BusinessError(
                    code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                    data={"field": "partner_type", "field_label": "费用应付往来对象类型"},
                )
            lines = [
                {"account_code": source["expense_account_code"], "debit": amount, "credit": Decimal("0")},
                {"account_code": credit_account, "debit": Decimal("0"), "credit": amount,
                 "partner_id": partner_id, "partner_type": partner_type},
            ]

        return lines, "GEN", {"balance_check": True}

    def _build_asset_disposal(self, source):
        """处置凭证：借:累计折旧/摊销 借:1002(收款) 贷:资产原值科目 + 损益科目

        小企业会计准则：资产处置损益一律计入营业外收支，不使用"资产处置损益"科目。
        处置价格 > 账面净值 → 营业外收入（6301）
        处置价格 < 账面净值 → 营业外支出（6701）

        原值科目与备抵科目由资产类型派生（固定资产 1601/1602、无形资产 1701/1702），
        调用方按被处置资产类型显式传入，缺值即拒——不默认落成固定资产科目。
        """
        self._check_required(source, ["original_value", "accumulated_depreciation",
                                      "net_value", "disposal_price"])
        original = Decimal(str(source["original_value"]))
        accumulated = Decimal(str(source["accumulated_depreciation"]))
        net_value = Decimal(str(source["net_value"]))
        # disposal_price 走 _check_required 强制必填：缺值当 0 会让 diff = 0 - net_value，
        # 整笔资产按全损记账。无偿处置/报废由调用方显式传 0（G-54）。
        disposal_price = Decimal(str(source["disposal_price"]))
        diff = Decimal(str(source.get("diff", disposal_price - net_value)))
        asset_account_code = _require_truth(
            source, "asset_account_code", "被处置资产原值科目")
        contra_account_code = _require_truth(
            source, "contra_account_code", "被处置资产备抵科目")

        lines = [
            {"account_code": contra_account_code, "debit": accumulated, "credit": Decimal("0")},
            {"account_code": asset_account_code, "debit": Decimal("0"), "credit": original},
        ]

        # 收到的处置款 → 借:银行存款
        if disposal_price > 0:
            lines.append({"account_code": BANK_DEPOSITS, "debit": disposal_price, "credit": Decimal("0")})

        if diff > 0:
            # 赚了：贷:6301（营业外收入）— 小企业准则不计入资产处置损益
            lines.append({"account_code": NON_OPERATING_INCOME, "debit": Decimal("0"), "credit": diff})
        elif diff < 0:
            # 亏了：借:6701（营业外支出）
            lines.append({"account_code": NON_OPERATING_EXPENSES, "debit": abs(diff), "credit": Decimal("0")})

        return lines, "FA", {"balance_check": True}

    def _build_asset_purchase(self, source, asset_account_code: str):
        """资产采购入账：借:asset_account_code（固定资产/无形资产，不含税）
                          借:222102（进项税额）
                          贷:2202（应付账款，公司采购）或 2241（其他应付款，个人垫付）

        小规模纳税人：全额进资产（价税合计），不抵扣进项税。
        一般纳税人：不含税金额进资产，税额单列 222102 抵扣。

        payment_method（由调用方按结算事实显式传入，缺值即拒）:
          company → 贷 2202 应付账款
          private_advance → 贷 2241 其他应付款（partner_type=advancer）
        """
        self._check_required(source, ["original_value", "asset_id"])
        return self.asset_purchase_layout(source, asset_account_code)

    def asset_purchase_layout(self, source, asset_account_code: str):
        """Pure account/amount layout. New-source identity is bound in actual posting, not guessed in plans."""
        self._check_required(source, ["original_value"])
        original = Decimal(str(source["original_value"]))
        # tax_amount 未列进 _check_required：资产采购可能确实无税（小规模全额入成本），
        # 但「无税」必须由调用方显式表达。缺键时下面 total_with_tax 会用 with_tax_from
        # 按税额 0 合成含税总额——那会把「没说税额」和「税额是 0」混为一谈。
        if "tax_amount" not in source:
            raise AccountingError(
                AccountingErrorCode.FIELD_REQUIRED,
                "tax_amount 为必填：无税采购请显式传 0，不要省略（G-54）")
        tax_amount = Decimal(str(source["tax_amount"]))
        # 缺含税额时按恒等式经 utils.price.with_tax_from 合成（§2.5 唯一实现），不在引擎里手写加法
        total_with_tax = (Decimal(str(source["amount_with_tax"]))
                          if source.get("amount_with_tax") is not None
                          else with_tax_from(original, tax_amount))
        partner_id = source.get("partner_id")
        # 付款方式决定贷方是 2202 应付账款还是 2241 其他应付款，缺值不猜 company
        payment_method = _require_truth(source, "payment_method", "付款方式")

        self._validate_amount(original, tax_amount, total_with_tax)

        # 进项税是否抵扣决定资产入账成本（抵扣=不含税、不抵扣=价税合计），缺值不猜 True
        enable_vat_deduction = _require_truth(
            source, "enable_vat_deduction", "进项税抵扣判定", parent="account_config")

        # 小规模：全额进资产；一般纳税人：不含税进资产
        asset_cost = total_with_tax if not enable_vat_deduction else original

        # 贷方科目：个人垫付贷 2241 其他应付款，公司采购贷 2202 应付账款
        if payment_method == "private_advance":
            credit_code = OTHER_PAYABLES
            partner_type = "advancer"
        else:
            credit_code = ACCOUNTS_PAYABLE
            # 无供应商名称的资产采购按资产本身挂往来（同费用挂 expense 的惯例）；
            # 往来对象类型由调用方显式传入，缺值不猜 supplier
            partner_type = _require_truth(source, "partner_type", "资产采购应付往来对象类型")

        lines = [
            {"account_code": asset_account_code, "debit": asset_cost, "credit": Decimal("0")},
            {"account_code": credit_code, "debit": Decimal("0"), "credit": total_with_tax,
             "partner_id": partner_id, "partner_type": partner_type},
        ]
        if enable_vat_deduction and tax_amount > 0:
            lines.insert(1, {"account_code": VAT_INPUT, "debit": tax_amount, "credit": Decimal("0")})

        return lines, "GEN", {"balance_check": True}

    def _build_period_close(self, source):
        """损益结转：按传入的 lines 生成"""
        return self._build_from_lines(source), "GEN", {"balance_check": True}

    def _build_year_close(self, source):
        """年结：按传入的 lines 生成"""
        return self._build_from_lines(source), "GEN", {"balance_check": True}

    def _build_from_lines(self, source):
        self._check_required(source, ["lines"])
        result = []
        for line in source["lines"]:
            result.append({
                "account_code": line["account_code"],
                "debit": Decimal(str(line.get("debit", 0))),
                "credit": Decimal(str(line.get("credit", 0))),
            })
        return result

    def _build_opening_balance(self, source):
        """期初余额过账：按传入的 lines 生成"""
        return self._build_from_lines(source), "GEN", {"balance_check": True}

    def _build_cash_flow(self, source):
        """现金流水：inflow → 借:1002 贷:对应科目，outflow → 借:对应科目 贷:1002"""
        self._check_required(source, ["amount", "flow_category", "direction"])
        amount = Decimal(str(source["amount"]))
        direction = source["direction"]
        if direction == "inflow":
            return [
                {"account_code": BANK_DEPOSITS, "debit": amount, "credit": Decimal("0")},
                {"account_code": source["counter_account"], "debit": Decimal("0"), "credit": amount},
            ], "GEN", {"balance_check": True}
        else:
            return [
                {"account_code": source["counter_account"], "debit": amount, "credit": Decimal("0")},
                {"account_code": BANK_DEPOSITS, "debit": Decimal("0"), "credit": amount},
            ], "GEN", {"balance_check": True}

    def _build_tax_surcharge(self, source):
        self._check_required(source, ["taxes"])
        lines = []
        for expense_code, amount in source["taxes"].items():
            amount = Decimal(str(amount))
            if amount <= Decimal("0"):
                continue
            payable_code = TAX_SURCHARGE_EXPENSE_TO_PAYABLE.get(expense_code)
            if not payable_code:
                raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={"details": f"附加税明细科目 {expense_code} 未配置对应应交科目"})
            lines.append({"account_code": expense_code, "debit": amount, "credit": Decimal("0")})
            lines.append({"account_code": payable_code, "debit": Decimal("0"), "credit": amount})
        if not lines:
            return [], "TAX", {"balance_check": False}
        return lines, "TAX", {"balance_check": True}

    def _build_sale_return(self, source):
        """销售退货部分冲红（与原 sale_order 借贷互换，按退货比例生成红字凭证）

        原销售凭证：
          借 1122 应收账款 (total_with_tax)
          贷 6001 主营业务收入 (total_without_tax)
          贷 222101/222103 销项税额 (tax_amount)
          借 6401 主营业务成本 (cost)
          贷 1405 库存商品 (cost)

        退货冲红（借贷互换）：
          借 6001 (revenue_return)        ← 冲减收入
          借 222101/222103 (tax_return)   ← 冲减销项税
          贷 1122 (total_with_tax_return) ← 冲减应收
          借 1405 (cost_return)           ← 库存回补
          贷 6401 (cost_return)           ← 冲减成本
        """
        self._check_required(source, ["partner_id", "total_with_tax",
                                       "total_without_tax", "tax_amount",
                                       "cost_return", "taxpayer_type"])

        total_with_tax = Decimal(str(source["total_with_tax"]))
        total_without_tax = Decimal(str(source["total_without_tax"]))
        tax_amount = Decimal(str(source["tax_amount"]))
        cost_return = Decimal(str(source["cost_return"]))
        taxpayer_type = source["taxpayer_type"]
        tax_code = VAT_SMALL_SCALE if taxpayer_type == "small_scale" else VAT_OUTPUT

        lines = [
            # 冲减收入：借 6001
            {"account_code": MAIN_BUSINESS_INCOME, "debit": total_without_tax, "credit": Decimal("0")},
            # 冲减销项税：借 222101/222103
            {"account_code": tax_code, "debit": tax_amount, "credit": Decimal("0")},
            # 冲减应收：贷 1122
            {"account_code": ACCOUNTS_RECEIVABLE, "debit": Decimal("0"), "credit": total_with_tax,
             "partner_id": source["partner_id"], "partner_type": "customer"},
        ]
        # 库存回补 + 冲减成本
        if cost_return > 0:
            lines.append({"account_code": INVENTORY_GOODS, "debit": cost_return, "credit": Decimal("0")})
            lines.append({"account_code": MAIN_BUSINESS_COST, "debit": Decimal("0"), "credit": cost_return})

        return lines, "SRET", {"balance_check": True}

    def _build_purchase_return(self, source):
        """按原始已过账采购与实际退货分摊冲回其真实借贷科目、原往来身份。

        金额来自退货分摊引擎，原法人/个人责任和各成本科目由确切来源解出；
        本模板不默认商品、不猜付款人、不自动编退款流水。
        """
        self._check_required(source, ["partner_id", "total_with_tax",
                                       "inventory_cost_return",
                                       "enable_vat_deduction",
                                       "tax_return"])

        total_with_tax = Decimal(str(source["total_with_tax"]))
        inventory_cost_return = Decimal(str(source["inventory_cost_return"]))
        # 已在 _check_required 里强制必填；这里取同一份值，不再给 True 兜底
        enable_vat_deduction = source["enable_vat_deduction"]
        # tax_return 与 inventory_cost_return 同为退货金额成分，口径必须一致：
        # 缺值当 0 会让一般纳税人退货的进项转出漏记，且与同函数 inventory_cost_return
        # 必填的做法自相矛盾（G-54）。
        tax_return = Decimal(str(source["tax_return"]))

        # 同一实际原采购和已过账凭证决定科目、实际往来身份；
        # 成本金额仍来自正式分摊引擎，本模板不另算退货金额。
        from services.purchase_return_source import resolve_purchase_return_layout
        liability, partner_id, partner_type, cost_groups = resolve_purchase_return_layout(
            self.db, source, inventory_cost_return, tax_return, enable_vat_deduction)
        lines = [
            {"account_code": liability, "debit": total_with_tax, "credit": Decimal("0"),
             "partner_id": partner_id, "partner_type": partner_type},
        ]
        lines.extend({"account_code": account_code, "debit": Decimal("0"), "credit": amount}
                     for account_code, amount in cost_groups.items() if amount > 0)
        # 进项税额转出（仅一般纳税人）
        if enable_vat_deduction and tax_return > 0:
            lines.append({"account_code": VAT_INPUT, "debit": Decimal("0"), "credit": tax_return})

        return lines, "PRET", {"balance_check": True}

    @reads(AccountMove.amount_total_l2)
    @reads(AccountMoveLine.debit_l2)
    @reads(AccountMoveLine.credit_l2)
    @reads(AccountMoveLine.amount_residual_l2)
    def _build_reverse_entry(self, source):
        """通用冲红凭证：读取原凭证，按行借贷互换生成红字分录

        source 必填字段:
        - original_move_id: 被冲红的原凭证 ID
        """
        self._check_required(source, ["original_move_id"])
        original_id = source["original_move_id"]
        original = self.db.query(AccountMove).filter(
            AccountMove.id == original_id,
            AccountMove.state == "posted",
            AccountMove.is_reversal == False,
        ).first()
        if not original:
            raise AccountingError(
                AccountingErrorCode.LINE_NOT_FOUND,
                f"找不到可冲红的原凭证: move_id={original_id}",
            )

        lines = []
        for ol in original.line_ids:
            # A 类（§2.9）：分录行只有借/贷一方，冲红时借取原贷、贷取原借，另一侧的 NULL 会计上就是 0
            lines.append({
                "account_code": self._get_account_code(ol.ledger_account_id),
                "debit": zero_if_absent(ol.credit_l2),
                "credit": zero_if_absent(ol.debit_l2),
                "partner_id": ol.partner_id,
                "partner_type": ol.partner_type,
            })

        # 沿用原凭证 journal prefix，使凭证号序列与原业务类型一致
        journal_code = original.name.split("-")[0] if "-" in original.name else "REV"
        return lines, journal_code, {"balance_check": True}

    def _validate(self, lines: list, validation: dict):
        if validation.get("balance_check"):
            total_debit = sum(l["debit"] for l in lines)
            total_credit = sum(l["credit"] for l in lines)
            if abs(total_debit - total_credit) > MONEY_TOLERANCE:
                raise AccountingError(AccountingErrorCode.BALANCE_NOT_EQUAL,
                    f"借贷不平衡: 借={total_debit}, 贷={total_credit}")

    def _validate_amount(self, total_without_tax: Decimal, tax_amount: Decimal,
                         total_with_tax: Decimal):
        if total_without_tax + tax_amount != total_with_tax:
            raise AccountingError(AccountingErrorCode.AMOUNT_MISMATCH,
                                  "不含税 + 税额 != 价税合计")

    def _check_required(self, source: dict, fields: list):
        for field in fields:
            if field not in source or source[field] is None:
                raise AccountingError(AccountingErrorCode.FIELD_REQUIRED, f"{field} 为必填")

    def _get_leaf_account_id(self, ledger_id: int, account_code: str) -> int:
        account = self.db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == account_code,
        ).first()
        if not account:
            raise AccountingError(AccountingErrorCode.ACCOUNT_NOT_FOUND,
                f"科目编码不存在: {account_code}")
        return account.id

    def _get_account_code(self, ledger_account_id: int) -> str:
        """由 ledger_account_id 反查科目编码（冲红时复用原分录科目）"""
        account = self.db.query(LedgerAccount).filter(
            LedgerAccount.id == ledger_account_id,
        ).first()
        if not account:
            raise AccountingError(AccountingErrorCode.ACCOUNT_NOT_FOUND,
                f"科目不存在: id={ledger_account_id}")
        return account.code

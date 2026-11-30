"""小企业会计准则统一计算引擎

本模块负责纯会计计算（发票金额校验 / 固定资产折旧 / 无形资产摊销），确保：
1. 计算规则单一来源
2. 统一错误处理
3. 统一验证逻辑

增值税 / 企业所得税政策计算在 policy.policy_engine（单一真相源），
测试见 tests/unit/test_policy_engine.py。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Dict, Any
from enum import Enum
from domain.line_tax import (
    LineTax, require_balanced, require_header_totals, resolve_line_tax,
)
from errors import BusinessError, ErrorCode
from utils import _d, Q2
from utils.price import line_amount_from
# split removed — tax is external input (BR-27)

# 折旧算法常数：双倍余额递减法年折旧率 = 2 / 使用年限（《小企业会计准则》固定资产折旧）
DOUBLE_DECLINING_FACTOR = Decimal("2")
# 年→月换算（折旧/摊销按月计提）
MONTHS_PER_YEAR = Decimal("12")


def _accumulated_within_cap(monthly: Decimal, months_used: int,
                            useful_life: int, cap: Decimal) -> Decimal:
    """累计折旧/摊销受会计上限约束：累计不得超过应计上限。

    小原值×短寿命时月额经 HALF_UP 取整后逐期叠加会超出上限、净值转负
    （原值 2.00、寿命 3 月 → 0.67×3=2.01，净值 -0.01）。尾差归最后一期：
    计满寿命时累计恰为上限（净值落到残值，无形资产无残值即 0）；
    未计满时按实计月数计算，同样不超过上限。
    """
    cap = cap.quantize(Q2, rounding=ROUND_HALF_UP)
    actual_months = min(months_used, useful_life)
    if actual_months >= useful_life:
        return cap
    accumulated = (monthly * Decimal(str(actual_months))).quantize(Q2, rounding=ROUND_HALF_UP)
    return min(accumulated, cap)


def is_prior_year_period(period_start: date, as_of: Optional[date] = None) -> bool:
    """判断业务日期是否属于以前年度（跨年补提场景）。

    会计年度按自然年；业务日期所在年早于参考日期所在年即为以前年度。
    未来年度不算以前年度。

    依据：企业会计准则「以前年度损益调整」仅在更正以前年度损益时使用。
    """
    ref = as_of or date.today()
    return period_start.year < ref.year


class AccountingErrorCode(str, Enum):
    """会计错误码"""
    # 发票相关
    INVOICE_AMOUNTS_NOT_BALANCED = "INVOICE_AMOUNTS_NOT_BALANCED"
    INVOICE_TAX_RATE_INVALID = "INVOICE_TAX_RATE_INVALID"

    # 增值税相关
    VAT_REVENUE_NEGATIVE = "VAT_REVENUE_NEGATIVE"
    VAT_TAXPAYER_TYPE_INVALID = "VAT_TAXPAYER_TYPE_INVALID"
    VAT_INPUT_TAX_NEGATIVE = "VAT_INPUT_TAX_NEGATIVE"
    VAT_CALCULATION_INVALID = "VAT_CALCULATION_INVALID"
    VAT_OUTPUT_TAX_MISSING = "VAT_OUTPUT_TAX_MISSING"

    # 所得税相关
    INCOME_TAX_PROFIT_NEGATIVE = "INCOME_TAX_PROFIT_NEGATIVE"
    INCOME_TAX_TAXPAYER_TYPE_INVALID = "INCOME_TAX_TAXPAYER_TYPE_INVALID"
    INCOME_TAX_CALCULATION_INVALID = "INCOME_TAX_CALCULATION_INVALID"

    # 折旧相关
    DEPRECIATION_METHOD_NOT_IMPLEMENTED = "DEPRECIATION_METHOD_NOT_IMPLEMENTED"
    DEPRECIATION_USEFUL_LIFE_ZERO = "DEPRECIATION_USEFUL_LIFE_ZERO"
    DEPRECIATION_SALVAGE_RATE_INVALID = "DEPRECIATION_SALVAGE_RATE_INVALID"
    DEPRECIATION_ORIGINAL_VALUE_INVALID = "DEPRECIATION_ORIGINAL_VALUE_INVALID"
    DEPRECIATION_CALCULATION_INVALID = "DEPRECIATION_CALCULATION_INVALID"

    # 无形资产摊销相关
    AMORTIZATION_ORIGINAL_VALUE_INVALID = "AMORTIZATION_ORIGINAL_VALUE_INVALID"
    AMORTIZATION_USEFUL_LIFE_ZERO = "AMORTIZATION_USEFUL_LIFE_ZERO"
    AMORTIZATION_CALCULATION_INVALID = "AMORTIZATION_CALCULATION_INVALID"

    # 凭证/科目 (引擎内部)
    VALIDATION_ERROR = "VALIDATION_ERROR"
    ACCOUNT_NOT_FOUND = "ACCOUNT_NOT_FOUND"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    BALANCE_NOT_EQUAL = "BALANCE_NOT_EQUAL"
    FIELD_REQUIRED = "FIELD_REQUIRED"
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
    NON_LEAF_ACCOUNT = "NON_LEAF_ACCOUNT"
    LINE_NOT_FOUND = "LINE_NOT_FOUND"
    UNKNOWN_MOVE_TYPE = "UNKNOWN_MOVE_TYPE"

    # 报表验证
    BALANCE_SHEET_UNBALANCED = "BALANCE_SHEET_UNBALANCED"
    INCOME_STATEMENT_INVALID = "INCOME_STATEMENT_INVALID"
    CASH_FLOW_STATEMENT_INVALID = "CASH_FLOW_STATEMENT_INVALID"


class AccountingError(Exception):
    """会计计算错误"""

    # AccountingErrorCode → HTTP status(均为输入/校验类,统一 422)
    STATUS_MAP: Dict[AccountingErrorCode, int] = {
        code: 422 for code in AccountingErrorCode
    }

    def __init__(
        self,
        code: AccountingErrorCode,
        message: str,
        ai_instruction: str = "",
        accounting_rule: str = "",
        calculation_detail: Optional[Dict[str, Any]] = None
    ):
        self.code = code
        self.message = message
        self.ai_instruction = ai_instruction
        self.accounting_rule = accounting_rule
        self.calculation_detail = calculation_detail or {}
        self.http_status = self.STATUS_MAP.get(code, 422)
        super().__init__(message)

    @staticmethod
    def _convert_decimals(obj: Any) -> Any:
        """Decimal → float,确保 JSON 可序列化(与 BusinessError.to_dict 一致)"""
        if isinstance(obj, Decimal):
            return float(obj)
        elif isinstance(obj, dict):
            return {k: AccountingError._convert_decimals(v) for k, v in obj.items()}
        elif isinstance(obj, (list, tuple)):
            return [AccountingError._convert_decimals(v) for v in obj]
        return obj

    def to_dict(self) -> Dict[str, Any]:
        """序列化为与 BusinessError 一致的 error 包络,额外保留会计专属引导字段

        返回结构::

            {"error": {
                "code": "...",
                "message": "...",
                "ai_instruction": "...",
                "accounting_rule": "...",        # 会计错误专属:法规依据
                "calculation_detail": {...},     # 会计错误专属:数值明细
            }}
        """
        code_val = self.code.value if isinstance(self.code, AccountingErrorCode) else str(self.code)
        return {
            "error": {
                "code": code_val,
                "message": self.message,
                "ai_instruction": self.ai_instruction,
                "accounting_rule": self.accounting_rule,
                "calculation_detail": self._convert_decimals(self.calculation_detail),
            }
        }



@dataclass
class InvoiceAmounts:
    """发票金额三件套"""
    amount_without_tax: Decimal
    tax_amount: Decimal
    amount_with_tax: Decimal


@dataclass
class DepreciationResult:
    """折旧计算结果"""
    monthly_depreciation: Decimal
    accumulated_depreciation: Decimal
    net_value: Decimal


@dataclass
class AmortizationResult:
    """无形资产摊销计算结果"""
    monthly_amortization: Decimal
    accumulated_amortization: Decimal
    net_value: Decimal


@dataclass
class ReturnAllocationAmounts:
    """退货累计分摊结果：本次金额 = 累计应冲回 − 以前已冲回。"""
    target_cost: Decimal
    current_cost: Decimal
    target_tax: Decimal
    current_tax: Decimal


class AccountingEngine:
    """小企业会计准则计算引擎（发票校验 / 折旧 / 摊销）

    增值税与企业所得税政策计算见 policy.policy_engine。
    """

    # ═══════════════════════════════════════════════════════════
    # 发票计算
    # ═══════════════════════════════════════════════════════════

    def calculate_invoice_amounts(
        self,
        amount_with_tax: Decimal,
        tax_rate: Decimal
    ) -> InvoiceAmounts:
        """价税分离占位实现：税额是外部输入，本方法不推导（BR-27）

        实际行为：不含税金额 = 含税金额，税额 = 0，不做任何按税率反算。
        发票录入路径（`routers/invoices.py` 的 `/quick` 与 `/upload`）要求调用方
        传票面 `tax_amount`，按 `不含税 = 含税 − 税额` 计算，不经本方法。
        目前无生产调用方，仅 `tests/unit/test_accounting_engine.py` 覆盖此透传行为。

        不要在这里按税率反算税额——那会违反 BR-27。
        三件套是否平衡用 `validate_invoice_amounts()`（生产在用）。
        """
        amount_with_tax = _d(amount_with_tax)
        tax_rate = _d(tax_rate)

        # BR-27: tax is external input, not derived
        # Caller must pass tax_amount if rate > 0
        amount_without_tax = amount_with_tax  # default: assume all is base
        tax_amount = Decimal('0')

        return InvoiceAmounts(
            amount_without_tax=amount_without_tax,
            tax_amount=tax_amount,
            amount_with_tax=amount_with_tax
        )

    def validate_invoice_amounts(
        self,
        amount_without_tax: Decimal,
        tax_amount: Decimal,
        amount_with_tax: Decimal
    ) -> None:
        """校验发票金额等式：不含税 + 税额 == 价税合计

        依据：《小企业会计准则》§二/2.1 发票金额计算
        """
        amount_without_tax = _d(amount_without_tax)
        tax_amount = _d(tax_amount)
        amount_with_tax = _d(amount_with_tax)

        diff = (amount_without_tax + tax_amount) - amount_with_tax
        if abs(diff) > Q2:
            raise AccountingError(
                code=AccountingErrorCode.INVOICE_AMOUNTS_NOT_BALANCED,
                message=f"发票金额不平衡：不含税 {amount_without_tax} + 税额 {tax_amount} ≠ 价税合计 {amount_with_tax}（差额 {diff}）",
                ai_instruction="STOP_RETRYING. 发票金额计算错误，请检查：1) 不含税金额 = 含税金额 / (1 + 税率)；2) 税额 = 含税金额 - 不含税金额",
                accounting_rule="《小企业会计准则》§二/2.1 发票金额计算",
                calculation_detail={
                    "amount_without_tax": float(amount_without_tax),
                    "tax_amount": float(tax_amount),
                    "amount_with_tax": float(amount_with_tax),
                    "diff": float(diff)
                }
            )

    def validate_invoice_line_amounts(
        self,
        lines: list[dict],
        *,
        amount_without_tax: Decimal,
        tax_amount: Decimal,
        amount_with_tax: Decimal,
        is_red_invoice: bool = False,
    ) -> list[dict]:
        """校验行金额与整票三项逐分相等，返回归一化行金额。

        多行含税票必须有行税额；单行票可用整票税额兜底；零税额多行按 0 行税额。
        红字发票暂沿用既有口径，不做行合计校验。
        """
        if not lines or is_red_invoice:
            return []

        header_net = _d(amount_without_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        header_tax = _d(tax_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        header_gross = _d(amount_with_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        normalized = []
        values = []
        for index, line in enumerate(lines, start=1):
            quantity = _d(line['quantity'])
            unit_price = _d(line['unit_price'])
            line_net = line_amount_from(quantity, unit_price)
            line_tax_raw = line.get('tax_amount')
            line_gross_raw = line.get('amount_with_tax')
            line_tax = resolve_line_tax(
                line_tax_raw,
                line_count=len(lines),
                header_tax=header_tax,
                line_index=index,
            )
            if line_tax_raw is None:
                expected_gross = header_gross if len(lines) == 1 else line_net
                if line_gross_raw is not None:
                    provided_gross = _d(line_gross_raw).quantize(Q2, rounding=ROUND_HALF_UP)
                    if provided_gross != expected_gross:
                        raise AccountingError(
                            code=AccountingErrorCode.INVOICE_AMOUNTS_NOT_BALANCED,
                            message=(
                                f'发票第 {index} 行含税 {provided_gross} 与可核算行含税 '
                                f'{expected_gross} 不一致（行税额缺失时不得静默改写）'
                            ),
                            ai_instruction="STOP_RETRYING. 行税额缺失时，行含税必须与整票/行净额规则一致；请补录行税额。",
                            accounting_rule="《小企业会计准则》§二/2.1 发票金额计算",
                            calculation_detail={
                                'line': index,
                                'provided_gross': float(provided_gross),
                                'expected_gross': float(expected_gross),
                            },
                        )
                line_gross = expected_gross
                value = LineTax(line_net, line_tax, line_gross)
                require_balanced(
                    value,
                    on_mismatch=lambda line, i=index: self._raise_line_mismatch(
                        i, line, fallback=True),
                )
            else:
                line_gross = ((line_net + line_tax).quantize(Q2, rounding=ROUND_HALF_UP)
                              if line_gross_raw is None
                              else _d(line_gross_raw).quantize(Q2, rounding=ROUND_HALF_UP))
                value = LineTax(line_net, line_tax, line_gross)
                if line_gross_raw is not None:
                    require_balanced(
                        value,
                        on_mismatch=lambda line, i=index: self._raise_line_mismatch(
                            i, line, fallback=False),
                    )
            values.append(value)
            normalized.append({
                'line_net': value.net,
                'line_tax': value.tax,
                'line_gross': value.gross,
            })

        require_header_totals(
            values,
            header_net=header_net,
            header_tax=header_tax,
            header_gross=header_gross,
            on_mismatch=lambda totals: self._raise_invoice_totals_mismatch(
                totals, (header_net, header_tax, header_gross)),
        )
        return normalized

    @staticmethod
    def _raise_line_mismatch(index: int, line: LineTax, *, fallback: bool):
        raise AccountingError(
            code=AccountingErrorCode.INVOICE_AMOUNTS_NOT_BALANCED,
            message=(
                f'发票第 {index} 行：不含税 {line.net} + '
                f'{"兜底行税额" if fallback else "行税额"} {line.tax} '
                f'≠ 行含税 {line.gross}'
            ),
            ai_instruction=(
                "STOP_RETRYING. 单行/零税额多行的行含税必须等于行不含税+行税额，不能保留不一致的行含税。"
                if fallback else
                "STOP_RETRYING. 核对行不含税、行税额和行含税，不能用整票金额反推行。"
            ),
            accounting_rule="《小企业会计准则》§二/2.1 发票金额计算",
            calculation_detail={
                'line': index,
                'line_net': float(line.net),
                'line_tax': float(line.tax),
                'line_gross': float(line.gross),
            },
        )

    @staticmethod
    def _raise_invoice_totals_mismatch(totals, headers):
        sum_net, sum_tax, sum_gross = totals
        header_net, header_tax, header_gross = headers
        raise AccountingError(
            code=AccountingErrorCode.INVOICE_AMOUNTS_NOT_BALANCED,
            message=(
                f'发票行合计与整票不平：行不含税 {sum_net} / 整票 {header_net}，'
                f'行税额 {sum_tax} / 整票 {header_tax}，'
                f'行含税 {sum_gross} / 整票 {header_gross}'
            ),
            ai_instruction="STOP_RETRYING. 核对票面逐行金额与整票合计，不静默摊尾差。",
            accounting_rule="《小企业会计准则》§二/2.1 发票金额计算",
            calculation_detail={
                'sum_net': float(sum_net), 'header_net': float(header_net),
                'sum_tax': float(sum_tax), 'header_tax': float(header_tax),
                'sum_gross': float(sum_gross), 'header_gross': float(header_gross),
            },
        )

    # ═══════════════════════════════════════════════════════════
    # 采购退货
    # ═══════════════════════════════════════════════════════════

    def purchase_original_line_cost(
        self,
        *,
        movement_cost,
        movement_present: bool,
        line_net,
        line_gross,
        header_gross,
        line_count: int,
        enable_vat_deduction: bool,
        product_id: int,
    ) -> Decimal:
        """采购退货「原行成本」唯一实现：与原采购入账同一口径。

        取数顺序（不可同时兼容其他写法）：
        1. 原入库 StockMove.total_cost_l2：已过账的实际成本，库存冲回与凭证同源；
        1b. 流水存在但成本为空：拒绝（历史脏数据不得改用票面金额顶替）；
        2. 无流水、可抵扣：票面行不含税金额；
        3. 无流水、不可抵扣：票面行含税金额；
        4. 无流水、不可抵扣单行票：整票价税合计（口径11 特许，与采购入账
           `FinanceEngine._non_deductible_purchase_costs` 一致）；
        5. 其余缺值一律拒绝，不得改用另一金额字段顶替（AP-7.3 / G-40）。
        """
        if movement_present:
            if movement_cost is None:
                raise BusinessError(
                    code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                    data={"field": "StockMove.total_cost_l2",
                          "field_label": "采购入库流水成本",
                          "product_id": product_id},
                )
            return _d(movement_cost).copy_abs().quantize(Q2, rounding=ROUND_HALF_UP)
        if enable_vat_deduction:
            return _d(line_net).copy_abs().quantize(Q2, rounding=ROUND_HALF_UP)
        if line_gross is not None:
            return _d(line_gross).copy_abs().quantize(Q2, rounding=ROUND_HALF_UP)
        if line_count == 1 and header_gross is not None:
            return _d(header_gross).copy_abs().quantize(Q2, rounding=ROUND_HALF_UP)
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "PurchaseItem.amount_with_tax_l1",
                  "field_label": "采购行含税额",
                  "product_id": product_id},
        )

    def cumulative_return_target(
        self, original_total, original_quantity, cumulative_quantity
    ) -> Decimal:
        """累计应冲回金额 = 原行金额 × 累计退货数量 ÷ 原数量，ROUND_HALF_UP。"""
        total = _d(original_total)
        quantity = _d(original_quantity)
        cumulative = _d(cumulative_quantity)
        if quantity <= 0:
            return Decimal("0.00")
        return (total * cumulative / quantity).quantize(Q2, rounding=ROUND_HALF_UP)

    def calculate_return_amounts(
        self,
        *,
        original_cost,
        original_tax,
        original_quantity,
        cumulative_quantity,
        prior_cost,
        prior_tax,
    ) -> ReturnAllocationAmounts:
        """按累计差额算本次应冲回的成本与税额，尾差在退满时自动闭合。"""
        target_cost = self.cumulative_return_target(
            original_cost, original_quantity, cumulative_quantity)
        target_tax = self.cumulative_return_target(
            original_tax, original_quantity, cumulative_quantity)
        return ReturnAllocationAmounts(
            target_cost=target_cost,
            current_cost=(target_cost - _d(prior_cost)).quantize(
                Q2, rounding=ROUND_HALF_UP),
            target_tax=target_tax,
            current_tax=(target_tax - _d(prior_tax)).quantize(
                Q2, rounding=ROUND_HALF_UP),
        )

    # ═══════════════════════════════════════════════════════════
    # 固定资产折旧
    # ═══════════════════════════════════════════════════════════

    def calculate_depreciation_straight_line(
        self,
        original_value: Decimal,
        salvage_rate: Decimal,
        useful_life: int,
        months_used: int
    ) -> DepreciationResult:
        """年限平均法（直线法）折旧

        公式：月折旧 = 原值 × (1 - 残值率) / 使用寿命(月)
        依据：《小企业会计准则》§二/2.2 固定资产折旧
        """
        original_value = _d(original_value)
        salvage_rate = _d(salvage_rate)

        # 输入校验
        if original_value <= Decimal('0'):
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_ORIGINAL_VALUE_INVALID,
                message=f"固定资产原值必须大于0：{original_value}",
                ai_instruction="STOP_RETRYING. 原值必须是正数",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        if salvage_rate < Decimal('0') or salvage_rate > Decimal('1'):
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_SALVAGE_RATE_INVALID,
                message=f"残值率必须在0到1之间：{salvage_rate}",
                ai_instruction="STOP_RETRYING. 残值率必须是0到1之间的小数（如0.05表示5%）",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        if useful_life <= 0:
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO,
                message="固定资产使用寿命必须大于0",
                ai_instruction="STOP_RETRYING. 使用寿命必须是正整数（单位：月）",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        # 计算月折旧
        depreciable_value = original_value * (Decimal('1') - salvage_rate)
        monthly_depreciation = (depreciable_value / Decimal(str(useful_life))).quantize(Q2, rounding=ROUND_HALF_UP)

        # 计算累计折旧（不得超过应计折旧总额，尾差归最后一期）
        accumulated_depreciation = _accumulated_within_cap(
            monthly_depreciation, months_used, useful_life, depreciable_value)

        # 计算净值
        net_value = original_value - accumulated_depreciation

        return DepreciationResult(
            monthly_depreciation=monthly_depreciation,
            accumulated_depreciation=accumulated_depreciation,
            net_value=net_value
        )

    def calculate_depreciation_double_declining(
        self,
        original_value: Decimal,
        useful_life: int,
        months_used: int
    ) -> DepreciationResult:
        """双倍余额递减法折旧

        公式：月折旧率 = 2 / 使用寿命(月)
              月折旧 = 期初净值 × 月折旧率
        依据：《小企业会计准则》§二/2.2 固定资产折旧
        """
        original_value = _d(original_value)

        # 输入校验
        if original_value <= Decimal('0'):
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_ORIGINAL_VALUE_INVALID,
                message=f"固定资产原值必须大于0：{original_value}",
                ai_instruction="STOP_RETRYING. 原值必须是正数",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        if useful_life <= 0:
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO,
                message="固定资产使用寿命必须大于0",
                ai_instruction="STOP_RETRYING. 使用寿命必须是正整数（单位：月）",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        # 计算月折旧率
        monthly_rate = DOUBLE_DECLINING_FACTOR / Decimal(str(useful_life))

        # 逐月计算折旧
        net_value = original_value
        total_depreciation = Decimal('0')
        monthly_depreciation = Decimal('0')

        for month in range(months_used):
            monthly_depreciation = (net_value * monthly_rate).quantize(Q2, rounding=ROUND_HALF_UP)
            net_value -= monthly_depreciation
            total_depreciation += monthly_depreciation

            # 净值不能低于0
            if net_value < Decimal('0'):
                net_value = Decimal('0')
                break

        return DepreciationResult(
            monthly_depreciation=monthly_depreciation,
            accumulated_depreciation=total_depreciation,
            net_value=net_value
        )

    def calculate_depreciation_sum_of_years(
        self,
        original_value: Decimal,
        salvage_rate: Decimal,
        useful_life: int,
        months_used: int
    ) -> DepreciationResult:
        """年数总和法折旧

        公式：年数总和 = n × (n + 1) / 2
              年折旧 = (原值 - 残值) × (剩余年限 / 年数总和)
        依据：《小企业会计准则》§二/2.2 固定资产折旧
        """
        original_value = _d(original_value)
        salvage_rate = _d(salvage_rate)

        # 输入校验
        if original_value <= Decimal('0'):
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_ORIGINAL_VALUE_INVALID,
                message=f"固定资产原值必须大于0：{original_value}",
                ai_instruction="STOP_RETRYING. 原值必须是正数",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        if salvage_rate < Decimal('0') or salvage_rate > Decimal('1'):
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_SALVAGE_RATE_INVALID,
                message=f"残值率必须在0到1之间：{salvage_rate}",
                ai_instruction="STOP_RETRYING. 残值率必须是0到1之间的小数（如0.05表示5%）",
                accounting_rule="《小企业会计准则》§二/2.2 固定资产折旧"
            )

        if useful_life <= 0:
            raise AccountingError(
                code=AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO,
                message="固定资产使用寿命必须大于0",
                ai_instruction="STOP_RETRYING. 使用寿命必须是正整数（单位：月）",
                accounting_rule="《小企业会计准则》第三十条"
            )

        # 计算年数总和（useful_life 是月数，转为年数）
        # 不足一年的寿命按 1 年计，避免 n=0 时年数总和为 0 触发除零
        n = max(1, useful_life // 12)
        sum_of_years = n * (n + 1) // 2

        # 计算应计折旧总额
        depreciable_value = original_value * (Decimal('1') - salvage_rate)
        cap = depreciable_value.quantize(Q2, rounding=ROUND_HALF_UP)
        salvage_value = original_value * salvage_rate

        # 逐月计算折旧
        total_depreciation = Decimal('0')
        monthly_depreciation = Decimal('0')
        current_value = original_value

        for month in range(months_used):
            # 计算当前月份对应的剩余年限
            remaining_months = useful_life - month
            remaining_years = Decimal(str(remaining_months)) / MONTHS_PER_YEAR

            # 月折旧 = 应计折旧总额 × (剩余年限 / 年数总和) / 12
            monthly_depreciation = (depreciable_value * remaining_years / Decimal(str(sum_of_years)) / MONTHS_PER_YEAR).quantize(Q2, rounding=ROUND_HALF_UP)

            # 累计不得超过应计折旧总额：尾差归最后一期，净值不低于残值
            if total_depreciation + monthly_depreciation > cap:
                monthly_depreciation = cap - total_depreciation
                total_depreciation = cap
                current_value = original_value - cap
                break

            current_value -= monthly_depreciation
            total_depreciation += monthly_depreciation

            if current_value < salvage_value:
                current_value = salvage_value
                break

        return DepreciationResult(
            monthly_depreciation=monthly_depreciation,
            accumulated_depreciation=total_depreciation,
            net_value=current_value
        )

    # ═══════════════════════════════════════════════════════════
    # 无形资产摊销
    # ═══════════════════════════════════════════════════════════

    def calculate_intangible_amortization(
        self,
        original_value: Decimal,
        useful_life: int,
        months_used: int
    ) -> AmortizationResult:
        """无形资产年限平均法摊销

        公式：
        - 月摊销额 = 原值 ÷ 使用寿命(月)
        - 累计摊销 = 月摊销额 × min(已用月数, 使用寿命)
        - 净值 = 原值 - 累计摊销

        依据：《小企业会计准则》§二/2.3 无形资产摊销 + 第四十一条
        > 无形资产应当在其使用寿命内采用年限平均法进行摊销。
        > 小企业不能可靠估计无形资产使用寿命的，摊销期不得低于 10 年。
        """
        original_value = _d(original_value)

        # 输入校验：原值必须大于 0
        if original_value <= Decimal('0'):
            raise AccountingError(
                code=AccountingErrorCode.AMORTIZATION_ORIGINAL_VALUE_INVALID,
                message=f"无形资产原值必须大于0：{original_value}",
                ai_instruction="STOP_RETRYING. 原值必须是正数",
                accounting_rule="《小企业会计准则》§二/2.3 无形资产摊销"
            )

        # 输入校验：使用寿命必须大于 0（单位：月）
        if useful_life <= 0:
            raise AccountingError(
                code=AccountingErrorCode.AMORTIZATION_USEFUL_LIFE_ZERO,
                message="无形资产使用寿命必须大于0",
                ai_instruction="STOP_RETRYING. 使用寿命必须是正整数（单位：月）",
                accounting_rule="《小企业会计准则》§二/2.3 无形资产摊销"
            )

        # 月摊销额 = 原值 ÷ 使用寿命(月)（Q2 量化，符合 AP-7 金额精度规范）
        monthly_amortization = (original_value / Decimal(str(useful_life))).quantize(Q2, rounding=ROUND_HALF_UP)

        # 累计摊销：不得超过原值（无形资产无残值），尾差归最后一期
        accumulated_amortization = _accumulated_within_cap(
            monthly_amortization, months_used, useful_life, original_value)

        # 净值 = 原值 - 累计摊销
        net_value = original_value - accumulated_amortization

        return AmortizationResult(
            monthly_amortization=monthly_amortization,
            accumulated_amortization=accumulated_amortization,
            net_value=net_value
        )


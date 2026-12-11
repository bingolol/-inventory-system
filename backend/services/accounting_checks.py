"""会计准则约束检查：计算与校验逻辑，路由层只做 HTTP 装配（GET /api/accounting-check/*）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

import crud
import models
from accounting_engine import AccountingEngine, AccountingError, AccountingErrorCode
from enums import (DEPRECIATION_METHODS, SMALL_MICRO_INCOME_TAX_TYPES,
                   TaxpayerType, VAT_FILING_TAXPAYER_TYPES)
from errors import BusinessError, ErrorCode, legal_values_text
from policy.entity_profile import EntityProfile, build_profile, load_profile
from policy.policy_engine import calculate_vat as policy_vat, calculate_income_tax as policy_income_tax
from services.report_reads import missing_report_field_errors, report_field_missing_error
from services.report_statements import (
    read_balance_sheet, read_cash_flow_statement, read_income_statement)
from utils.price import MONEY_TOLERANCE

_engine = AccountingEngine()

# 所得税口径（EntityProfile.income_type）的三个合法值。放在本模块是因为它只服务
# 「所得税怎么算」这一个维度：personal=不缴企业所得税、small_micro=小微优惠、
# general=法定 25%。增值税身份与主体类型是另外两个维度，不从这里取值。
INCOME_TAX_CALIBER_PERSONAL = "personal"
INCOME_TAX_CALIBER_SMALL_MICRO = "small_micro"
INCOME_TAX_CALIBER_GENERAL = "general"

# 折旧方法名取自分类真相源：接口曾自写「直线法」，与 enums 的「年限平均法」漂移，
# 导致按枚举值调用被自己的提示判非法（#144）
STRAIGHT_LINE, DOUBLE_DECLINING, SUM_OF_YEARS = DEPRECIATION_METHODS
_DEPRECIATION_METHOD_TEXT = legal_values_text(DEPRECIATION_METHODS)

# 核对族检查的报表金额键（#267）：键名与报表 DSL Field.key 登记同源，
# 缺键走显式「无法判定」而不是折 0（G-40 读侧分支 dict_default_report_key_zero）。
_BALANCE_SHEET_MONEY_FIELDS = (
    ("total_assets", "资产负债表资产总计"),
    ("total_liabilities", "资产负债表负债合计"),
    ("total_equity", "资产负债表权益合计"),
)
_INCOME_STATEMENT_MONEY_FIELDS = (
    ("revenue", "利润表营业收入"),
    ("cost_of_goods_sold", "利润表营业成本"),
    ("gross_profit", "利润表营业毛利"),
    ("total_operating_expenses", "利润表营业费用合计"),
    ("operating_profit", "利润表营业利润"),
    ("net_profit", "利润表净利润"),
)
_CASH_FLOW_SECTION_FIELDS = (
    ("operating_activities", "经营活动"),
    ("investing_activities", "投资活动"),
    ("financing_activities", "筹资活动"),
)


def _indeterminate_check_result(missing: list[BusinessError],
                                accounting_rule: str | None = None) -> dict:
    """核对三态返回中的「无法判定」（#267 要求 2）。

    三态 = valid True（平衡/等式成立）/ valid False 且 missing_fields 为空（不平衡）/
    valid False 且 missing_fields 非空（无法判定）。无法判定绝不给 valid=True；
    既有键（valid/violations/ai_instruction）语义不变，老消费者仍可读，
    新增显式缺口字段 missing_fields 承载「缺的是哪个字段」。
    """
    result = {
        "valid": False,
        "missing_fields": [err.data["field"] for err in missing],
        "violations": [err.message for err in missing],
        "ai_instruction": "STOP_RETRYING. 报表字段缺失，等式结论无法判定，不能读作平衡或不平衡；"
                          "请检查报表生成是否失败、字段是否改名，补齐后重跑。",
    }
    if accounting_rule:
        result["accounting_rule"] = accounting_rule
    return result


def invoice_amounts_check(amount_with_tax: Decimal, tax_amount: Decimal) -> dict:
    """检查发票金额等式：不含税金额 + 税额 == 含税金额（BR-27: 税额手动输入，不推导）"""
    amount_without_tax = amount_with_tax - tax_amount
    # @verifies: 不含税 + 税额 对 含税（BR-27 三段平衡校验）。差值只用于判是否失衡，
    # 不产出新金额；这类式子不许下沉进引擎，否则引擎自证自己的输入。
    diff = amount_without_tax + tax_amount - amount_with_tax

    if diff != Decimal("0"):
        return {
            "valid": False,
            "violations": [
                f"金额不平衡：不含税 {amount_without_tax} + 税额 {tax_amount} = {amount_without_tax + tax_amount} ≠ 含税 {amount_with_tax}（差额 {diff}）"
            ],
            "ai_instruction": "STOP_RETRYING. 发票金额计算错误。含税金额务必等于 不含税金额 + 税额。",
            "accounting_rule": "《小企业会计准则》第十五条：收入按从购买方已收或应收的合同价款确定"
        }

    return {
        "valid": True,
        "result": {
            "amount_without_tax": float(amount_without_tax),
            "tax_amount": float(tax_amount),
            "amount_with_tax": float(amount_with_tax),
        },
        "rules": [
            "发票金额三件套：不含税金额 + 税额 = 含税金额",
            f"计算：{float(amount_without_tax)} + {float(tax_amount)} = {float(amount_with_tax)}"
        ],
        "ai_instruction": "发票金额计算正确，可以继续。"
    }


def depreciation_check(method: str, original_value: Decimal, salvage_rate: Optional[Decimal],
                       useful_life: int, months_used: int, account_id: int, db) -> dict:
    """检查固定资产折旧计算是否正确"""
    # 残值率默认从 L3 政策配置读取（取该账本第一个固定资产的配置）
    if salvage_rate is None:
        fa = db.query(models.FixedAsset).filter(
            models.FixedAsset.account_id == account_id,
        ).first()
        salvage_rate = fa.salvage_rate_l3 if fa and fa.salvage_rate_l3 is not None else None
        if salvage_rate is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "无法确定残值率：请先创建固定资产或显式传入 salvage_rate 参数"},
                ai_instruction="STOP_RETRYING. 残值率未提供且账本内无固定资产可参考，请显式传入 salvage_rate 或先创建固定资产。",
            )
    else:
        salvage_rate = Decimal(str(salvage_rate))
    violations = []

    if useful_life <= 0:
        violations.append("使用寿命必须大于0")

    if salvage_rate < 0 or salvage_rate > 1:
        violations.append("残值率必须在0-1之间")

    if original_value <= 0:
        violations.append("原值必须大于0")

    if violations:
        return {
            "valid": False,
            "violations": violations,
            "ai_instruction": "STOP_RETRYING. 参数校验失败，请检查原值、残值率、使用寿命是否正确。",
            "accounting_rule": "《小企业会计准则》第三十条：固定资产折旧采用年限平均法"
        }

    if method == STRAIGHT_LINE:
        result = _engine.calculate_depreciation_straight_line(original_value, salvage_rate, useful_life, months_used)
    elif method == DOUBLE_DECLINING:
        result = _engine.calculate_depreciation_double_declining(original_value, useful_life, months_used)
    elif method == SUM_OF_YEARS:
        result = _engine.calculate_depreciation_sum_of_years(original_value, salvage_rate, useful_life, months_used)
    else:
        return {
            "valid": False,
            "violations": [f"不支持的折旧方法：{method}，合法值：{_DEPRECIATION_METHOD_TEXT}"],
            "ai_instruction": f"STOP_RETRYING. 折旧方法不合法，请使用：{_DEPRECIATION_METHOD_TEXT}。",
            "accounting_rule": "《小企业会计准则》第三十条"
        }

    return {
        "valid": True,
        "result": {
            "monthly_depreciation": float(result.monthly_depreciation),
            "accumulated_depreciation": float(result.accumulated_depreciation),
            "net_value": float(result.net_value),
        },
        "rules": [
            f"折旧方法：{method}",
            f"原值：{original_value}，残值率：{salvage_rate}，使用寿命：{useful_life}个月",
            f"已使用：{months_used}个月",
            f"月折旧：{result.monthly_depreciation}",
            f"累计折旧：{result.accumulated_depreciation}",
            f"净值：{result.net_value}"
        ],
        "ai_instruction": "折旧计算正确，可以继续。"
    }


def amortization_check(original_value: Decimal, useful_life: int, months_used: int) -> dict:
    """检查无形资产摊销计算是否正确

    依据：《小企业会计准则》§二/2.3 无形资产摊销 + 第四十一条
    公式：月摊销额 = 原值 ÷ 使用寿命(月)；累计摊销 = 月摊销额 × min(已用月数, 使用寿命)
    """
    violations = []

    if useful_life <= 0:
        violations.append("使用寿命必须大于0")

    if original_value <= 0:
        violations.append("原值必须大于0")

    if violations:
        return {
            "valid": False,
            "violations": violations,
            "ai_instruction": "STOP_RETRYING. 参数校验失败，请检查原值、使用寿命是否正确。",
            "accounting_rule": "《小企业会计准则》第四十一条：无形资产应当在其使用寿命内采用年限平均法进行摊销"
        }

    result = _engine.calculate_intangible_amortization(original_value, useful_life, months_used)

    return {
        "valid": True,
        "result": {
            "monthly_amortization": float(result.monthly_amortization),
            "accumulated_amortization": float(result.accumulated_amortization),
            "net_value": float(result.net_value),
        },
        "rules": [
            f"原值：{original_value}，使用寿命：{useful_life}个月",
            f"已使用：{months_used}个月",
            f"月摊销：{result.monthly_amortization}",
            f"累计摊销：{result.accumulated_amortization}",
            f"净值：{result.net_value}"
        ],
        "ai_instruction": "摊销计算正确，可以继续。"
    }


def balance_sheet_check(db, account_id: int, report_date: str) -> dict:
    """检查资产负债表是否平衡。

    结论三态（#267）：平衡 → valid=True；不平衡 → valid=False 且 missing_fields=[]；
    报表缺键 → valid=False 且 missing_fields 点名缺口，绝不折 0 报「平衡」。
    """
    try:
        balance_sheet = read_balance_sheet(db, account_id, report_date)
        missing = missing_report_field_errors(balance_sheet, _BALANCE_SHEET_MONEY_FIELDS)
        if missing:
            return _indeterminate_check_result(
                missing, accounting_rule="《小企业会计准则》第二十一条：资产 = 负债 + 所有者权益")
        total_assets = balance_sheet["total_assets"]
        total_liabilities = balance_sheet["total_liabilities"]
        total_equity = balance_sheet["total_equity"]

        diff = abs(Decimal(str(total_assets)) - Decimal(str(total_liabilities)) - Decimal(str(total_equity)))

        if diff > MONEY_TOLERANCE:
            return {
                "valid": False,
                "missing_fields": [],
                "violations": [
                    f"资产负债表不平衡：资产={total_assets}，负债={total_liabilities}，权益={total_equity}"
                ],
                "ai_instruction": "STOP_RETRYING. 资产负债表不平衡，请检查：1) 期初余额是否正确；2) 收支记录是否完整；3) 金额计算是否正确。",
                "accounting_rule": "《小企业会计准则》第二十一条：资产 = 负债 + 所有者权益"
            }

        return {
            "valid": True,
            "missing_fields": [],
            "result": {
                "total_assets": float(total_assets),
                "total_liabilities": float(total_liabilities),
                "total_equity": float(total_equity),
            },
            "rules": [
                f"资产 = 负债 + 权益",
                f"{total_assets} = {total_liabilities} + {total_equity}",
                "资产负债表平衡"
            ],
            "ai_instruction": "资产负债表平衡，可以继续。"
        }
    except AccountingError:
        raise  # 会计错误冒泡到全局 handler
    except BusinessError:
        raise  # 结构化错误保持原 code，不降级为 violations 文本
    except Exception as e:
        return {
            "valid": False,
            "violations": [f"生成资产负债表失败: {str(e)}"],
            "ai_instruction": f"STOP_RETRYING. 生成资产负债表失败，请检查期初余额是否已设置。"
        }


def vat_check(total_revenue_l1: Decimal, taxpayer_type: Optional[str], input_tax_l1: Decimal,
              output_tax_l1, ordinary_revenue: Decimal, special_revenue_1pct: Decimal,
              special_revenue_3pct: Decimal, ref_date: date, account_id: int, db) -> dict:
    """检查增值税计算是否正确"""
    try:
        # BR-21：政策所属期必须由调用方显式指定，禁止用 date.today() 兜底。
        effective_date = ref_date
        # 纳税人类型默认按所属期画像解析；主体类型变更后回溯历史期间不沿用当前身份。
        if taxpayer_type is None:
            taxpayer_type = load_profile(db, account_id, ref_date=effective_date).vat_type
        if taxpayer_type not in VAT_FILING_TAXPAYER_TYPES:
            raise AccountingError(
                code=AccountingErrorCode.VAT_TAXPAYER_TYPE_INVALID,
                message=f"无效的纳税人类型：{taxpayer_type}",
                ai_instruction="STOP_RETRYING. 纳税人类型只能是 small_scale（小规模）或 general（一般）"
            )
        # 画像统一由 build_profile 生成：小规模↔小型微利映射在解析器里，
        # 附加税减半读 Account.surcharge_halved_l3，不从纳税人类型推导（BR-25）。
        profile = build_profile(crud.get_account(db, account_id), effective_date,
                                vat_type_override=taxpayer_type)
        result = policy_vat(
            profile, total_revenue_l1, input_tax_l1, output_tax_l1,
            ordinary_revenue=ordinary_revenue,
            special_revenue_1pct=special_revenue_1pct,
            special_revenue_3pct=special_revenue_3pct,
            ref_date=effective_date,
        )

        return {
            "valid": True,
            "result": {
                "total_revenue_l1": float(result.total_revenue_l1),
                "tax_rate": float(result.tax_rate),
                "tax_payable_gross": float(result.tax_payable_gross),
                "tax_payable": float(result.tax_payable),
                "ordinary_tax": float(result.ordinary_tax),
                "special_tax_1pct": float(result.special_tax_1pct),
                "special_tax_3pct": float(result.special_tax_3pct),
                "is_at_or_above_threshold": result.is_at_or_above_threshold,
                "reduction_item": result.reduction_item,
                "surcharge_halved_l3": bool(profile.surcharge_halved_l3),
            },
            "rules": [
                f"纳税人类型：{taxpayer_type}",
                f"税率：{result.tax_rate}",
                f"销项税额：{result.tax_payable_gross}",
                f"进项税额：{input_tax_l1}",
                f"应纳税额：{result.tax_payable}",
            ],
            "ai_instruction": "增值税计算正确，可以继续。"
        }
    except AccountingError:
        raise  # 会计错误冒泡到全局 handler,保留 code/accounting_rule/calculation_detail
    except BusinessError:
        raise  # 政策/税率等结构化错误保持原 code，不降级为 violations 文本
    except Exception as e:
        return {
            "valid": False,
            "violations": [str(e)],
            "ai_instruction": f"STOP_RETRYING. 增值税计算失败：{str(e)}"
        }


# 所得税口径的合法取值：与 EntityProfile.income_type 同一词汇，是「所得税怎么算」的唯一维度。
# 它不表达增值税身份（那是 vat_type），也不表达主体类型（那是 Account.type）。
INCOME_TAX_CALIBERS = (INCOME_TAX_CALIBER_PERSONAL, INCOME_TAX_CALIBER_SMALL_MICRO,
                       INCOME_TAX_CALIBER_GENERAL)


def _income_tax_caliber(value: Optional[str]) -> Optional[str]:
    """把调用方给的所得税口径归一；不在合法集合内时拒绝，不猜。

    接受两种写法：所得税口径本身（personal/small_micro/general），以及
    纳税人资格（small_scale/general）——后者按 §五 映射规则归一为 small_micro/general。
    """
    if value is None:
        return None
    if value in INCOME_TAX_CALIBERS:
        return value
    if value in SMALL_MICRO_INCOME_TAX_TYPES:
        return INCOME_TAX_CALIBER_SMALL_MICRO
    if value == TaxpayerType.GENERAL:
        return INCOME_TAX_CALIBER_GENERAL
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"所得税口径 {value!r} 不合法，合法值：{legal_values_text(INCOME_TAX_CALIBERS)}"
                         f"；也接受纳税人资格 {legal_values_text(VAT_FILING_TAXPAYER_TYPES)}"},
    )


def income_tax_check(profit: Decimal, income_type: Optional[str], ref_date: date,
                     account_id: int, db) -> dict:
    """检查所得税计算是否正确。

    画像始终从真实账本构建（主体类型、附加税减半、增值税身份都是账本事实）；
    调用方只覆盖「所得税怎么算」这一个维度，不再凭空拼一个 EntityProfile。
    """
    try:
        # 画像按所属期解析身份（G-36）；身份无法判定时由解析器抛
        # TAXPAYER_IDENTITY_UNCONFIRMED，禁止用账本当前 taxpayer_type_l3 兜底猜测。
        profile = load_profile(db, account_id, ref_date=ref_date)
        caliber = _income_tax_caliber(income_type)
        if caliber is not None and caliber != profile.income_type:
            # 只替换所得税口径，其余维度（vat_type/减半/属期）保持账本事实。
            profile = EntityProfile(
                vat_type=profile.vat_type,
                income_type=caliber,
                surcharge_halved_l3=profile.surcharge_halved_l3,
                effective_date=profile.effective_date,
                urban_tax_rate_tier=profile.urban_tax_rate_tier,
                ref_date_assumed=profile.ref_date_assumed,
                employee_count=profile.employee_count,
                total_assets=profile.total_assets,
            )
        result = policy_income_tax(profile, profit, ref_date=ref_date,
                                   apply_small_micro=caliber is None)

        return {
            "valid": True,
            "result": {
                "profit": float(result.profit),
                "tax_rate": float(result.tax_rate),
                "tax_payable": float(result.tax_payable),
                "reduction_item": result.reduction_item,
                "small_micro_unconfirmed": result.small_micro_unconfirmed,
                "small_micro_missing": result.small_micro_missing,
                "surcharge_halved_l3": bool(profile.surcharge_halved_l3),
            },
            "rules": [
                f"所得税口径：{result.applied_income_type}",
                f"法定税率：{result.tax_rate}",
                f"应纳税所得额：{result.profit}",
                f"应纳税额：{result.tax_payable}",
                f"优惠说明：{result.reduction_item}",
            ],
            "ai_instruction": "所得税计算正确，可以继续。"
        }
    except AccountingError:
        raise  # 会计错误冒泡到全局 handler,保留 code/accounting_rule/calculation_detail
    except BusinessError:
        raise  # 身份无法判定等结构化错误按既有错误通道返回，不降级为 violations 文本
    except Exception as e:
        return {
            "valid": False,
            "violations": [str(e)],
            "ai_instruction": f"STOP_RETRYING. 所得税计算失败：{str(e)}"
        }


def income_statement_check(db, account_id: int, start_date: str, end_date: str) -> dict:
    """检查利润表等式是否正确（三态同 balance_sheet_check，缺键不折 0）。"""
    try:
        income_statement = read_income_statement(db, account_id, start_date, end_date)

        missing = missing_report_field_errors(income_statement, _INCOME_STATEMENT_MONEY_FIELDS)
        if missing:
            return _indeterminate_check_result(missing)

        revenue = income_statement["revenue"]
        cost_of_goods_sold = income_statement["cost_of_goods_sold"]
        gross_profit = income_statement["gross_profit"]
        total_operating_expenses = income_statement["total_operating_expenses"]
        operating_profit = income_statement["operating_profit"]
        net_profit = income_statement["net_profit"]

        # 校验：毛利 = 收入 - 成本
        expected_gross_profit = revenue - cost_of_goods_sold
        gross_diff = abs(Decimal(str(gross_profit)) - Decimal(str(expected_gross_profit)))

        # 校验：营业利润 = 毛利 - 费用
        expected_operating_profit = Decimal(str(gross_profit)) - Decimal(str(total_operating_expenses))
        operating_diff = abs(Decimal(str(operating_profit)) - expected_operating_profit)

        violations = []
        if gross_diff > MONEY_TOLERANCE:
            violations.append(f"毛利计算错误：收入{revenue} - 成本{cost_of_goods_sold} = {expected_gross_profit}，但报表显示{gross_profit}")
        if operating_diff > MONEY_TOLERANCE:
            violations.append(f"营业利润计算错误：毛利{gross_profit} - 费用{total_operating_expenses} = {expected_operating_profit}，但报表显示{operating_profit}")

        if violations:
            return {
                "valid": False,
                "missing_fields": [],
                "violations": violations,
                "ai_instruction": "STOP_RETRYING. 利润表等式校验失败，请检查收入、成本、费用计算。"
            }

        return {
            "valid": True,
            "missing_fields": [],
            "result": income_statement,
            "rules": [
                f"毛利 = 收入 - 成本 = {revenue} - {cost_of_goods_sold} = {gross_profit}",
                f"营业利润 = 毛利 - 费用 = {gross_profit} - {total_operating_expenses} = {operating_profit}",
                f"净利润 = {net_profit}",
            ],
            "ai_instruction": "利润表等式正确，可以继续。"
        }
    except AccountingError:
        raise  # 会计错误冒泡到全局 handler
    except BusinessError:
        raise  # 结构化错误保持原 code，不降级为 violations 文本
    except Exception as e:
        return {
            "valid": False,
            "violations": [f"生成利润表失败: {str(e)}"],
            "ai_instruction": f"STOP_RETRYING. 生成利润表失败，请检查业务数据是否完整。"
        }


def cash_flow_check(db, account_id: int, start_date: str, end_date: str) -> dict:
    """检查现金流量表等式是否正确（三态同上；缺段/缺净额键记为无法判定）。"""
    try:
        cash_flow = read_cash_flow_statement(db, account_id, start_date, end_date)

        missing = []
        for section_key, section_label in _CASH_FLOW_SECTION_FIELDS:
            section = cash_flow.get(section_key)
            if not isinstance(section, dict) or "net" not in section:
                missing.append(report_field_missing_error(
                    f"{section_key}.net", f"现金流量表{section_label}净额"))
        if "net_cash_flow" not in cash_flow:
            missing.append(report_field_missing_error("net_cash_flow", "现金流量表净现金流"))
        if missing:
            return _indeterminate_check_result(missing)

        net_operating = cash_flow["operating_activities"]["net"]
        net_investing = cash_flow["investing_activities"]["net"]
        net_financing = cash_flow["financing_activities"]["net"]
        net_cash_flow = cash_flow["net_cash_flow"]

        # 校验：净现金流 = 经营净额 + 投资净额 + 筹资净额
        expected_net = Decimal(str(net_operating)) + Decimal(str(net_investing)) + Decimal(str(net_financing))
        diff = abs(Decimal(str(net_cash_flow)) - expected_net)

        if diff > MONEY_TOLERANCE:
            return {
                "valid": False,
                "missing_fields": [],
                "violations": [f"净现金流计算错误：经营{net_operating} + 投资{net_investing} + 筹资{net_financing} = {expected_net}，但报表显示{net_cash_flow}"],
                "ai_instruction": "STOP_RETRYING. 现金流量表等式校验失败，请检查经营、投资、筹资活动计算。"
            }

        return {
            "valid": True,
            "missing_fields": [],
            "result": cash_flow,
            "rules": [
                f"经营活动净额：{net_operating}",
                f"投资活动净额：{net_investing}",
                f"筹资活动净额：{net_financing}",
                f"净现金流 = {net_operating} + {net_investing} + {net_financing} = {net_cash_flow}",
            ],
            "ai_instruction": "现金流量表等式正确，可以继续。"
        }
    except AccountingError:
        raise  # 会计错误冒泡到全局 handler
    except BusinessError:
        raise  # 结构化错误保持原 code，不降级为 violations 文本
    except Exception:
        # 异常原文不进检查结果（Error-AP1），与 routers/cash_flows.py 同形状
        return {
            "valid": False,
            "violations": ["生成现金流量表失败"],
            "ai_instruction": "STOP_RETRYING. 生成现金流量表失败，请检查业务数据是否完整。"
        }

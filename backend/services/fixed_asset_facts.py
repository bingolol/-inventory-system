"""固定资产原始采购事实及卡片字段规则，供命令和写入契约共同核对。"""
from datetime import date

import models
from enums import ACTIVE_ASSET_STATUSES
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from utils.period import validate_period


def _validate_depreciation_period(period: str) -> None:
    try:
        validate_period(period)
    except (TypeError, ValueError):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"计提期间格式错误: {period}，应为 YYYY-MM"},
        ) from None

def asset_vat_separation(db, account_id, purchase_date, tax_rate):
    """按采购日身份核对是否允许拆进项。税率 0 表示不拆分；不擅自改用户确认的资产原值。"""
    if not tax_rate:
        return False
    from policy.taxpayer_context import context_for_date

    account = db.get(models.Account, account_id)
    profile = context_for_date(db, account, purchase_date)
    if not profile.enable_vat_deduction:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "本账本在采购日不能单列进项税。请按核实的价税合计填资产原值，"
                             "税率填 0（不拆分），本次未建卡。"},
            ai_instruction="STOP_RETRYING. 只在含税总价不清时追问，别猜金额或重复加税。"
                           "按已核实的价税合计传 cost、tax_rate=0，重新预演并核对折旧。",
        )
    return True

def asset_purchase_source(cmd, db, asset_id=None):
    from utils.price import tax_from_rate, with_tax_from
    data = cmd.data
    try:
        start_day = date.fromisoformat(data.start_date)
    except (TypeError, ValueError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"资产启用/入账日期必须是真实 YYYY-MM-DD 日期"}) from exc
    if start_day.isoformat() != data.start_date:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details":"资产启用/入账日期必须是真实 YYYY-MM-DD 日期"})
    if data.accumulated_depreciation != 0:
        raise BusinessError(code=ErrorCode.READONLY_DATA, data={"details":
            "新购资产累计折旧必须由实际计提生成；历史累计折旧请使用有原始凭证的期初/历史登记，不得伪造成新购。"})
    if data.status not in ACTIVE_ASSET_STATUSES:
        raise BusinessError(code=ErrorCode.READONLY_DATA, data={"details":
            "新购资产不能直接登记为报废或已冲红；通过真实处置及反向流程维护原状态。"})
    advancer_name = (cmd.advancer_name or "").strip()
    if data.payment_method == "private_advance" and not advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付建卡必须明确填写 advancer_name（实际垫付人），不得使用系统默认姓名"},
            ai_instruction="STOP_RETRYING. 请先向用户确认实际垫付人姓名，再提交建卡；不得猜测或使用默认姓名。")
    if data.payment_method != "private_advance" and advancer_name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "advancer_name 只在 payment_method=private_advance 时填写"})

    separate_vat = asset_vat_separation(db, cmd.account_id, data.start_date, data.tax_rate)
    # 价税分离：一般纳税人传 tax_rate > 0 时，engine_journal 会拆出 222102 进项税
    tax_amount = tax_from_rate(data.original_value, data.tax_rate)
    journal_source = {
        "asset_id": asset_id,
        "original_value": data.original_value,
        "date": data.start_date,
        "source_model": EntityType.FIXED_ASSET.value,
        "source_id": asset_id,
        "payment_method": data.payment_method,
    }
    if data.payment_method == "private_advance":
        journal_source["amount_with_tax"] = with_tax_from(data.original_value, tax_amount)
    else:
        # 无供应商字段的直接路由按资产本身挂往来，付款结算沿同资产往来核销
        journal_source["partner_id"] = asset_id
        journal_source["partner_type"] = EntityType.FIXED_ASSET.value
    # 进项税是否抵扣是真相源：有税额才可能抵扣，无税额时同样显式给判定，
    # 不让凭证层按缺省值猜「可抵扣」
    journal_source["account_config"] = {"enable_vat_deduction": separate_vat and tax_amount > 0}
    # tax_amount 无条件写入：无税资产（tax_rate=0）也必须显式传 0，
    # 让「确实无税」与「忘了传」区分开。凭证层 _build_asset_purchase 对该键必填，
    # 缺键会抛 FIELD_REQUIRED（G-54）。
    journal_source["tax_amount"] = tax_amount
    if tax_amount > 0:
        journal_source.setdefault("amount_with_tax", with_tax_from(data.original_value, tax_amount))
    return journal_source, advancer_name

CARD_FIELD_COLUMNS = {
    "asset_code": "asset_code",
    "name": "name",
    "category": "category",
    "original_value": "original_value_l1",
    "salvage_rate": "salvage_rate_l3",
    "useful_life": "useful_life_l3",
    "depreciation_method": "depreciation_method_l3",
    "start_date": "start_date_l1",
    "status": "status",
}

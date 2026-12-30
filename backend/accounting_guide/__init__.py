# ⚠️ 注意：本路由仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE），务必使用 `with unit_of_work(db):` 包裹。

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from datetime import date, timedelta
from decimal import Decimal

from database import get_db
from models import Account
from account_dep import get_account_id
from utils.period import quarter_label
from errors import BusinessError, ErrorCode
from policy.entity_profile import build_profile
from services.taxpayer_history import resolve_identity_for_period

from .helper import get_quarter_dates
from .basics import build_guide_examples, build_module_basics, build_module_statements
from .tax_modules import build_module_vat, build_module_income_tax, build_module_surcharge
from enums import VatFilingCycle
from .static_modules import (
    build_module_month_close, build_module_expenses,
    build_module_cogs, build_module_reversal,
)

router = APIRouter()


@router.get("/accounting-guide")
async def get_accounting_guide(
    year: int = Query(..., description="年份"),
    quarter: int = Query(..., ge=1, le=4, description="季度 1-4"),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "账本", "order_id": account_id})

    start_date, end_date = get_quarter_dates(year, quarter)
    identity = resolve_identity_for_period(db, account, start_date, end_date)
    profile = build_profile(
        account, start_date.date(), vat_type_override=identity["taxpayer_type_l3"],
        surcharge_halved_l3=account.surcharge_halved_l3)

    m1 = build_module_basics(db, account_id, start_date, end_date)
    examples = build_guide_examples(db, account_id, start_date, end_date)
    m2 = build_module_vat(db, account_id, start_date, end_date, account)
    m3 = build_module_income_tax(db, account_id, start_date, end_date, profile)
    monthly_small = any(item["taxpayer_type"] == "small_scale"
                        and item["filing_cycle"] == VatFilingCycle.MONTHLY
                        for item in m2["segments"])
    if monthly_small:
        # 月报：每个属期分别适用教育附加门槛、分别按分计算，季度只汇总展示。
        per_period = [
            build_module_surcharge(
                item["vat_payable"], profile.surcharge_halved_l3, profile.urban_tax_rate_tier,
                ref_date=date.fromisoformat(item["period_end"]),
                quarterly_sales=item["revenue"], apply_edu_exemption=(item["taxpayer_type"] == "small_scale"),
                filing_cycle=item["filing_cycle"])
            for item in m2["segments"]
        ]
        m4 = dict(per_period[-1])
        m4["vat_payable_l1"] = m2["vat_payable_l1"]
        m4["total"] = float(sum((Decimal(str(part["total"])) for part in per_period), Decimal("0")))
        m4["breakdown"] = [
            {**line,
             "amount": float(sum((Decimal(str(part["breakdown"][i]["amount"]))
                                  for part in per_period), Decimal("0"))),
             "exempt": all(part["breakdown"][i].get("exempt", False) for part in per_period)}
            for i, line in enumerate(m4["breakdown"])
        ]
        m4["effective_rate"] = "各属期独立计算"
        m4["edu_surcharge_exempt"] = all(part["edu_surcharge_exempt"] for part in per_period)
        m4["reduction_note"] = "季度汇总各月的参考税额；附加税按申报事实登记，实际金额以申报表为准。"
    else:
        m4 = build_module_surcharge(m2["vat_payable_l1"], profile.surcharge_halved_l3,
                                    profile.urban_tax_rate_tier,
                                    ref_date=(end_date - timedelta(days=1)).date(),
                                    quarterly_sales=m2["quarterly_total"],
                                    apply_edu_exemption=(profile.vat_type == "small_scale"))
    m5 = build_module_month_close()
    m6 = build_module_expenses()
    m7 = build_module_cogs()
    m8 = build_module_reversal()
    m9 = build_module_statements(db, account_id, start_date, end_date)

    return {
        "profile": {
            "type": account.type, "name": account.name,
            "taxpayer_type": profile.vat_type,
            "taxpayer_label": "小规模纳税人" if profile.vat_type == "small_scale" else "一般纳税人",
            # GT-D10：展示必须用实际生效口径（applied），不能拿候选的 profile.income_type，
            # 否则小规模超人数时头部写 5%、module_3 却按 25%，同页两个数打架。
            "income_type": m3["entity_type"],
            "income_label": "小微资格待核（税额仅供参考）" if m3["small_micro_unconfirmed"] else {
                "personal": "个体工商户（不缴企业所得税）",
                "small_micro": "小型微利企业（5%）",
                "general": "一般企业（25%）",
            }.get(m3["entity_type"], "未知"),
            "surcharge_halved_l3": profile.surcharge_halved_l3,
        },
        "period": {
            "year": year, "quarter": quarter, "label": quarter_label(year, quarter),
            "start": start_date.strftime("%Y-%m-%d"),
            "end": (end_date - timedelta(days=1)).strftime("%Y-%m-%d"),
        },
        "module_1_basics": m1, "module_2_vat": m2, "module_3_income_tax": m3,
        "module_4_surcharge": m4, "module_5_month_close": m5, "module_6_expenses": m6,
        "module_7_cogs": m7, "module_8_reversal": m8, "module_9_statements": m9,
        # module-1b 两笔示例：当期真实赊销/收款，取不到为 null（前端显示提示不折算）
        "example_sale": examples["example_sale"],
        "example_receipt": examples["example_receipt"],
    }

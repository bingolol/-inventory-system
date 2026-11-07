"""税款缴款差异视图 API — 只读并列展示，不调平（票 #289 T3）"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from schemas.tax_payment_views import TaxPaymentDifferencesOut
from services.tax_payment_differences import payment_differences_view

router = APIRouter()


@router.get("/payment-differences", response_model=TaxPaymentDifferencesOut)
def get_payment_differences(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """申报、正式缴款与缴款登记三口径差异汇总（只展示不调平）

    每行输出 tax_type/period/declared_amount（declared_amount_for 口径）/paid_amount
    （tax_paid_amount 口径）/registered_amount（未转付款登记行合计）/difference/状态，
    以及各金额来源与日期（申报快照、逐笔缴款、登记行双日期）。缺申报快照时申报侧
    保持未知；不生成凭证、不退税、不抵减下期。
    """
    return payment_differences_view(db, account_id)

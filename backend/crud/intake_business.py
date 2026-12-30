"""按所属账本读取收件业务状态，不在查询层写业务。"""
from crud.intake import get_intake
from models import IntakeBusiness
from errors import BusinessError, ErrorCode
from schemas.intake_business import BusinessOut


def require_intake(db, account_id, intake_id):
    intake = get_intake(db, account_id, intake_id)
    if intake is None:
        raise BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={'intake_id': intake_id})
    return intake


def get_business(db, account_id, intake_id):
    require_intake(db, account_id, intake_id)
    return db.query(IntakeBusiness).filter(IntakeBusiness.intake_id == intake_id).first()


def business_out(db, account_id, row):
    """业务事实行的对外形状。

    缺失项里的「进项税是否已经抵扣」取决于账本身份与票种，事实行上没有这一列，
    在这里判定后随行带进输出模型；没有事实行时业务类型未定，按不可能抵扣算。
    """
    from services.intake_business import authorized_preview_stamp, input_tax_deductible

    intake = require_intake(db, account_id, row.intake_id)
    values = {name: getattr(row, name) for name in IntakeBusiness.__table__.columns.keys() if name != "preview_authority"}
    if row.preview_token and row.preview_authority != authorized_preview_stamp(db, account_id):
        values["preview_token"] = None
        if row.status == "previewed":
            values["status"] = "draft"
            values["preview"] = None
    return BusinessOut.model_validate(
        {**values, 'input_tax_deductible': input_tax_deductible(db, account_id, intake, row.facts or {})})


def read_business(db, account_id, intake_id):
    row = get_business(db, account_id, intake_id)
    if row is None:
        return BusinessOut(intake_id=intake_id, input_tax_deductible=False)
    return business_out(db, account_id, row)

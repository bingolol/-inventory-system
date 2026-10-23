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


def read_business(db, account_id, intake_id):
    row = get_business(db, account_id, intake_id)
    return BusinessOut.model_validate(row) if row else BusinessOut(intake_id=intake_id)

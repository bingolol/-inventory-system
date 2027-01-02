"""Shared actual repayment audit receipt, not a dispatch or write owner."""

import models
from commands.contract import AuditRecord
from errors import BusinessError, ErrorCode
from operation_result import EntityType


def repayment_lifecycle_audit(db, account_id, result, *, operation):
    identity=result["entity_id"]
    r=db.query(models.PersonalAdvanceRepayment).filter_by(account_id=account_id,id=identity).first()
    if r is None:raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"偿还原次审计来源不存在"})
    return (AuditRecord(operation,EntityType.PERSONAL_ADVANCE_REPAYMENT.value,identity,result["summary"]),)

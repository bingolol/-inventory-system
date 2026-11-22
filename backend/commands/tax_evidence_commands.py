"""历史税务证据命令：仅保存事实及审计日志。"""
from dataclasses import dataclass
from sqlalchemy.exc import IntegrityError
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
from errors import BusinessError, ErrorCode
from models_tax_evidence import HistoricalTaxEvidence
from schemas.tax_evidence import HistoricalTaxEvidenceInput, HistoricalTaxEvidenceOut


@dataclass
class RecordHistoricalTaxEvidence(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: HistoricalTaxEvidenceInput = None


@register(RecordHistoricalTaxEvidence)
class RecordHistoricalTaxEvidenceHandler(CommandHandler):
    """登记一条历史税务证据，只写证据表与审计日志。"""

    def handle(self, cmd, db):
        """校验来源与更正关系后保存证据，不触发任何会计或申报副作用。"""
        data = HistoricalTaxEvidenceInput.model_validate(cmd.data)
        if db.query(HistoricalTaxEvidence.id).filter_by(account_id=cmd.account_id, source_key=data.source_key).first():
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={'details': '该账本已有相同来源标识的历史税务证据，请先查询核对'})
        if data.supersedes_id is not None:
            prior = db.query(HistoricalTaxEvidence).filter_by(id=data.supersedes_id, account_id=cmd.account_id).first()
            if not prior:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={'details': '需要更正的历史证据不存在或不属于当前账本'})
            if db.query(HistoricalTaxEvidence.id).filter_by(supersedes_id=prior.id).first():
                raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={'details': '该历史证据已有更正记录，请在最新记录上继续更正'})
        row = HistoricalTaxEvidence(account_id=cmd.account_id, operator=cmd.operator, **data.model_dump())
        db.add(row)
        try:
            db.flush()
        except IntegrityError as exc:
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={'details': '相同来源或更正记录已存在，请先查询核对'}) from exc
        log_op(db, cmd.account_id, 'create', 'historical_tax_evidence', row.id, '记录历史税务证据；未过账、未改变申报状态', operator=cmd.operator)
        return HistoricalTaxEvidenceOut.model_validate(row).model_dump(mode='json')

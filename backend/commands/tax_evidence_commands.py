"""历史税务证据命令：仅保存事实及审计日志。"""
from dataclasses import dataclass
from sqlalchemy.exc import IntegrityError
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck, AuditRecord
from commands.impact_tax_evidence import HISTORICAL_TAX_EVIDENCE_IMPACT
from uow import begin_immediate
from errors import BusinessError, ErrorCode
from models_tax_evidence import HistoricalTaxEvidence
from schemas.tax_evidence import HistoricalTaxEvidenceInput, HistoricalTaxEvidenceOut


def _validated_evidence(cmd,db):
    data=HistoricalTaxEvidenceInput.model_validate(cmd.data)
    if db.query(HistoricalTaxEvidence.id).filter_by(account_id=cmd.account_id,source_key=data.source_key).first():
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={'details':'该账本已有相同来源标识；请先读原回执核对，不重新录。'})
    if data.supersedes_id is not None:
        prior=db.query(HistoricalTaxEvidence).filter_by(id=data.supersedes_id,account_id=cmd.account_id).first()
        if prior is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'原历史税务证据不存在或不属于当前账套。'})
        if db.query(HistoricalTaxEvidence.id).filter_by(supersedes_id=prior.id).first():
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={'details':'原历史证据已有更正，请先读最新记录。'})
    return data


def _evidence_audit(cmd,db,result):
    return [AuditRecord('create','historical_tax_evidence',result['id'],'登记历史税务证据，未过账/未改变申报状态',
                        business_source={'original_evidence_id':result.get('supersedes_id'),'source_key':result['source_key']})]


@dataclass
class RecordHistoricalTaxEvidence(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: HistoricalTaxEvidenceInput = None
    contract=CommandContract(validation=(ValidationCheck('actual_original_tax_evidence',_validated_evidence),),
                             audit=_evidence_audit,impact=HISTORICAL_TAX_EVIDENCE_IMPACT)


@register(RecordHistoricalTaxEvidence)
class RecordHistoricalTaxEvidenceHandler(CommandHandler):
    """登记一条历史税务证据，只写证据表与审计日志。"""

    def handle(self, cmd, db):
        """校验来源与更正关系后保存证据，不触发任何会计或申报副作用。"""
        begin_immediate(db)
        data=_validated_evidence(cmd,db)
        row = HistoricalTaxEvidence(account_id=cmd.account_id, operator=cmd.operator, **data.model_dump())
        db.add(row)
        try:
            db.flush()
        except IntegrityError as exc:
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={'details': '相同来源或更正记录已存在，请先查询核对'}) from exc
        return HistoricalTaxEvidenceOut.model_validate(row).model_dump(mode='json')

"""业务事实人工记录，只追加审计和更正当前人工观察，不改变账面。"""
from dataclasses import dataclass

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, ValidationCheck
from commands.impact_internal_evidence import BUSINESS_FACT_IMPACT, bind_actual_evidence_operator, fact_input
from events import emit
from schemas.business_fact import FactRecordInput
from services.business_facts import FACT_KINDS, SOURCE_TYPES, record_fact, fact_item


def _fact_validate(cmd, db):
    fact_input(cmd, db, cmd.account_id)


def _fact_audit(cmd, db, result):
    data, subject, value, basis = fact_input(cmd, db, cmd.account_id)
    detail = (f"{FACT_KINDS[data.fact_kind][0]}记录为「{value}」；"
              f"来源：{SOURCE_TYPES[data.source_type]}；依据：{basis}；"
              f"{'已确认' if data.confirmed else '未确认'}")
    import handlers  # noqa: F401  共用唯一日志监听者
    emit('business_fact.recorded', db=db, account_id=cmd.account_id,
         operator=cmd.operator, entity_id=subject.id, log_action='update', log_detail=detail)
    return ()


@dataclass
class RecordBusinessFact(Command):
    business_date_field = NO_BUSINESS_DATE  # 非账务人工事实，其核对日期不冒充会计日期
    data: FactRecordInput = None
    contract = CommandContract(validation=(ValidationCheck("actual_actor", bind_actual_evidence_operator),
                                           ValidationCheck("actual_owned_subject_and_evidence", _fact_validate)),
                               audit=_fact_audit, impact=BUSINESS_FACT_IMPACT)


@register(RecordBusinessFact)
class RecordBusinessFactHandler(CommandHandler):
    def handle(self, cmd, db):
        data = FactRecordInput.model_validate(cmd.data)
        row = record_fact(db, cmd.account_id, cmd.operator, subject_type=data.subject_type,
                          subject_id=data.subject_id, fact_kind=data.fact_kind, value=data.value,
                          source_type=data.source_type, source_detail=data.source_detail,
                          confirmed=data.confirmed)
        return {'ok': True, 'fact': fact_item(db, cmd.account_id, row, data.as_of)}

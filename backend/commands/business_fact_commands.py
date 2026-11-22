"""业务事实的人工记录命令；只写事实记录与操作日志，不改会计余额。"""
from dataclasses import dataclass

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from events import emit
from schemas.business_fact import FactRecordInput
from services.business_facts import FACT_KINDS, SOURCE_TYPES, record_fact, fact_item


@dataclass
class RecordBusinessFact(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: FactRecordInput = None


@register(RecordBusinessFact)
class RecordBusinessFactHandler(CommandHandler):
    def handle(self, cmd, db):
        data = FactRecordInput.model_validate(cmd.data)
        row = record_fact(db, cmd.account_id, cmd.operator, subject_type=data.subject_type,
                          subject_id=data.subject_id, fact_kind=data.fact_kind, value=data.value,
                          source_type=data.source_type, source_detail=data.source_detail,
                          confirmed=data.confirmed)
        detail = (f"{FACT_KINDS[data.fact_kind][0]}记录为「{data.value}」；"
                  f"来源：{SOURCE_TYPES[data.source_type]}；依据：{data.source_detail}；"
                  f"{'已确认' if data.confirmed else '未确认'}")
        emit('business_fact.recorded', db=db, account_id=cmd.account_id,
             operator=cmd.operator, entity_id=data.subject_id, log_action='update',
             log_detail=detail)
        return {'ok': True, 'fact': fact_item(db, cmd.account_id, row, data.as_of)}

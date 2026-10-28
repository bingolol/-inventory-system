"""业务事实的人工记录命令；只写事实记录与操作日志，不改会计余额。"""
from dataclasses import dataclass

from commands.base import Command, CommandHandler, register
from schemas.business_fact import FactRecordInput
from services.business_facts import record_fact, fact_item


@dataclass
class RecordBusinessFact(Command):
    data: FactRecordInput = None


@register(RecordBusinessFact)
class RecordBusinessFactHandler(CommandHandler):
    def handle(self, cmd, db):
        data = FactRecordInput.model_validate(cmd.data)
        row = record_fact(db, cmd.account_id, cmd.operator, subject_type=data.subject_type,
                          subject_id=data.subject_id, fact_kind=data.fact_kind, value=data.value,
                          source_type=data.source_type, source_detail=data.source_detail,
                          confirmed=data.confirmed)
        return {'ok': True, 'fact': fact_item(db, cmd.account_id, row, data.as_of)}

"""软件与助手共用的业务事实、预演及执行命令。"""
from dataclasses import field
from utils.dataclass_compat import dataclass
from datetime import datetime, timezone
import uuid
import logging
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
from crud.intake_business import get_business, require_intake
from errors import BusinessError, ErrorCode
from models import IntakeBusiness
from schemas.intake_business import BusinessFacts, assert_settlement_matches_kind
from services.intake_business import fingerprint
from commands.intake_business_execution import run_business


@dataclass(kw_only=True)
class SaveIntakeBusinessFacts(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    intake_id: int = 0
    expected_revision: int = 0
    changes: dict


@register(SaveIntakeBusinessFacts)
class SaveIntakeBusinessFactsHandler(CommandHandler):
    def handle(self, cmd, db):
        intake = require_intake(db, cmd.account_id, cmd.intake_id)
        if intake.status != 'pending':
            raise BusinessError(code=ErrorCode.INTAKE_BUSINESS_LOCKED, data={'intake_id': intake.id})
        row = get_business(db, cmd.account_id, cmd.intake_id)
        if (row.revision if row else 0) != cmd.expected_revision:
            raise BusinessError(code=ErrorCode.INTAKE_FACTS_STALE, data={'intake_id': intake.id})
        changes = BusinessFacts.model_validate(cmd.changes).model_dump(mode='json', exclude_unset=True)
        facts = {**(row.facts if row else {}), **changes}
        assert_settlement_matches_kind(facts)
        history = [*(row.history if row else []), {'revision': cmd.expected_revision + 1,
            'operator': cmd.operator, 'confirmed_at': datetime.now(timezone.utc).isoformat(), 'changes': changes}]
        if row is None:
            row = IntakeBusiness(intake_id=intake.id, revision=1, facts=facts, history=history, status='draft')
            try:
                with db.begin_nested():
                    db.add(row)
                    db.flush()
            except IntegrityError:
                raise BusinessError(code=ErrorCode.INTAKE_FACTS_STALE, data={'intake_id': intake.id})
        else:
            result = db.execute(update(IntakeBusiness).where(IntakeBusiness.id == row.id,
                IntakeBusiness.revision == cmd.expected_revision,
                IntakeBusiness.status.notin_(['executing', 'executed'])).values(revision=cmd.expected_revision + 1,
                facts=facts, history=history, status='draft', preview_token=None,
                preview_fingerprint=None, preview=None, last_error=None))
            if result.rowcount != 1:
                raise BusinessError(code=ErrorCode.INTAKE_FACTS_STALE, data={'intake_id': intake.id})
            db.refresh(row)
        db.flush()
        log_op(db, cmd.account_id, 'confirm_facts', 'invoice_intake', intake.id,
               '保存已确认业务事实，尚未执行入账', operator=cmd.operator)
        return row


@dataclass
class PreviewIntakeBusiness(Command):
    business_date_field = NO_BUSINESS_DATE  # 只读预检命令，无写入
    intake_id: int = 0


@register(PreviewIntakeBusiness)
class PreviewIntakeBusinessHandler(CommandHandler):
    def handle(self, cmd, db):
        intake = require_intake(db, cmd.account_id, cmd.intake_id)
        row = get_business(db, cmd.account_id, cmd.intake_id)
        if intake.status != 'pending' or (row and row.status in ('executing', 'executed')):
            raise BusinessError(code=ErrorCode.INTAKE_BUSINESS_LOCKED, data={'intake_id': intake.id})
        if row is None:
            raise BusinessError(code=ErrorCode.INTAKE_FACTS_INCOMPLETE, data={'fields': '尚未保存任何业务事实'})
        revision = row.revision
        token = uuid.uuid4().hex
        digest = fingerprint(db, cmd.account_id, intake, row)
        try:
            with db.begin_nested() as transaction:
                try:
                    preview = run_business(db, cmd.account_id, cmd.operator, intake, row.facts, preview=True)
                finally:
                    transaction.rollback()
        except BusinessError as error:
            return _retain_failure(db, row, revision, error, cmd)
        except Exception:
            logging.getLogger('inventory').exception('资料收件%s预演失败', intake.id)
            return _retain_failure(db, row, revision, BusinessError(code=ErrorCode.INTERNAL_ERROR), cmd)
        _persist_attempt(db, row, revision, ('draft', 'previewed', 'failed'), {
            'status': 'previewed', 'preview_token': token, 'preview_fingerprint': digest,
            'preview': preview, 'last_error': None,
        })
        log_op(db, cmd.account_id, 'preview', 'invoice_intake', intake.id,
               f'业务预演就绪，确认版本{row.revision}；尚未入账', operator=cmd.operator)
        return row


@dataclass
class ExecuteIntakeBusiness(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    intake_id: int = 0
    preview_token: str = ''


@register(ExecuteIntakeBusiness)
class ExecuteIntakeBusinessHandler(CommandHandler):
    def handle(self, cmd, db):
        intake = require_intake(db, cmd.account_id, cmd.intake_id)
        row = get_business(db, cmd.account_id, cmd.intake_id)
        if row and row.status == 'executed' and row.preview_token == cmd.preview_token:
            return row
        if (row is None or row.status != 'previewed' or row.preview_token != cmd.preview_token
                or row.preview_fingerprint != fingerprint(db, cmd.account_id, intake, row)):
            raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
        revision = row.revision
        claim = db.execute(update(IntakeBusiness).where(IntakeBusiness.id == row.id,
            IntakeBusiness.status == 'previewed', IntakeBusiness.preview_token == cmd.preview_token,
            IntakeBusiness.revision == row.revision).values(status='executing'))
        if claim.rowcount != 1:
            raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
        try:
            with db.begin_nested():
                result = run_business(db, cmd.account_id, cmd.operator, intake, row.facts)
                intake.status, intake.invoice_id = 'posted', result['invoice_id']
                row.status, row.result, row.last_error = 'executed', result, None
                db.flush()
        except BusinessError as error:
            return _retain_failure(db, row, revision, error, cmd)
        except Exception:
            logging.getLogger('inventory').exception('资料收件%s执行失败', intake.id)
            return _retain_failure(db, row, revision, BusinessError(code=ErrorCode.INTERNAL_ERROR), cmd)
        log_op(db, cmd.account_id, 'execute', 'invoice_intake', intake.id,
            '已按预演确认生成业务与凭证', operator=cmd.operator)
        return row


def _persist_attempt(db, row, revision, statuses, values):
    """过期的预演或失败尝试不能覆盖已执行结果或新一版事实。"""
    updated = db.execute(update(IntakeBusiness).where(IntakeBusiness.id == row.id,
        IntakeBusiness.revision == revision, IntakeBusiness.status.in_(statuses)).values(**values),
        execution_options={'synchronize_session': False})
    if updated.rowcount != 1:
        raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
    db.refresh(row)
    db.flush()


def _retain_failure(db, row, revision, error, cmd):
    statuses = ('executing',) if isinstance(cmd, ExecuteIntakeBusiness) else ('draft', 'previewed', 'failed')
    _persist_attempt(db, row, revision, statuses, {'status': 'failed', 'result': None,
        'last_error': error.to_dict()['error'], 'preview_token': None, 'preview_fingerprint': None})
    log_op(db, cmd.account_id, 'failed', 'invoice_intake', row.intake_id,
           f'业务处理失败（确认版本{row.revision}）：{error.code.value}；{error.message}', operator=cmd.operator)
    return row

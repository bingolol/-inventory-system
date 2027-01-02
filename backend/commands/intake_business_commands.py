"""软件与助手共用的业务事实、预演及执行命令。"""
from contextlib import contextmanager
from utils.dataclass_compat import dataclass
from datetime import datetime, timezone
import uuid
import logging
import sqlite3
from sqlalchemy.exc import IntegrityError, OperationalError
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.impact_intake_evidence import audited_intake, intake_evidence_contract
from crud.intake_business import get_business, require_intake
from enums import IntakeBusinessStatus
from errors import BusinessError, ErrorCode
from models import IntakeBusiness
from schemas.intake_business import BusinessFacts, assert_settlement_matches_kind
from services.intake_business import authorized_preview_stamp, fingerprint
from commands.intake_business_execution import run_business
from uow import begin_immediate, mark_rollback_only


@dataclass(kw_only=True)
class SaveIntakeBusinessFacts(Command):
    contract = intake_evidence_contract()
    write_lock_scope = staticmethod(lambda db: _facts_lock_context(db))
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    intake_id: int = 0
    expected_revision: int = 0
    changes: dict


@register(SaveIntakeBusinessFacts)
class SaveIntakeBusinessFactsHandler(CommandHandler):
    def handle(self, cmd, db):
        with _facts_lock_context(db):
            # 独立handler测试也不能在 WAL 旧快照下提升；正式dispatch在首把锁已复用该上下文。
            begin_immediate(db)
            return self._save(cmd, db)

    @staticmethod
    def _save(cmd, db):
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
            row = IntakeBusiness(intake_id=intake.id, revision=1, facts=facts, history=history, status=IntakeBusinessStatus.DRAFT)
            try:
                with db.begin_nested():
                    db.add(row)
                    db.flush()
            except IntegrityError:
                raise BusinessError(code=ErrorCode.INTAKE_FACTS_STALE, data={'intake_id': intake.id})
        else:
            # 真实BEGIN IMMEDIATE持有期间才读取版本与状态；写当前ORM事实而不隐藏Core副作用。
            if row.revision != cmd.expected_revision or row.status in (IntakeBusinessStatus.EXECUTING, IntakeBusinessStatus.EXECUTED):
                raise BusinessError(code=ErrorCode.INTAKE_FACTS_STALE, data={'intake_id': intake.id})
            row.revision, row.facts, row.history = cmd.expected_revision + 1, facts, history
            row.status, row.preview_token, row.preview_fingerprint = IntakeBusinessStatus.DRAFT, None, None
            row.preview_authority, row.preview, row.last_error = None, None, None
        db.flush()
        return audited_intake(row, "confirm_facts", intake.id, "保存已确认业务事实，尚未执行入账")


# 网页请求 10 秒即超时；不要让这条交互沿用全局 30 秒数据库锁等待。
_FACTS_BUSY_TIMEOUT_MS = 2000


def _set_busy_timeout(raw, milliseconds):
    """设置 SQLite 的 busy_timeout。

    PRAGMA 语句不接受绑定参数（sqlite3 只在 DML 上认 `?`），只能把数字拼进语句；
    入参经 int() 收敛并落在非负区间内，拼进去的永远是自己算出的整数。
    """
    value = int(milliseconds)
    if value < 0:
        # 调用方只有本模块两处常量与 sqlite 回读值，负值说明连接状态已坏，
        # 按数据完整性问题报，不落成 500。
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": f"busy_timeout 必须是非负整数毫秒，收到 {value}"})
    raw.execute('PRAGMA busy_timeout=' + str(value))


@contextmanager
def _bounded_facts_lock_wait(db):
    connection = db.connection()
    if connection.dialect.name != 'sqlite':
        yield
        return
    raw = connection.connection.dbapi_connection
    original_ms = int(raw.execute('PRAGMA busy_timeout').fetchone()[0])
    if original_ms <= _FACTS_BUSY_TIMEOUT_MS:
        yield
        return
    _set_busy_timeout(raw, _FACTS_BUSY_TIMEOUT_MS)
    try:
        yield
    finally:
        # 在 UoW 提交/回滚、归还连接之前，恢复这同一条物理连接。
        if not connection.invalidated:
            try:
                _set_busy_timeout(raw, original_ms)
            except sqlite3.Error as error:
                # 无法恢复的连接不能留给下一次请求。
                connection.invalidate()
                raise OperationalError('PRAGMA busy_timeout', None, error) from error


def _is_sqlite_lock(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    name = getattr(error, 'sqlite_errorname', '')
    if name:
        return name in ('SQLITE_BUSY', 'SQLITE_LOCKED') or name.startswith(
            ('SQLITE_BUSY_', 'SQLITE_LOCKED_'))
    # Python 3.10 的 sqlite3 异常不提供 sqlite_errorname。
    message = str(error)
    return message in ('database is locked', 'database table is locked') or message.startswith(
        'database table is locked: ')


@contextmanager
def _facts_lock_context(db):
    try:
        with _bounded_facts_lock_wait(db):
            yield
    except OperationalError as error:
        if not _is_sqlite_lock(error.orig):
            raise
        # 旧读快照必须回滚外层，不能盲重放或遗失之前的其它操作。
        busy = BusinessError(code=ErrorCode.INTAKE_FACTS_BUSY)
        mark_rollback_only(db, busy)
        raise busy from error


@dataclass
class PreviewIntakeBusiness(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 只读预检命令，无写入
    intake_id: int = 0


@register(PreviewIntakeBusiness)
class PreviewIntakeBusinessHandler(CommandHandler):
    def handle(self, cmd, db):
        intake = require_intake(db, cmd.account_id, cmd.intake_id)
        row = get_business(db, cmd.account_id, cmd.intake_id)
        if intake.status != 'pending' or (row and row.status in (IntakeBusinessStatus.EXECUTING, IntakeBusinessStatus.EXECUTED)):
            raise BusinessError(code=ErrorCode.INTAKE_BUSINESS_LOCKED, data={'intake_id': intake.id})
        if row is None:
            raise BusinessError(code=ErrorCode.INTAKE_FACTS_INCOMPLETE, data={'fields': '尚未保存任何业务事实'})
        revision = row.revision
        token = uuid.uuid4().hex
        digest = fingerprint(db, cmd.account_id, intake, row)
        try:
            with db.begin_nested() as transaction:
                try:
                    from commands.impact_runtime import validate_preview_impact_frames
                    preview = run_business(db, cmd.account_id, cmd.operator, intake, row.facts, preview=True)
                    validate_preview_impact_frames(db, transaction)
                finally:
                    transaction.rollback()
        except BusinessError as error:
            return _retain_failure(db, row, revision, error, cmd)
        except Exception:
            logging.getLogger('inventory').exception('资料收件%s预演失败', intake.id)
            return _retain_failure(db, row, revision, BusinessError(code=ErrorCode.INTERNAL_ERROR), cmd)
        _persist_attempt(db, row, revision, (IntakeBusinessStatus.DRAFT, IntakeBusinessStatus.PREVIEWED, IntakeBusinessStatus.FAILED), {
            'status': IntakeBusinessStatus.PREVIEWED, 'preview_token': token, 'preview_fingerprint': digest,
            'preview_authority': authorized_preview_stamp(db, cmd.account_id),
            'preview': preview, 'last_error': None,
        })
        return audited_intake(row, "preview", intake.id, f"业务预演就绪，确认版本{row.revision}；尚未入账")


@dataclass
class ExecuteIntakeBusiness(Command):
    contract = intake_evidence_contract()
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    intake_id: int = 0
    preview_token: str = ''


@register(ExecuteIntakeBusiness)
class ExecuteIntakeBusinessHandler(CommandHandler):
    def handle(self, cmd, db):
        intake = require_intake(db, cmd.account_id, cmd.intake_id)
        row = get_business(db, cmd.account_id, cmd.intake_id)
        if (row is None or not cmd.preview_token or row.preview_token != cmd.preview_token
                or row.preview_authority != authorized_preview_stamp(db, cmd.account_id)):
            raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
        if row.status == IntakeBusinessStatus.EXECUTED:
            return row
        if row.status != IntakeBusinessStatus.PREVIEWED or row.preview_fingerprint != fingerprint(db, cmd.account_id, intake, row):
            raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
        revision = row.revision
        row.status = IntakeBusinessStatus.EXECUTING
        db.flush()
        try:
            with db.begin_nested():
                result = run_business(db, cmd.account_id, cmd.operator, intake, row.facts)
                intake.status, intake.invoice_id = 'posted', result['invoice_id']
                row.status, row.result, row.last_error = IntakeBusinessStatus.EXECUTED, result, None
                db.flush()
        except BusinessError as error:
            return _retain_failure(db, row, revision, error, cmd)
        except Exception:
            logging.getLogger('inventory').exception('资料收件%s执行失败', intake.id)
            return _retain_failure(db, row, revision, BusinessError(code=ErrorCode.INTERNAL_ERROR), cmd)
        return audited_intake(row, "execute", intake.id, "已按预演确认生成业务与凭证")


def _persist_attempt(db, row, revision, statuses, values):
    """过期的预演或失败尝试不能覆盖已执行结果或新一版事实。"""
    db.refresh(row)
    if row.revision != revision or row.status not in statuses:
        raise BusinessError(code=ErrorCode.INTAKE_PREVIEW_STALE)
    for field, value in values.items():
        setattr(row, field, value)
    db.flush()


def _retain_failure(db, row, revision, error, cmd):
    statuses = (IntakeBusinessStatus.EXECUTING,) if isinstance(cmd, ExecuteIntakeBusiness) else (IntakeBusinessStatus.DRAFT, IntakeBusinessStatus.PREVIEWED, IntakeBusinessStatus.FAILED)
    _persist_attempt(db, row, revision, statuses, {'status': IntakeBusinessStatus.FAILED, 'result': None,
        'last_error': error.to_dict()['error'], 'preview_token': None, 'preview_fingerprint': None,
        'preview_authority': None})
    return audited_intake(row, "failed", row.intake_id,
        f"业务处理失败（确认版本{row.revision}）：{error.code.value}；{error.message}")

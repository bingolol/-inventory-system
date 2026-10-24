"""报表版本持久化命令，软件与助手共用。"""
from dataclasses import dataclass
from sqlalchemy.orm import Session

from commands.base import Command, CommandHandler, register
from events import emit
from errors import BusinessError, ErrorCode
from models_reporting import ReportVersion
from schemas.report_version import ReportVersionCreate
from services.report_versions import current_report, report_fingerprint, version_detail


@dataclass
class SaveReportVersion(Command):
    data: ReportVersionCreate = None


@register(SaveReportVersion)
class SaveReportVersionHandler(CommandHandler):
    def handle(self, cmd: SaveReportVersion, db: Session) -> dict:
        """只保存口径及快照，不写分录、不覆盖旧报送。"""
        data = ReportVersionCreate.model_validate(cmd.data)
        report = current_report(db, cmd.account_id, data.report_type, data.date.isoformat())
        if report_fingerprint(report) != data.expected_fingerprint:
            raise BusinessError(code=ErrorCode.REPORT_VERSION_STALE)
        version = ReportVersion(account_id=cmd.account_id, report_type=data.report_type,
            reference_date=data.date.isoformat(), period_start=report['period_start'], period_end=report['period_end'],
            basis_note=data.basis_note.strip(), snapshot=report, snapshot_sha256=report_fingerprint(report))
        db.add(version)
        db.flush()
        import handlers  # 确保独立助手进程也注册一次统一日志处理器
        emit('report_version.created', version=version, db=db, account_id=cmd.account_id, operator=cmd.operator)
        return version_detail(db, cmd.account_id, version.id)

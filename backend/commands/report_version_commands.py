"""报表版本持久化命令，软件与助手共用。"""
from dataclasses import dataclass
from sqlalchemy.orm import Session

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from events import emit
from errors import BusinessError, ErrorCode
from models_reporting import ReportVersion
from schemas.report_contract import SourceLinkInput
from schemas.report_version import ReportVersionCreate
from services.report_contract import add_source_links
from services.report_trace import build_version_source_chain, version_source_target_key
from services.report_versions import current_report, report_fingerprint, version_detail


@dataclass
class SaveReportVersion(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportVersionCreate = None


@register(SaveReportVersion)
class SaveReportVersionHandler(CommandHandler):
    def handle(self, cmd: SaveReportVersion, db: Session) -> dict:
        """保存口径与快照，并把该版所有可下钻行的来源链一次性落库；不写分录、不覆盖旧报送。"""
        data = ReportVersionCreate.model_validate(cmd.data)
        report = current_report(db, cmd.account_id, data.report_type, data.date.isoformat())
        if report_fingerprint(report) != data.expected_fingerprint:
            raise BusinessError(code=ErrorCode.REPORT_VERSION_STALE)
        version = ReportVersion(account_id=cmd.account_id, report_type=data.report_type,
            reference_date=data.date.isoformat(), period_start=report['period_start'], period_end=report['period_end'],
            basis_note=data.basis_note.strip(), snapshot=report, snapshot_sha256=report_fingerprint(report))
        db.add(version)
        db.flush()
        # 版本固化是来源链唯一的落库时机：浏览式下钻不写，避免浏览动作堆数据（#212）。
        chain = build_version_source_chain(db, cmd.account_id, report)
        for (statement, line_code), refs in chain.items():
            target_key = version_source_target_key(statement, line_code, version.id)
            add_source_links(db, cmd.account_id, 'report_line', target_key, [
                SourceLinkInput(role='amount', verification='system_query', **ref) for ref in refs
            ])
        import handlers  # noqa: F401  确保独立助手进程也注册一次统一日志处理器
        emit('report_version.created', version=version, db=db, account_id=cmd.account_id, operator=cmd.operator)
        return version_detail(db, cmd.account_id, version.id)

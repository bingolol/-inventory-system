"""#38 报表契约写命令：警告、基准、说明草稿、锚点绑定。"""
from dataclasses import dataclass

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from events import emit
from schemas.report_contract import (
    ReportAnchorBind, ReportBaselineCreate, ReportExplanationArchive,
    ReportExplanationConfirm, ReportExplanationCreate, ReportExplanationUpdateRequest,
    ReportWarningDecisionInput, ReportWarningImport,
)
from schemas.report_precheck import ReportPrecheckQuery
from services import report_contract, report_precheck


class _ContractHandler(CommandHandler):
    event_name = 'report_contract.changed'

    def _emit(self, db, account_id, operator, entity, action):
        import handlers  # noqa: F401 确保独立助手进程也注册日志处理器
        emit(self.event_name, db=db, account_id=account_id, operator=operator,
             entity_id=entity.get('id'), log_detail=action)


@dataclass
class ImportReportWarnings(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportWarningImport = None


@register(ImportReportWarnings)
class ImportReportWarningsHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.import_warnings(db, cmd.account_id, cmd.data, cmd.operator)
        self._emit(db, cmd.account_id, cmd.operator,
                   {'id': result['created'][0] if result['created'] else None},
                   f"导入报表警告：新建{len(result['created'])}，重复{len(result['duplicates'])}")
        return result


@dataclass
class DecideReportWarning(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportWarningDecisionInput = None


@register(DecideReportWarning)
class DecideReportWarningHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.decide_warning(db, cmd.account_id, cmd.data, cmd.operator)
        self._emit(db, cmd.account_id, cmd.operator, result['warning'],
                   f"报表警告决定：{cmd.data.decision}")
        return result


@dataclass
class CreateReportBaseline(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportBaselineCreate = None


@register(CreateReportBaseline)
class CreateReportBaselineHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.create_baseline(db, cmd.account_id, cmd.data, cmd.operator)
        self._emit(db, cmd.account_id, cmd.operator, result,
                   f"保存报表基准决定：{cmd.data.decision_type}")
        return result


@dataclass
class CreateReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationCreate = None


@register(CreateReportExplanation)
class CreateReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.create_explanation(db, cmd.account_id, cmd.data, cmd.operator)
        self._emit(db, cmd.account_id, cmd.operator, result, '保存说明草稿')
        return result


@dataclass
class UpdateReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationUpdateRequest = None


@register(UpdateReportExplanation)
class UpdateReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.update_explanation(
            db, cmd.account_id, cmd.data.explanation_id, cmd.data)
        self._emit(db, cmd.account_id, cmd.operator, result, '修改说明草稿')
        return result


@dataclass
class ConfirmReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationConfirm = None


@register(ConfirmReportExplanation)
class ConfirmReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.confirm_explanation(
            db, cmd.account_id, cmd.data.explanation_id, cmd.data.expected_revision)
        self._emit(db, cmd.account_id, cmd.operator, result, '确认说明草稿')
        return result


@dataclass
class ArchiveReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationArchive = None


@register(ArchiveReportExplanation)
class ArchiveReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.archive_explanation(
            db, cmd.account_id, cmd.data.explanation_id)
        self._emit(db, cmd.account_id, cmd.operator, result, '归档说明草稿')
        return result


@dataclass
class BindReportAnchor(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportAnchorBind = None


@register(BindReportAnchor)
class BindReportAnchorHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.bind_anchor(db, cmd.account_id, cmd.data.version_id)
        self._emit(db, cmd.account_id, cmd.operator, {'id': cmd.data.version_id},
                   f"绑定报表锚点：警告{result['bound_warnings']}，草稿{result['bound_explanations']}")
        return result


@dataclass
class RefreshReportPrecheck(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportPrecheckQuery = None


@register(RefreshReportPrecheck)
class RefreshReportPrecheckHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_precheck.refresh_precheck(
            db, cmd.account_id, version_id=cmd.data.version_id, anchor=cmd.data.anchor_key)
        self._emit(db, cmd.account_id, cmd.operator,
                   {'id': result['warning_ids'][0] if result['warning_ids'] else None},
                   f"刷新报表预检：新建{result['refresh']['created']}，更新{result['refresh']['updated']}")
        return result

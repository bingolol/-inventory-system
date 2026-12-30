"""#38 报表契约写命令：警告、基准、说明草稿、锚点绑定。"""
from dataclasses import dataclass

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, AuditRecord, ValidationCheck
from commands.impact_report_contract import REPORT_CONTRACT_IMPACT
from errors import BusinessError, ErrorCode
from schemas.report_contract import (
    ReportAnchorBind, ReportBaselineCreate, ReportExplanationArchive,
    ReportExplanationConfirm, ReportExplanationCreate, ReportExplanationUpdateRequest,
    ReportWarningDecisionInput, ReportWarningImport,
)
from schemas.report_precheck import ReportPrecheckQuery
from services import report_contract, report_precheck


def _validate_report_input(cmd, db):
    if cmd.data is None:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"缺少本次报告操作输入"})


def _audit(cmd, db, result):
    name=type(cmd).__name__
    if name=="ImportReportWarnings":
        created,duplicates=result["created"],result["duplicates"]
        if not created and not duplicates:return ()
        identity=created[0] if created else duplicates[0]["warning_id"]
        return (AuditRecord("create" if created else "update","report_warning",identity,
            f"导入报表警告：新建{len(created)}，重复{len(duplicates)}，拒绝{len(result['invalid'])}"),)
    if name=="DecideReportWarning":
        return (AuditRecord("update","report_warning",result["warning"]["id"],f"报表警告决定：{cmd.data.decision}"),)
    if name=="CreateReportBaseline":
        return (AuditRecord("create","report_baseline",result["id"],f"保存报表基准决定：{cmd.data.decision_type}"),)
    if name=="CreateReportExplanation":
        return (AuditRecord("create","report_explanation",result["id"],"保存说明草稿"),)
    if name=="UpdateReportExplanation":
        if result["revision"]==cmd.data.expected_revision:return ()
        return (AuditRecord("update","report_explanation",result["id"],"修改说明草稿"),)
    if name=="ConfirmReportExplanation":
        return (AuditRecord("update","report_explanation",result["id"],"确认说明草稿"),)
    if name=="ArchiveReportExplanation":
        if not result.get("changed"):return ()
        return (AuditRecord("update","report_explanation",result["id"],"归档说明草稿"),)
    if name=="BindReportAnchor":
        if not result["bound_warnings"] and not result["bound_explanations"]:return ()
        return (AuditRecord("update","report_version",result["version_id"],
            f"绑定报表锚点：警告{result['bound_warnings']}，草稿{result['bound_explanations']}"),)
    if name=="RefreshReportPrecheck":
        ids=result["warning_ids"];closed=result.get("closed_warning_ids",[])
        if not ids and not closed:return ()
        return (AuditRecord("update","report_warning",ids[0] if ids else min(closed),
            f"刷新报表预检：新建{result['refresh']['created']}，更新{result['refresh']['updated']}，关闭{result['refresh']['closed']}"),)
    raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,data={"details":"未经声明的报告操作审计"})


_REPORT_COMMAND_CONTRACT=CommandContract(
    impact=REPORT_CONTRACT_IMPACT,
    validation=(ValidationCheck("report_command_input",_validate_report_input),),
    audit=_audit,
)


class _ContractHandler(CommandHandler):
    """Every operation uses the actual declared audit, not an unwired event."""
    pass


@dataclass
class ImportReportWarnings(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportWarningImport = None
    contract = _REPORT_COMMAND_CONTRACT


@register(ImportReportWarnings)
class ImportReportWarningsHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.import_warnings(db, cmd.account_id, cmd.data, cmd.operator)
        return result


@dataclass
class DecideReportWarning(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportWarningDecisionInput = None
    contract = _REPORT_COMMAND_CONTRACT


@register(DecideReportWarning)
class DecideReportWarningHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.decide_warning(db, cmd.account_id, cmd.data, cmd.operator)
        return result


@dataclass
class CreateReportBaseline(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportBaselineCreate = None
    contract = _REPORT_COMMAND_CONTRACT


@register(CreateReportBaseline)
class CreateReportBaselineHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.create_baseline(db, cmd.account_id, cmd.data, cmd.operator)
        return result


@dataclass
class CreateReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationCreate = None
    contract = _REPORT_COMMAND_CONTRACT


@register(CreateReportExplanation)
class CreateReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.create_explanation(db, cmd.account_id, cmd.data, cmd.operator)
        return result


@dataclass
class UpdateReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationUpdateRequest = None
    contract = _REPORT_COMMAND_CONTRACT


@register(UpdateReportExplanation)
class UpdateReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.update_explanation(
            db, cmd.account_id, cmd.data.explanation_id, cmd.data)
        return result


@dataclass
class ConfirmReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationConfirm = None
    contract = _REPORT_COMMAND_CONTRACT


@register(ConfirmReportExplanation)
class ConfirmReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.confirm_explanation(
            db, cmd.account_id, cmd.data.explanation_id, cmd.data.expected_revision)
        return result


@dataclass
class ArchiveReportExplanation(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportExplanationArchive = None
    contract = _REPORT_COMMAND_CONTRACT


@register(ArchiveReportExplanation)
class ArchiveReportExplanationHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.archive_explanation(
            db, cmd.account_id, cmd.data.explanation_id)
        return result


@dataclass
class BindReportAnchor(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportAnchorBind = None
    contract = _REPORT_COMMAND_CONTRACT


@register(BindReportAnchor)
class BindReportAnchorHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_contract.bind_anchor(db, cmd.account_id, cmd.data.version_id)
        return result


@dataclass
class RefreshReportPrecheck(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: ReportPrecheckQuery = None
    contract = _REPORT_COMMAND_CONTRACT


@register(RefreshReportPrecheck)
class RefreshReportPrecheckHandler(_ContractHandler):
    def handle(self, cmd, db):
        result = report_precheck.refresh_precheck(
            db, cmd.account_id, version_id=cmd.data.version_id, anchor=cmd.data.anchor_key)
        return result

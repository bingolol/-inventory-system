"""Immutable report versions: software and assistant share one snapshot/source write."""
from dataclasses import dataclass
from sqlalchemy.orm import Session
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord,CommandContract,ValidationCheck
from commands.impact_report_evidence import REPORT_VERSION_IMPACT
from models_reporting import ReportVersion
from schemas.report_contract import SourceLinkInput
from schemas.report_version import ReportVersionCreate
from services.report_contract import add_source_links
from services.report_trace import build_version_source_chain, version_source_target_key
from services.report_versions import report_fingerprint, require_current_report_for_save, version_detail


def prepare_report_version(cmd,db):
    data=ReportVersionCreate.model_validate(cmd.data)
    report=require_current_report_for_save(db,cmd.account_id,data)
    return {'account_id':cmd.account_id,'report_type':data.report_type,'reference_date':data.date.isoformat(),
            'period_start':report['period_start'],'period_end':report['period_end'],'basis_note':data.basis_note.strip(),
            'snapshot':report,'snapshot_sha256':report_fingerprint(report),
            'chain':build_version_source_chain(db,cmd.account_id,report)}


def _validate_version(cmd,db):
    if getattr(cmd,'_report_version',None) is None:
        prepare_report_version(cmd,db)


def _version_audit(cmd,db,result):
    return (AuditRecord('create','report_version',result['id'],'保存报表版本及固定来源链，不覆盖旧报送',
        business_source={'snapshot_sha256':result['snapshot_sha256'],'period_start':result['period_start'],'period_end':result['period_end']}),)


@dataclass
class SaveReportVersion(Command):
    business_date_field=NO_BUSINESS_DATE  # immutable version, no journal/status posting
    data:ReportVersionCreate=None
    contract=CommandContract(validation=(ValidationCheck('current_report_fingerprint_and_actual_sources',_validate_version),),
        audit=_version_audit,impact=REPORT_VERSION_IMPACT)


@register(SaveReportVersion)
class SaveReportVersionHandler(CommandHandler):
    def handle(self,cmd:SaveReportVersion,db:Session)->dict:
        prepared=getattr(cmd,'_report_version',None) or prepare_report_version(cmd,db)
        version=ReportVersion(**{key:value for key,value in prepared.items() if key!='chain'})
        db.add(version);db.flush()
        for (statement,line_code),refs in prepared['chain'].items():
            target_key=version_source_target_key(statement,line_code,version.id)
            add_source_links(db,cmd.account_id,'report_line',target_key,[
                SourceLinkInput(role='amount',verification='system_query',**ref) for ref in refs])
        return version_detail(db,cmd.account_id,version.id)

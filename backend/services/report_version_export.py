"""固定报表版本的模板预检，内容变化时阻断导出。"""
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from services.report_versions import load_version, current_report
from services.report_identity import report_fingerprint
from services.report_template import preview_template


def prepare_version_export(db: Session, account_id: int, version_id: int, content: bytes, filename: str) -> tuple:
    """将模板预检绑定固定版本，不能把另一版相同金额的指纹混用。"""
    version = load_version(db, account_id, version_id)
    current = current_report(db, account_id, version.report_type, version.reference_date)
    if (report_fingerprint(version.snapshot) != version.snapshot_sha256
            or report_fingerprint(current) != version.snapshot_sha256):
        raise BusinessError(code=ErrorCode.REPORT_VERSION_STALE)
    report = {**version.snapshot, 'saved_version_id': version.id}
    from services.report_precheck import export_gate
    gate = export_gate(db, account_id, report)
    preview = preview_template(content, filename, report, gate)
    return version, report, {**preview, 'version_id': version.id}

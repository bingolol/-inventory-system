"""#378 — real immutable report evidence and normal month-close replay.

The registry harness supplies (fixture db, dispatch_checked(command, db),
close_period(db, month)). It binds a genuine test-admin login and uses the
application's guarded physical session for every command. No handler shortcut,
direct bookkeeping insert, fake confirmation, or manually closed period here.
The evidence operations have NO_BUSINESS_DATE: their stronger acceptance
criteria are distinct fixed versions, exact original bytes/digests, independent
external statuses, cross-book rejection, and a live export-gate check on every
retry. MonthEndClose actually creates and closes a real period itself.
"""
from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

import pytest

import database
import models
from commands.account_commands import CreateAccount
from commands.bank_commands import CreateBankAccount, CreateBankEntry
from commands.cash_commands import CreateExpense
from commands.month_end import MonthEndClose
from commands.report_contract_commands import ImportReportWarnings
from commands.report_evidence_commands import (
    AttachReportEvidence, DeclareReportSubmissionCommand, ExportSavedReport,
    RecordReportArchive,
)
from commands.report_version_commands import SaveReportVersion
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger
from instance_identity import get_runtime_identity
from ledger_authority import (
    bind_ledger_authority, bind_workspace_authority, ledger_authority_scope,
    require_authorized_ledger, workspace_authority_scope,
)
from models_finance import AccountMove, AccountPeriod, LedgerAccount
from models_reporting import ReportVersion
from schemas.bank import BankAccountCreate
from schemas.expense import ExpenseCreate
from schemas.report_contract import ReportWarningImport
from schemas.report_evidence import DeclareReportSubmission
from schemas.report_version import ReportVersionCreate
from services.accounting_periods import effective_close_moves, is_period_closed
from services.report_evidence import load_evidence
from services.report_identity import report_fingerprint
from services.report_version_export import prepare_version_export
from services.report_versions import current_report, version_detail
from test_support.auth import TEST_ADMIN_USERNAME, test_auth_headers as _test_auth_headers
from test_support.command_session import signed_in
from tests.fixtures.invoice_text_pdf import make_pdf
from tests.fixtures.report_xls_template import build_template
from workspace import get_test_run_id, get_workspace_root


ACCOUNT = 1
IDENTITY = {"account_id": ACCOUNT, "operator": TEST_ADMIN_USERNAME}
REPORT_DAY = date(2026, 9, 30)
MONTH = "2026-06"
D = Decimal


def _scope(db, account_id=ACCOUNT):
    assert get_test_run_id(), "仅使用拥有明确隔离身份的合成测试库"
    scope = require_authorized_ledger(db, account_id=account_id, write=False)
    ledger = get_existing_ledger(db, account_id)
    assert ledger is not None and ledger.id == scope.gl_ledger_id
    assert ledger.account_uid == scope.ledger_uid
    return ledger.id


def _snapshot(db):
    """Physical committed rows (including originals, balances, logs, links)."""
    assert not (db.new or db.dirty or db.deleted)
    db.rollback()
    return {
        name: tuple(tuple(r) for r in db.execute(
            table.select().order_by(*table.primary_key.columns)))
        for name, table in sorted(database.Base.metadata.tables.items())
    }


def _errors_unchanged(db, send, cmd, code):
    before = _snapshot(db)
    with pytest.raises(BusinessError) as exc:
        send(cmd, db)
    assert exc.value.code == code
    assert _snapshot(db) == before


def _expense(day, *, amount="123.45"):
    tag = uuid.uuid4().hex
    return CreateExpense(**IDENTITY, expense=ExpenseCreate(
        category="房租", functional_category="管理费用", amount=D(amount),
        expense_date=day, payment_method="company",
        description=f"合成报表原业务-{tag}", request_id=f"replay-report-{tag}"))


def _save_version(db, send, *, report_type="quarterly", day=REPORT_DAY,
                  basis_note="合成已核实账内原业务；固定当次完整报表及其真实来源"):
    report = current_report(db, ACCOUNT, report_type, day.isoformat())
    assert report["period_end"] == day.isoformat()
    result = send(SaveReportVersion(**IDENTITY, data=ReportVersionCreate(
        report_type=report_type, date=day, basis_note=basis_note,
        expected_fingerprint=report["prepared_fingerprint"])), db)
    row = db.get(ReportVersion, result["id"])
    assert row.account_id == ACCOUNT and row.period_end == day.isoformat()
    assert row.report_type == report_type
    assert row.snapshot_sha256 == report_fingerprint(row.snapshot) == result["snapshot_sha256"]
    assert row.snapshot == result["snapshot"]
    return row.id


def _prepare(db, send):
    _scope(db)
    # The established real export fixture uses exactly this nonzero accrued
    # expense: no unpaid tax/receipt fabricated as accepted by a tax authority.
    result = send(_expense(date(2026, 7, 1)), db)
    assert db.get(models.Expense, result["entity_id"]).amount_l1 == D("123.45")
    return _save_version(db, send)


def _other_account(db, send):
    tag = uuid.uuid4().hex[:12]
    # CreateAccount is workspace-admin scoped, not merely ledger scoped. The
    # shared dispatcher binds the selected ledger; here independently bind
    # the same real test credential to both authorities for the actual command.
    headers = _test_auth_headers(account_id=ACCOUNT, db=db, username=TEST_ADMIN_USERNAME)
    assert headers["Authorization"].startswith("Bearer ")
    token = headers["Authorization"].removeprefix("Bearer ")
    identity = get_runtime_identity()
    current = db.get(models.Account, ACCOUNT)
    workspace_proof = bind_workspace_authority(identity["instance_id"], token)
    ledger_proof = bind_ledger_authority(ACCOUNT, current.ledger_uid,
        identity["instance_id"], token, lifecycle_revision=current.lifecycle_revision)
    with workspace_authority_scope(workspace_proof), ledger_authority_scope(ledger_proof):
        other = send(CreateAccount(**IDENTITY, name=f"合成隔离账-{tag}",
            type="company", code=f"REPLAY-R-{tag}", taxpayer_type="small_scale",
            urban_tax_rate_tier="city", initial_effective_date=date(2020, 1, 1),
            employee_count=10, total_assets=D("1000000")), db)
    other_id = other.id
    assert other_id != ACCOUNT
    assert db.get(models.Account, other_id).ledger_uid != db.get(models.Account, ACCOUNT).ledger_uid
    return other_id


def _assert_foreign_version_rejected(db, send, original):
    other_id = _other_account(db, send)
    # A real administrator explicitly re-selects B. Merely changing account_id
    # in the command while remaining in A would test only the outer auth gate,
    # not the version's actual ownership. No forged header/token.
    with signed_in(db, other_id):
        _scope(db, other_id)
        _errors_unchanged(db, send, replace(original, account_id=other_id),
                          ErrorCode.REPORT_VERSION_NOT_FOUND)


def _evidence_identity(result):
    return result["evidence_id"] if "evidence_id" in result else result["id"]


def _new_evidence(db, send, cmd, *, kind, version_id, content=None):
    before = _snapshot(db)
    first = send(cmd, db)
    after = _snapshot(db)
    # No financial, original-version/source-link, declaration, review, claim,
    # or unrelated ledger change is allowed even on the first registration.
    assert {name for name in before if before[name] != after[name]} == {
        "report_evidence", "operation_logs"
    }
    assert len(after["report_evidence"]) == len(before["report_evidence"]) + 1
    assert len(after["operation_logs"]) == len(before["operation_logs"]) + 1
    identity = _evidence_identity(first)
    assert type(identity) is int and identity > 0
    evidence = load_evidence(db, ACCOUNT, version_id, identity)
    assert evidence.account_id == ACCOUNT and evidence.version_id == version_id
    assert evidence.kind == kind and first["version_id"] == version_id
    assert first["sha256"] == evidence.sha256 == hashlib.sha256(evidence.content).hexdigest()
    if content is not None:
        assert evidence.content == content
    audit = db.query(models.OperationLog).filter_by(account_id=ACCOUNT,
        entity_type="report_evidence", entity_id=identity, operation="create").one()
    assert audit.operator == TEST_ADMIN_USERNAME
    assert audit.business_source == {"version_id": version_id, "sha256": evidence.sha256}
    return first, after


def _repeat_evidence(db, send, original, first, after, *, replay=None):
    # Fresh dataclass command: never reuse server-populated _report_candidate
    # from the first dispatch. Same original inputs must resolve anew.
    retry = replace(original) if replay is None else replay
    second = send(retry, db)
    assert _evidence_identity(second) == _evidence_identity(first)
    assert second == first
    assert _snapshot(db) == after
    return second


def _save_again_and_attach(db, send, original, first, *, kind):
    # The same evidence applied to a distinctly saved version is a *different*
    # lawful attempt, not a dedupe by name/amount alone.
    other_version = _save_version(db, send)
    assert other_version != first["version_id"]
    if isinstance(original, DeclareReportSubmissionCommand):
        new = replace(original, data=original.data.model_copy(
            update={"version_id": other_version}))
    else:
        new = replace(original, version_id=other_version)
    result, after = _new_evidence(db, send, new, kind=kind, version_id=other_version,
        content=original.content if isinstance(original, AttachReportEvidence) else None)
    assert _evidence_identity(result) != _evidence_identity(first)
    _repeat_evidence(db, send, new, result, after)
    assert load_evidence(db, ACCOUNT, first["version_id"], _evidence_identity(first)).sha256 == first["sha256"]


def _assert_external_states(db, version_id, *, submitted="no_evidence",
                            archive="not_archived", exported="not_exported"):
    detail = version_detail(db, ACCOUNT, version_id)
    assert detail["submission_status"] == submitted
    assert detail["income_tax_submission_status"] == "no_evidence"
    assert detail["payment_status"] == "no_evidence"
    assert detail["confirmed_income_tax_paid"] is None
    assert detail["archive_status"] == archive
    assert detail["export_status"] == exported
    assert detail["receipt_events"] == []
    return detail


def attach_report_evidence(db, dispatch_checked, close_period):
    version_id = _prepare(db, dispatch_checked)
    pdf = make_pdf(["合成历史报表", "利润表", "金额单位：元",
                    "管理费用 14 123.45 123.45"])
    cmd = AttachReportEvidence(**IDENTITY, version_id=version_id,
        kind="historical_report", filename="合成原件.pdf", content=pdf)
    first, after = _new_evidence(db, dispatch_checked, cmd,
        kind=cmd.kind, version_id=version_id, content=pdf)
    assert first["revision"] == 0 and first["review"] is None
    # A rename of the exact bytes is not a new immutable original.
    _repeat_evidence(db, dispatch_checked, cmd, first, after,
        replay=replace(cmd, filename="合成原件另一个文件名.pdf"))
    detail = _assert_external_states(db, version_id, submitted="documents_only")
    assert [item["id"] for item in detail["evidence"]] == [first["id"]]
    _save_again_and_attach(db, dispatch_checked, cmd, first, kind=cmd.kind)
    _assert_foreign_version_rejected(db, dispatch_checked, cmd)


def declare_report_submission(db, dispatch_checked, close_period):
    version_id = _prepare(db, dispatch_checked)
    data = DeclareReportSubmission(version_id=version_id,
        submission_kind="financial_report", submitted_on=date(2026, 10, 23),
        note="合成用户声明已报送；没有取得受理或缴款回执")
    cmd = DeclareReportSubmissionCommand(**IDENTITY, data=data)
    first, after = _new_evidence(db, dispatch_checked, cmd, kind="user_declaration",
        version_id=version_id, content=data.model_dump_json().encode("utf-8"))
    assert first["declaration"] == data.model_dump(mode="json")
    _repeat_evidence(db, dispatch_checked, cmd, first, after,
        replay=replace(cmd, data=data.model_copy(deep=True)))
    detail = _assert_external_states(db, version_id, submitted="user_declared")
    assert [item["evidence_id"] for item in detail["declarations"]] == [first["id"]]
    _save_again_and_attach(db, dispatch_checked, cmd, first, kind="user_declaration")
    _assert_foreign_version_rejected(db, dispatch_checked, cmd)


def record_report_archive(db, dispatch_checked, close_period):
    version_id = _prepare(db, dispatch_checked)
    row = db.get(ReportVersion, version_id)
    # A genuine local, entirely synthetic archive original; never point to the
    # user's filesystem or claim actual tax-authority filing.
    original_bytes = json.dumps(row.snapshot, sort_keys=True, ensure_ascii=False).encode()
    with TemporaryDirectory(prefix="replay-report-archive-", dir=get_workspace_root()) as directory:
        path = Path(directory) / "合成固定版.json"
        path.write_bytes(original_bytes)
        assert path.read_bytes() == original_bytes
        cmd = RecordReportArchive(**IDENTITY, version_id=version_id,
            storage_location=str(path), archived_on=date(2026, 10, 25),
            verification_result="matched", note="合成用户逐项核对所保存固定版")
        first, after = _new_evidence(db, dispatch_checked, cmd,
            kind="archive_record", version_id=version_id)
        assert first["archive"]["storage_location"] == str(path)
        assert first["archive"]["verification_result"] == "matched"
        assert first["archive"]["archived_on"] == "2026-10-25"
        _repeat_evidence(db, dispatch_checked, cmd, first, after)
        detail = _assert_external_states(db, version_id, archive="archived")
        assert [item["evidence_id"] for item in detail["archive_records"]] == [first["id"]]
        _errors_unchanged(db, dispatch_checked, replace(cmd, archived_on=date(2026, 9, 29)),
                          ErrorCode.REPORT_EVIDENCE_INVALID)
        _save_again_and_attach(db, dispatch_checked, cmd, first, kind="archive_record")
        _assert_foreign_version_rejected(db, dispatch_checked, cmd)
        assert path.read_bytes() == original_bytes


def export_saved_report(db, dispatch_checked, close_period):
    import xlrd

    version_id = _prepare(db, dispatch_checked)
    template = build_template()
    # A legitimate missing prior-year source must block the same version,
    # even though its actual accounting amounts and template are valid.
    original_digest = db.get(ReportVersion, version_id).snapshot_sha256
    before = _snapshot(db)
    _, _, missing_prior = prepare_version_export(db, ACCOUNT, version_id, template, "合成模板.xls")
    assert missing_prior["ready"] is False and missing_prior["gate"]["ready"] is False
    assert missing_prior["gate"]["report_ready"] is True
    blockers = missing_prior["gate"]["blockers"]
    assert [(b["kind"], b["check_code"], b["row_code"], b["level"]) for b in blockers] == [
        ("live_check", "opening_balance_check", "BS-0", "pending"),
    ], blockers
    assert "2025-12-31" in blockers[0]["message"]
    assert _snapshot(db) == before
    _errors_unchanged(db, dispatch_checked, ExportSavedReport(**IDENTITY,
        version_id=version_id, template_content=template, template_filename="合成模板.xls",
        expected_fingerprint=missing_prior["fingerprint"]), ErrorCode.REPORT_NOT_READY)

    # Save the real prior-year report via the very same registered version
    # command used for the current quarter. Never forge a warning decision,
    # manufacture money, inject a snapshot, or disable the live export gate.
    prior_id = _save_version(db, dispatch_checked, report_type="annual", day=date(2025, 12, 31),
        basis_note="合成同一账套实际上一年度期末报表，供年初余额核对")
    assert prior_id != version_id
    prior = db.get(ReportVersion, prior_id)
    assert prior.snapshot["precheck"]["ready"] is True
    current_version = db.get(ReportVersion, version_id)
    assert current_version.snapshot_sha256 == original_digest == report_fingerprint(current_version.snapshot)

    _, _, preview = prepare_version_export(db, ACCOUNT, version_id, template, "合成模板.xls")
    assert preview["ready"] is True and preview["gate"]["ready"] is True, preview["gate"]
    assert preview["fingerprint"] != missing_prior["fingerprint"]
    cmd = ExportSavedReport(**IDENTITY, version_id=version_id,
        template_content=template, template_filename="合成模板.xls",
        expected_fingerprint=preview["fingerprint"])
    first, after = _new_evidence(db, dispatch_checked, cmd, kind="export_file",
        version_id=version_id)
    row = load_evidence(db, ACCOUNT, version_id, first["evidence_id"])
    assert row.content == first["content"]
    assert row.extraction["snapshot_sha256"] == db.get(ReportVersion, version_id).snapshot_sha256
    assert row.extraction["template_sha256"] == hashlib.sha256(template).hexdigest()
    original_bytes = bytes(row.content)
    # Nonzero independently known business values, not just equal artefact IDs.
    workbook = xlrd.open_workbook(file_contents=original_bytes)
    income = workbook.sheet_by_name("利润表")
    assert income.cell_value(8 + 14 - 1, 4) == 123.45
    assert income.cell_value(8 + 30 - 1, 4) == -123.45
    assert income.cell_value(8 + 30 - 1, 6) == -123.45
    _repeat_evidence(db, dispatch_checked, cmd, first, after)
    detail = _assert_external_states(db, version_id, exported="exported")
    assert [item["evidence_id"] for item in detail["export_files"]] == [first["evidence_id"]]
    other_version = _save_version(db, dispatch_checked)
    assert other_version != version_id
    _errors_unchanged(db, dispatch_checked, replace(cmd, version_id=other_version),
                      ErrorCode.REPORT_PREVIEW_STALE)
    _assert_foreign_version_rejected(db, dispatch_checked, cmd)
    # Same fixed report bytes and current financial amounts, but a genuine new
    # unresolved external warning changes the gate. The prior export must not
    # bypass either an old fingerprint or today's fresh blocked preview.
    imported = dispatch_checked(ImportReportWarnings(**IDENTITY, data=ReportWarningImport(
        source="external_tax_page", report_type="quarterly", period_start="2026-07-01",
        period_end="2026-09-30", version_id=version_id, items=[{
            "row_code": "IS-14", "column_code": "period_amount",
            "field_label": "管理费用", "current_value": "123.45",
            "expected_value": "122.45", "unit": "元", "category": "must_fix",
            "source_text": "合成外部核对差额1元，尚未解决",
        }])), db)
    assert len(imported["created"]) == 1
    _, _, blocked = prepare_version_export(db, ACCOUNT, version_id, template, "合成模板.xls")
    assert blocked["ready"] is False and blocked["gate"]["ready"] is False
    _errors_unchanged(db, dispatch_checked, replace(cmd), ErrorCode.REPORT_PREVIEW_STALE)
    _errors_unchanged(db, dispatch_checked, replace(cmd, expected_fingerprint=blocked["fingerprint"]),
                      ErrorCode.REPORT_NOT_READY)
    # A later actual accounting write invalidates the fixed snapshot itself.
    dispatch_checked(_expense(date(2026, 7, 10), amount="12.34"), db)
    _errors_unchanged(db, dispatch_checked, replace(cmd), ErrorCode.REPORT_VERSION_STALE)
    assert load_evidence(db, ACCOUNT, version_id, first["evidence_id"]).content == original_bytes


def month_end_close(db, dispatch_checked, close_period):
    ledger_id = _scope(db)
    other_id = _other_account(db, dispatch_checked)
    tag = uuid.uuid4().hex[:12]
    bank = dispatch_checked(CreateBankAccount(**IDENTITY, data=BankAccountCreate(
        bank_name="合成月结银行", account_number=f"REPLAY-CLOSE-{tag}", balance=D(0))), db)
    entry = dispatch_checked(CreateBankEntry(**IDENTITY, entry_type="interest_income",
        amount=100.0, transaction_date="2026-06-15", bank_account_id=bank.id,
        description="合成已到账利息，真实正式凭证来源"), db)
    source = db.get(models.BankTransaction, entry["entity_id"])
    assert source.account_id == ACCOUNT and source.amount_l1 == D("100.00")
    bank_move = db.query(AccountMove).filter_by(ledger_id=ledger_id,
        source_type="bank_entry", source_id=source.id, state="posted", is_reversal=False).one()
    assert sum(row.debit_l2 for row in bank_move.line_ids) == D("100.00")
    assert sum(row.credit_l2 for row in bank_move.line_ids) == D("100.00")
    assert not is_period_closed(db, ACCOUNT, date(2026, 6, 15))
    existing = db.query(AccountPeriod).filter_by(ledger_id=ledger_id, name=MONTH).one_or_none()
    # Some legitimate posting paths already open a period. They must not
    # cause us to manufacture a replacement row before the real close.
    existing_id = existing.id if existing else None
    if existing is not None:
        assert existing.state in {"open", "draft"}
    cmd = MonthEndClose(**IDENTITY, period=MONTH, force=False, require_confirm=False)
    first = dispatch_checked(cmd, db)  # actual registered parent and all children
    period_id = first["account_period_id"]
    assert type(period_id) is int and period_id > 0
    if existing_id is not None:
        assert period_id == existing_id
    assert first["status"] == "ok" and first["closed_state"]["closed"] is True
    assert first["period_close"]["status"] == "ok"
    period = db.get(AccountPeriod, period_id)
    assert (period.ledger_id, period.name, period.state) == (ledger_id, MONTH, "closed")
    assert (period.date_start, period.date_end) == (date(2026, 6, 1), date(2026, 6, 30))
    assert is_period_closed(db, ACCOUNT, date(2026, 6, 15))
    assert not is_period_closed(db, other_id, date(2026, 6, 15))
    (voucher,) = effective_close_moves(db, ledger_id, date(2026, 6, 1), date(2026, 7, 1))
    voucher_id = voucher.id
    assert voucher.account_period_id == period_id and voucher.date_l1 == date(2026, 6, 30)
    assert sum(row.debit_l2 for row in voucher.line_ids) == sum(row.credit_l2 for row in voucher.line_ids) > 0
    assert all(db.get(LedgerAccount, row.ledger_account_id).ledger_id == ledger_id for row in voucher.line_ids)
    logs = db.query(models.OperationLog).filter_by(account_id=ACCOUNT, entity_type="month_end",
        entity_id=ACCOUNT, operation="close").all()
    assert len(logs) == 1
    assert logs[0].operator == TEST_ADMIN_USERNAME
    assert logs[0].business_source["account_period_id"] == period_id
    assert logs[0].business_source["period"] == MONTH
    after = _snapshot(db)
    second = dispatch_checked(replace(cmd), db)
    assert second["status"] == "ok" and second["idempotent_replay"] is True
    assert second["account_period_id"] == period_id and second["closed_state"] == first["closed_state"]
    assert second["period_close"]["status"] == "skipped"
    assert second["depreciation_count"] == second["amortization_count"] == 0
    assert second["curr_vat"] is None and second["posted_income_tax"] is None
    assert second["tax_check"]["all_passed"] is None
    assert _snapshot(db) == after
    # New closed-month business still rejected: replay did not reopen or skip
    # the financial period guard. Explicit force with an incomplete real
    # original voucher set is not an ordinary replay.
    _errors_unchanged(db, dispatch_checked, _expense(date(2026, 6, 20)),
                      ErrorCode.PERIOD_CLOSED)
    _errors_unchanged(db, dispatch_checked, replace(cmd, force=True,
        reason="合成用户核对原结转", expected_period_id=period_id,
        expected_close_move_ids=[]), ErrorCode.VALIDATION_ERROR)
    assert [row.id for row in effective_close_moves(
        db, ledger_id, date(2026, 6, 1), date(2026, 7, 1))] == [voucher_id]


SCENARIOS = {
    "AttachReportEvidence": attach_report_evidence,
    "DeclareReportSubmissionCommand": declare_report_submission,
    "RecordReportArchive": record_report_archive,
    "ExportSavedReport": export_saved_report,
    "MonthEndClose": month_end_close,
}
# Audit entity types, not inferred result IDs. The MonthEndClose audit's entity
# is the actual account, and business_source/account_period_id plus real row
# prove the stable result. Its replay does not return an invented entity_id.
ENTITY_TYPES = {
    "AttachReportEvidence": "report_evidence",
    "DeclareReportSubmissionCommand": "report_evidence",
    "RecordReportArchive": "report_evidence",
    "ExportSavedReport": "report_evidence",
    "MonthEndClose": "month_end",
}

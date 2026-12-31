"""#32-B 外部状态链：六态独立、已入账由凭证推导、归档证据不改申报状态。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

from commands.base import dispatch
from commands.report_evidence_commands import DeclareReportSubmissionCommand, RecordReportArchive
from models import Payment
from models_finance import AccountMove, IncomeTaxDeclaration, Ledger, VATDeclaration
from models_reporting import ReportEvidence, ReportVersion
from schemas.report_evidence import DeclareReportSubmission
from services.report_evidence import evidence_summary
from tests.factories import ensure_default_account

PERIOD_START, PERIOD_END = '2026-07-01', '2026-09-30'


db = command_fixtures.signed_db


@pytest.fixture
def version(db):
    ensure_default_account(db, account_id=1)
    from services.report_identity import report_fingerprint
    snapshot = {"taxpayer_name": "虚构主体", "taxpayer_id": None, "period_end": PERIOD_END}
    row = ReportVersion(account_id=1, report_type='quarterly', reference_date=PERIOD_END,
        period_start=PERIOD_START, period_end=PERIOD_END, basis_note='T6 六态测试',
        snapshot=snapshot, snapshot_sha256=report_fingerprint(snapshot))
    db.add(row)
    db.flush()
    return row


def _evidence(db, version, kind, payload, sha, filename='虚构资料.json'):
    row = ReportEvidence(account_id=1, version_id=version.id, kind=kind, filename=filename,
        content=b'{}', sha256=sha, extraction=payload)
    db.add(row)
    db.flush()
    return row


def _summary(db, version):
    return evidence_summary(db, 1, version.id, {})


def _declare(db, version):
    dispatch(DeclareReportSubmissionCommand(account_id=1, operator='user',
        data=DeclareReportSubmission(version_id=version.id, submission_kind='financial_report',
            submitted_on=date(2026, 10, 23), note='用户表示已报送，尚无回执')), db)


def _move(db, name, source_type, source_id=None, reverse_of=None, move_date=date(2026, 9, 30),
          state='posted'):
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type='manual',
        date_l1=move_date, state=state, source_type=source_type, source_id=source_id,
        amount_total_l2=Decimal('100.00'), is_reversal=reverse_of is not None,
        reversed_entry_id=reverse_of)
    db.add(move)
    db.flush()
    return move


def _vat_due(db, amount=Decimal('100.00')):
    db.add(VATDeclaration(account_id=1, period='2026-Q3', taxpayer_type='small_scale',
        vat_payable_l1=amount, period_start=date(2026, 7, 1), period_end=date(2026, 9, 30), verification_status='pending'))
    db.flush()


def test_exported_and_declared_are_separate_and_a14_stays_unconfirmed(db, version):
    _evidence(db, version, 'export_file', {'extraction_status': 'verified_export'},
        'a' * 64, filename='财务报表_版本1.xls')
    _declare(db, version)
    summary = _summary(db, version)
    assert summary['export_status'] == 'exported'
    assert summary['submission_status'] == 'user_declared'
    assert summary['external_status_text'] == '资料已收到 / 外部状态待确认'
    states = {item['key']: item['state'] for item in summary['status_chain']}
    assert states == {'exported': 'exported', 'submitted': 'declared', 'receipt': 'none',
        'paid': 'none', 'posted': 'not_applicable', 'archived': 'not_archived'}
    assert summary['receipt_events'] == []
    assert summary['declarations'][0]['submitted_on'] == '2026-10-23'


def test_export_alone_never_becomes_submission_or_receipt(db, version):
    _evidence(db, version, 'export_file', {'extraction_status': 'verified_export'}, 'b' * 64)
    summary = _summary(db, version)
    assert summary['submission_status'] == 'no_evidence'
    assert summary['external_status_text'] == '文件已导出，尚未记录报送；导出不等于申报或受理'
    states = {item['key']: item['state'] for item in summary['status_chain']}
    assert states['submitted'] == 'none' and states['receipt'] == 'none'


def test_posted_uses_unreversed_tax_moves_and_payment_only_for_tax(db, version):
    _vat_due(db)
    assert _summary(db, version)['posted_status'] == 'pending'

    payment = Payment(account_id=1, payment_type='tax', settled_entity_type='tax_payable',
        settled_entity_id=0, amount_l1=Decimal('100.00'), payment_date_l1=datetime(2026, 9, 30),
        tax_type='income_tax', tax_period='2026-Q3', payment_method='company', withholding_tax_amount_l1=0)
    db.add(payment)
    db.flush()
    tax_move = _move(db, '记-缴税-01', 'payment', payment.id)
    summary = _summary(db, version)
    assert summary['posted_status'] == 'posted'
    assert summary['posted_moves'][0]['name'] == '记-缴税-01'
    assert summary['posted_moves'][0]['source_label'] == '税款缴款'
    assert {item['key']: item['state'] for item in summary['status_chain']}['posted'] == 'posted'

    _move(db, '冲红-记-缴税-01', 'payment', payment.id, reverse_of=tax_move.id)
    after = _summary(db, version)
    assert after['posted_status'] == 'pending'
    # 冲红后 posted_moves 必然为空，`'记-缴税-01' not in [...]` 因此恒真。
    # 改钉真正要证明的：冲红凭证被识别为冲红、且原凭证不再计入已入账
    assert after['posted_moves'] == [], after['posted_moves']
    assert after['tax_due'], "冲红后税款仍未缴，tax_due 不应为空"


def _draft_tax_move(db):
    """草稿状态的所得税凭证：没过账，不该算已入账。"""
    _move(db, '记-草稿所得税', 'tax_income', 99, state='draft')


def _non_tax_payment_move(db):
    """非税付款凭证：付款类来源不是应缴税款，不该算已入账。"""
    expense = Payment(account_id=1, payment_type='expense', settled_entity_type='expense',
        settled_entity_id=0, amount_l1=Decimal('50.00'), payment_date_l1=datetime(2026, 9, 30), payment_method='company', withholding_tax_amount_l1=0)
    db.add(expense)
    db.flush()
    _move(db, '记-费用付款', 'payment', expense.id)


@pytest.mark.parametrize("setup, label", [
    pytest.param(_draft_tax_move, "草稿凭证没过账", id="draft_tax_move"),
    pytest.param(_non_tax_payment_move, "非税付款不是已入账证据",
                 id="non_tax_payment"),
])
def test_move_that_is_not_evidence_keeps_pending(db, version, setup, label):
    """两类不该算作已入账的凭证 → 仍 pending 且 posted_moves 为空。

    草稿档排除「未过账状态」，非税付款档排除「付款来源非税款」，
    两个排除分支各自保留，只有构造数据不同。
    """
    _vat_due(db)
    setup(db)
    summary = _summary(db, version)
    assert summary['posted_status'] == 'pending', label
    assert summary['posted_moves'] == [], label


def test_no_tax_due_and_no_move_is_not_applicable(db, version):
    summary = _summary(db, version)
    assert summary['posted_status'] == 'not_applicable'
    assert summary['tax_due'] == []
    assert '不适用' in summary['posting_note']
    assert '不手工置位' in summary['posting_note']


def test_archive_record_drives_archived_state_without_touching_submission(db, version):
    first = dispatch(RecordReportArchive(account_id=1, operator='user', version_id=version.id,
        storage_location='本地归档盘/2026/财务报表', archived_on=date(2026, 10, 25),
        verification_result='matched', note='与版本文件逐页核对'), db)
    summary = _summary(db, version)
    assert summary['archive_status'] == 'archived'
    assert summary['submission_status'] == 'no_evidence'
    assert summary['archive_records'][0]['storage_location'] == '本地归档盘/2026/财务报表'
    assert summary['archive_records'][0]['archived_on'] == '2026-10-25'
    states = {item['key']: item['state'] for item in summary['status_chain']}
    assert states['archived'] == 'archived' and states['submitted'] == 'none'

    repeated = dispatch(RecordReportArchive(account_id=1, operator='user', version_id=version.id,
        storage_location='本地归档盘/2026/财务报表', archived_on=date(2026, 10, 25),
        verification_result='matched', note='与版本文件逐页核对'), db)
    assert repeated['id'] == first['id']

    dispatch(RecordReportArchive(account_id=1, operator='user', version_id=version.id,
        storage_location='另一归档位置', archived_on=date(2026, 10, 26),
        verification_result='mismatch', note='发现缺页'), db)
    assert _summary(db, version)['archive_status'] == 'archived_with_difference'


def test_archive_date_cannot_precede_period_end(db, version):
    from errors import BusinessError
    with pytest.raises(BusinessError) as error:
        dispatch(RecordReportArchive(account_id=1, operator='user', version_id=version.id,
            storage_location='本地归档盘', archived_on=date(2026, 9, 29),
            verification_result='matched'), db)
    assert error.value.code.value == 'REPORT_EVIDENCE_INVALID'
    assert '归档日期' in error.value.data['reason']


def test_tax_payment_after_period_end_is_attributed_by_tax_period(db, version):
    _vat_due(db)
    payment = Payment(account_id=1, payment_type='tax', settled_entity_type='tax_payable',
        settled_entity_id=0, amount_l1=Decimal('100.00'), payment_date_l1=datetime(2026, 10, 15),
        tax_type='vat', tax_period='2026-Q3', payment_method='company', withholding_tax_amount_l1=0)
    db.add(payment)
    db.flush()
    _move(db, '记-10月缴税', 'payment', payment.id, move_date=date(2026, 10, 15))
    summary = _summary(db, version)
    assert summary['posted_status'] == 'posted'
    assert summary['posted_moves'][0]['period'] == '2026-Q3'
    assert summary['posted_moves'][0]['tax_type'] == 'vat'


def test_snapshot_tax_payable_without_voucher_is_pending(db, version):
    version.snapshot = {**version.snapshot, 'balance_sheet': [
        {'line_no': 36, 'name': '应交税费', 'end_amount': '88.00', 'start_amount': '0.00'}]}
    db.flush()
    summary = _summary(db, version)
    assert summary['posted_status'] == 'pending'
    assert summary['tax_due'][0]['source'] == 'balance_sheet_tax_payable'
    assert summary['tax_due'][0]['amount'] == '88.00'


def test_income_tax_declaration_due_makes_posting_pending(db, version):
    db.add(IncomeTaxDeclaration(account_id=1, period='2026-Q3', period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30), income_type='company', tax_supplement_l1=Decimal('375.42')))
    db.flush()
    summary = _summary(db, version)
    assert summary['posted_status'] == 'pending'
    assert summary['tax_due'][0]['tax_type'] == 'income_tax'
    assert summary['tax_due'][0]['amount'] == '375.42'


def test_tax_period_range_tolerates_malformed_period():
    """畸形属期按未知属期返回 None，不得抛 BusinessError 打挂只读证据接口。

    这是私有函数直测（函数名带下划线）：重命名或搬家即红，属代码搬家型。
    接缝级保护在下面 test_summary_survives_malformed_tax_period——走公开入口
    evidence_summary，畸形属期同样不能打挂只读接口。
    """
    from services.report_evidence import _tax_period_range

    assert _tax_period_range(None) is None
    assert _tax_period_range('') is None
    assert _tax_period_range('2026/01') is None
    assert _tax_period_range('2026-Q9') is None
    start, end = _tax_period_range('2026-06')
    assert (str(start), str(end)) == ('2026-06-01', '2026-06-30')
    start, end = _tax_period_range('2026-Q2')
    assert (str(start), str(end)) == ('2026-04-01', '2026-06-30')

def test_summary_survives_malformed_tax_period(db, version):
    """接缝级：畸形属期经公开入口也不得抛异常（不只私有函数内部）。

    `_tax_period_range` 是私有 helper，改名/搬家即红；
    这条走 `evidence_summary` 这个公开入口，钉的是「只读接口不被打挂」这个业务事实。
    """
    # 造一条属期畸形的税种申报：只读证据接口必须容忍，不得抛
    db.add(VATDeclaration(account_id=1, period='2026/13', taxpayer_type='small_scale',
        vat_payable_l1=Decimal('100.00'),
        period_start=date(2026, 7, 1), period_end=date(2026, 9, 30),
        verification_status='pending'))
    db.flush()

    summary = _summary(db, version)
    assert 'tax_due' in summary
    assert isinstance(summary['tax_due'], list)

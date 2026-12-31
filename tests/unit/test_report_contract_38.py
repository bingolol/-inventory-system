"""#38 报表解释与警告共享契约测试。"""
from datetime import date
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
from errors import BusinessError, ErrorCode
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_knowledge import KnowledgeRule, KnowledgeRuleLink, KnowledgeRuleSource
from models_reporting import (
    ReportBaselineDecision, ReportExplanationDraft, ReportVersion, ReportWarning,
)
from models_todos import TodoDecision
from schemas.report_contract import (
    ReportBaselineCreate, ReportExplanationCreate,
    ReportExplanationUpdateRequest, ReportWarningDecisionInput, ReportWarningImport,
    ReportWarningItem, SourceLinkInput,
)
from services import report_contract
from services.report_identity import report_fingerprint
from services.report_trace import build_number_trace
from services.report_versions import current_report
from tests.factories import ensure_default_account
from utils.price import WAN_YUAN_QUANT


ANCHOR = 'monthly:2026-09-01:2026-09-30'


db = command_fixtures.signed_db


def _account_id(db, ledger):
    return db.query(models.Account).filter_by(code=ledger.code).one().id


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == 'test').one()


def _la(db, code):
    return db.query(LedgerAccount).join(Ledger, LedgerAccount.ledger_id == Ledger.id).filter(
        Ledger.code == 'test', LedgerAccount.code == code,
    ).one()


def _move(db, lines, move_date=date(2026, 9, 10), name='测试凭证'):
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type='manual',
                       date_l1=move_date, state='posted')
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, code).id,
                               debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _seed_report(db):
    _move(db, [('1122', Decimal('10000'), Decimal('0')),
               ('6001', Decimal('0'), Decimal('10000'))], name='收入')
    _move(db, [('1405', Decimal('5000'), Decimal('0')),
               ('2202', Decimal('0'), Decimal('5000'))], name='采购')
    _move(db, [('6401', Decimal('3000'), Decimal('0')),
               ('1405', Decimal('0'), Decimal('3000'))], name='成本')
    _move(db, [('6601', Decimal('200'), Decimal('0')),
               ('2241', Decimal('0'), Decimal('200'))], name='其他应付款')
    _move(db, [('6403', Decimal('50'), Decimal('0')),
               ('222110', Decimal('0'), Decimal('50'))], name='附加税')
    _move(db, [('6801', Decimal('100'), Decimal('0')),
               ('222105', Decimal('0'), Decimal('100'))], name='所得税')
    db.flush()
    return current_report(db, 1, 'monthly', '2026-09-30')


def _version(db, report):
    version = ReportVersion(
        account_id=1, report_type='monthly', reference_date='2026-09-30',
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note='契约测试', snapshot=report, snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()
    return version


def _version_at(db, report, period_start, period_end):
    """按指定属期构造已保存版本，用于历史规则版本解析。"""
    snapshot = dict(report)
    snapshot['period_start'] = period_start
    snapshot['period_end'] = period_end
    version = ReportVersion(
        account_id=1, report_type='monthly', reference_date=period_end,
        period_start=period_start, period_end=period_end,
        basis_note='历史规则版本测试', snapshot=snapshot,
        snapshot_sha256=report_fingerprint(snapshot),
    )
    db.add(version)
    db.flush()
    return version


def _rule(db, rule_id, title, links, *, version=1, effective_from='2020-01-01',
          effective_to=None, status='active', source_title='测试依据'):
    """插入一条带主来源和目标的规则版本，正文不进入下钻结果。"""
    rule = KnowledgeRule(
        rule_id=rule_id, version=version,
        domain='tax' if rule_id.startswith('TAX-') else 'accounting',
        scope='global', title=title, body='测试正文不应出现在下钻结果中。',
        conditions={}, effective_from=effective_from, effective_to=effective_to,
        status=status, verification_status='verified', verification_note='',
        examples=[], common_errors=[],
    )
    db.add(rule)
    db.flush()
    db.add(KnowledgeRuleSource(
        rule_version_id=rule.id, source_type='regulation', title=source_title,
        document_no='测试文号', url='https://example.invalid/rule',
        publish_date='2020-01-01', review_date='2026-10-01', excerpt='测试条款',
        is_primary=True,
    ))
    for target_type, target_key in links:
        db.add(KnowledgeRuleLink(rule_version_id=rule.id, target_type=target_type,
                                 target_key=target_key))
    db.flush()
    return rule


def _import(db, item=None, version_id=None, source_text='外部提示'):
    data = ReportWarningImport(
        source='external_tax_page', report_type='monthly',
        period_start='2026-09-01', period_end='2026-09-30',
        version_id=version_id,
        items=[item or ReportWarningItem(
            row_code='BS-36', column_code='end_amount', field_label='应交税费',
            current_value='150.00', expected_value='150.00', unit='元',
            source_text=source_text, category='must_fix',
        )],
    )
    return report_contract.import_warnings(db, 1, data, 'test')


class TestAmountNormalization:
    def test_normalized_values_and_fingerprint(self):
        assert report_contract.normalize_amount('1,000.00', '元') == Decimal('1000.00')
        assert report_contract.normalize_amount('1', '元') == Decimal('1.00')
        assert report_contract.normalize_amount('1.0', '万元') == Decimal('1.0000')
        assert report_contract.UNIT_QUANT['万元'] is WAN_YUAN_QUANT
        assert report_contract.normalize_amount(None, '元') is None
        assert report_contract.normalize_amount('', '元') is None

        def fp(current, unit='元'):
            return report_contract.warning_fingerprint(
                1, ANCHOR, 'monthly', 'BS-36', 'end_amount', 'external_tax_page',
                current, current, unit,
            )
        assert fp('1') == fp('1.0') == fp('1.00')
        assert fp('1000.00') == fp('1,000.00')
        assert fp('1', '元') != fp('1', '万元')
        assert fp(None) != fp('0')

    @pytest.mark.parametrize('value', ['nan', 'NaN', 'snan', 'inf', '-Infinity'])
    def test_non_finite_amount_rejected(self, value):
        with pytest.raises(BusinessError) as failure:
            report_contract.normalize_amount(value, '元')
        assert failure.value.code is ErrorCode.REPORT_CONTRACT_INVALID


class TestWarningContract:
    def test_import_dedup_updates_seen_count(self, db, ledger):
        first = _import(db, source_text='第一次')
        assert len(first['created']) == 1
        assert first['duplicates'] == []

        second = _import(db, item=ReportWarningItem(
            row_code='BS-36', column_code='end_amount', field_label='应交税费',
            current_value='150.0', expected_value='150.00', unit='元',
            source_text='第二次', category='pending_confirm',
        ))
        assert second['created'] == []
        assert len(second['duplicates']) == 1
        row = db.query(ReportWarning).one()
        assert row.seen_count == 2
        assert row.source_text == '第二次'
        assert row.category == 'must_fix'  # 重复导入不覆盖已有分类

    def test_decision_writes_todo_decision_and_status(self, db, ledger):
        warning_id = _import(db)['created'][0]
        warning = db.query(ReportWarning).filter_by(id=warning_id).one()
        data = ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0, expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='verify', reason='需要用户确认外部页面口径',
        )
        result = report_contract.decide_warning(db, 1, data, 'test')
        assert result['decision_revision'] == 1
        assert warning.status == 'decided'
        decision = db.query(TodoDecision).filter_by(
            account_id=_account_id(db, ledger), task_key=f'report-warning:{warning_id}').one()
        assert decision.payload['decision'] == 'verify'

        with pytest.raises(BusinessError) as stale:
            report_contract.decide_warning(db, 1, data, 'test')
        assert stale.value.code == ErrorCode.TODO_STALE

    def test_other_account_cannot_decide(self, db, ledger):
        warning_id = _import(db)['created'][0]
        warning = db.query(ReportWarning).filter_by(id=warning_id).one()
        db.add(models.Account(id=2, name='另一个账本', code='other',
                              type='company', taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city'))
        db.flush()
        data = ReportWarningDecisionInput(
            warning_id=warning_id, expected_revision=0, expected_fingerprint=report_contract.warning_decision_fingerprint(warning),
            decision='verify', reason='测试跨账本',
        )
        with pytest.raises(BusinessError) as failure:
            report_contract.decide_warning(db, 2, data, 'test')
        assert failure.value.code == ErrorCode.REPORT_WARNING_NOT_FOUND

    def test_trace_warnings_share_period_anchor_across_versions(self, db, ledger):
        report = _seed_report(db)
        version1 = _version(db, report)
        version2 = _version(db, report)

        def item(current, source_text):
            return ReportWarningItem(
                row_code='BS-36', column_code='end_amount', field_label='应交税费',
                current_value=current, expected_value=current, unit='元',
                source_text=source_text, category='must_fix',
            )

        warning1 = _import(db, item=item('150.00', 'v1'), version_id=version1.id)['created'][0]
        warning2 = _import(db, item=item('160.00', 'v2'), version_id=version2.id)['created'][0]
        warning0 = _import(db, item=item('170.00', 'unsaved'))['created'][0]

        trace1 = build_number_trace(db, 1, statement='balance_sheet', line='BS-36',
                                    version_id=version1.id)
        trace2 = build_number_trace(db, 1, statement='balance_sheet', line='BS-36',
                                    version_id=version2.id)
        trace0 = build_number_trace(db, 1, statement='balance_sheet', line='BS-36', anchor=ANCHOR)
        expected = [warning1, warning2, warning0]
        assert [row['id'] for row in trace1['warnings']] == expected
        assert [row['id'] for row in trace2['warnings']] == expected
        assert [row['id'] for row in trace0['warnings']] == expected

    def test_warning_source_links_persisted(self, db, ledger):
        item = ReportWarningItem(
            row_code='BS-36', column_code='end_amount', field_label='应交税费',
            current_value='0', expected_value='0', unit='元',
            source_links=[SourceLinkInput(
                source_type='user_statement', source_id='note-1', role='evidence',
                verification='user_stated', note='用户口述外部页面',
            )],
        )
        warning_id = _import(db, item=item)['created'][0]
        links = report_contract.list_source_links(db, 1, 'warning', f'warning:{warning_id}')
        assert len(links) == 1
        assert links[0]['source_type'] == 'user_statement'
        assert links[0]['verification'] == 'user_stated'

    def test_serialize_warnings_matches_individual_serialization(self, db, ledger):
        warning_ids = []
        for index in range(2):
            item = ReportWarningItem(
                row_code='BS-36', column_code='end_amount', field_label='应交税费',
                current_value=str(index), expected_value=str(index), unit='元',
                source_links=[SourceLinkInput(
                    source_type='user_statement', source_id=f'note-{index}',
                    role='evidence', verification='user_stated', note='用户口述外部页面',
                )],
            )
            warning_ids.append(_import(db, item=item)['created'][0])

        rows = db.query(ReportWarning).filter(
            ReportWarning.id.in_(warning_ids)).order_by(ReportWarning.id).all()
        serialized = report_contract.serialize_warnings(db, 1, rows)

        assert len(serialized) == 2
        assert all(len(item['source_links']) == 1 for item in serialized)
        assert [item['source_links'][0]['source_id'] for item in serialized] == [
            'note-0', 'note-1']
        for row, item in zip(rows, serialized):
            assert item == report_contract.serialize_warning(db, row)


class TestBaselineAndExplanation:
    def test_baseline_revision_supersedes_old(self, db, ledger):
        report = _seed_report(db)
        version = _version(db, report)
        first = report_contract.create_baseline(db, 1, ReportBaselineCreate(
            baseline_version_id=version.id, baseline_source='internal_report',
            decision_type='use_as_baseline', scope='balance_sheet',
            difference_items=[{'statement': 'balance_sheet', 'line_code': 'BS-39',
                               'baseline_amount': '0.00', 'current_amount': '200.00',
                               'difference': '200.00', 'reason': '历史未列示'}],
        ), 'test')
        db.query(ReportBaselineDecision).filter_by(id=first['id']).one().status = 'active'
        version2 = _version(db, report)
        second = report_contract.create_baseline(db, 1, ReportBaselineCreate(
            baseline_version_id=version2.id, baseline_source='internal_report',
            decision_type='no_retroactive_correction', scope='balance_sheet',
            supersedes_id=first['id'],
            difference_items=[{'statement': 'balance_sheet', 'line_code': 'BS-39',
                               'baseline_amount': '0.00', 'current_amount': '200.00',
                               'difference': '200.00', 'reason': '新版本口径'}],
        ), 'test')
        old = db.query(ReportBaselineDecision).filter_by(id=first['id']).one()
        assert second['revision'] == 2
        assert second['supersedes_id'] == first['id']
        assert old.status == 'superseded'

        old_trace = build_number_trace(db, 1, statement='balance_sheet', line='BS-39',
                                       version_id=version.id)
        new_trace = build_number_trace(db, 1, statement='balance_sheet', line='BS-39',
                                       version_id=version2.id)
        assert old_trace['baseline_diff']['baseline_decision_id'] == first['id']
        assert new_trace['baseline_diff']['baseline_decision_id'] == second['id']

    def test_explanation_confirm_immutable_and_new_revision(self, db, ledger):
        warning_id = _import(db)['created'][0]
        draft = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='balance_sheet:BS-36', title='应交税费说明',
            body_markdown='按申报快照核对', warning_id=warning_id,
            rule_ids=['RULE-PENDING'],
        ), 'test')
        assert draft['status'] == 'draft'
        updated = report_contract.update_explanation(db, 1, draft['id'],
            ReportExplanationUpdateRequest(explanation_id=draft['id'],
                                           title='应交税费说明 v2', expected_revision=1))
        assert updated['title'] == '应交税费说明 v2'
        # 改了标题就是另一份文字：先前核对的 revision 1 已作废，用旧号确认必须被拒。
        with pytest.raises(BusinessError) as stale:
            report_contract.confirm_explanation(db, 1, draft['id'], 1)
        assert stale.value.code == ErrorCode.TODO_STALE
        assert updated['revision'] == 2
        confirmed = report_contract.confirm_explanation(db, 1, draft['id'], 2)
        assert confirmed['status'] == 'confirmed'
        with pytest.raises(BusinessError):
            report_contract.update_explanation(db, 1, draft['id'],
                ReportExplanationUpdateRequest(explanation_id=draft['id'],
                                               title='不应生效', expected_revision=1))
        revision = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='balance_sheet:BS-36', title='应交税费说明 v2',
            warning_id=warning_id, supersedes_id=draft['id'],
        ), 'test')
        # 新修订号 = 被替代那份的当前 revision + 1；那份因编辑已升到 2，故这里为 3。
        assert revision['revision'] == confirmed['revision'] + 1
        assert revision['revision'] == 3
        old = db.query(ReportExplanationDraft).filter_by(id=draft['id']).one()
        assert old.status == 'confirmed'

    def test_anchor_binding_only_open_and_draft(self, db, ledger):
        report = _seed_report(db)
        warning_id = _import(db)['created'][0]
        draft = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='balance_sheet:BS-36', title='草稿', warning_id=warning_id,
        ), 'test')
        version = _version(db, report)
        result = report_contract.bind_anchor(db, 1, version.id)
        assert result['bound_warnings'] == 1
        assert result['bound_explanations'] == 1
        assert db.query(ReportWarning).filter_by(id=warning_id).one().version_id == version.id
        assert db.query(ReportExplanationDraft).filter_by(id=draft['id']).one().version_id == version.id


class TestTargetOnlyExplanation:
    """#34：说明草稿可只解释报表行，不再强制挂警告或基准。"""

    def test_schema_requires_anchor_or_version_for_target_only(self):
        with pytest.raises(ValueError):
            ReportExplanationCreate(target_key='balance_sheet:BS-36', title='无锚点解释')

    def test_target_only_draft_uses_anchor_and_locatable_target(self, db, ledger):
        _seed_report(db)
        draft = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='balance_sheet:36', title='应交税费数字解释',
            body_plain='金额 150.00 由附加税等组成。', anchor_key=ANCHOR,
            rule_ids=['ACC-BS-036'],
            source_refs=[SourceLinkInput(
                source_type='account_move', source_id='1', role='evidence',
                verification='system_query', note='附加税凭证',
            )],
        ), 'test')

        assert draft['warning_id'] is None
        assert draft['baseline_decision_id'] is None
        assert draft['anchor_key'] == ANCHOR
        assert draft['target_key'] == 'balance_sheet:BS-36'
        assert draft['version_id'] is None
        links = report_contract.list_source_links(
            db, 1, 'explanation', f"explanation:{draft['id']}")
        assert links[0]['source_id'] == '1'

        trace = build_number_trace(db, 1, statement='balance_sheet', line='BS-36',
                                   anchor=ANCHOR)
        assert [item['id'] for item in trace['explanation_drafts']] == [draft['id']]
        assert trace['explanation_drafts'][0]['source_links'][0]['source_id'] == '1'
        listed = report_contract.list_explanations(db, 1, anchor=ANCHOR)
        assert [item['id'] for item in listed] == [draft['id']]

    def test_target_only_draft_can_bind_saved_version(self, db, ledger):
        report = _seed_report(db)
        version = _version(db, report)
        draft = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='income_statement:IS-31', title='所得税费用数字解释',
            version_id=version.id,
        ), 'test')
        assert draft['anchor_key'] == ANCHOR
        assert draft['version_id'] == version.id
        assert draft['target_key'] == 'income_statement:IS-31'

        with pytest.raises(BusinessError) as failure:
            report_contract.create_explanation(db, 1, ReportExplanationCreate(
                target_key='income_statement:IS-31', title='锚点不一致',
                version_id=version.id, anchor_key='monthly:2026-08-01:2026-08-31',
            ), 'test')
        assert failure.value.code == ErrorCode.REPORT_CONTRACT_INVALID

    @pytest.mark.parametrize('target_key', [
        'balance_sheet:999', 'unknown:1', 'BS-36', 'balance_sheet:abc',
    ])
    def test_target_only_draft_rejects_unlocatable_target(self, db, ledger, target_key):
        _seed_report(db)
        with pytest.raises(BusinessError) as failure:
            report_contract.create_explanation(db, 1, ReportExplanationCreate(
                target_key=target_key, title='无法定位的解释', anchor_key=ANCHOR,
            ), 'test')
        assert failure.value.code == ErrorCode.REPORT_CONTRACT_INVALID

    def test_target_only_draft_anchor_must_match_live_report(self, db, ledger):
        _seed_report(db)
        with pytest.raises(BusinessError) as failure:
            report_contract.create_explanation(db, 1, ReportExplanationCreate(
                target_key='balance_sheet:BS-36', title='锚点与报表不一致',
                anchor_key='monthly:2026-09-02:2026-09-30',
            ), 'test')
        assert failure.value.code == ErrorCode.REPORT_CONTRACT_INVALID

    def test_target_only_confirm_changes_status_but_not_ledger(self, db, ledger):
        _seed_report(db)
        move_count = db.query(AccountMove).count()
        draft = report_contract.create_explanation(db, 1, ReportExplanationCreate(
            target_key='balance_sheet:BS-36', title='应交税费数字解释',
            anchor_key=ANCHOR,
        ), 'test')
        confirmed = report_contract.confirm_explanation(db, 1, draft['id'], 1)
        assert confirmed['status'] == 'confirmed'
        assert db.query(AccountMove).count() == move_count


class TestNumberTrace:
    @pytest.mark.parametrize('statement,line,expected_amount', [
        ('balance_sheet', 'BS-39', '200.00'),
        ('balance_sheet', 'BS-9', '2000.00'),
        ('balance_sheet', 'BS-36', '150.00'),
        ('balance_sheet', 'BS-51', '6650.00'),
        ('income_statement', 'IS-31', '100.00'),
    ])
    def test_five_sample_rows_have_components_and_sources(self, db, ledger, statement, line,
                                                          expected_amount):
        _seed_report(db)
        trace = build_number_trace(db, 1, statement=statement, line=line, anchor=ANCHOR)
        assert trace['amount'] == expected_amount
        assert trace['components'], trace
        assert trace['formula']
        assert trace['status'] == 'complete', trace
        # all() 在空 components 上恒真，上面已断非空；这里再钉每条来源可回查
        assert all('sources' in item for item in trace['components'])
        assert all(item['sources'] for item in trace['components']), trace['components']
        assert trace['line']['code'] == line
        assert trace['anchor_key'] == ANCHOR
        assert trace['rules']
        # unknowns 为 list 只是类型断言，键缺失会退化成空列表也算过；
        # status=complete 时 unknowns 必须为空，这两条合起来才有意义。
        assert trace['unknowns'] == [], trace['unknowns']

    def test_version_trace_and_unknown_row(self, db, ledger):
        report = _seed_report(db)
        version = _version(db, report)
        trace = build_number_trace(db, 1, statement='balance_sheet', line='39',
                                   version_id=version.id)
        assert trace['version_id'] == version.id
        assert trace['amount'] == '200.00'
        with pytest.raises(BusinessError):
            build_number_trace(db, 1, statement='balance_sheet', line='NOPE',
                               version_id=version.id)


class TestNumberTraceRules:
    def test_trace_resolves_line_account_and_tax_rules(self, db, ledger):
        _seed_report(db)
        _rule(db, 'ACC-BS-036', '应交税费列示', [('report_line', 'balance_sheet:36')])
        _rule(db, 'ACC-GL-222110', '应交城建税', [('account', '222110')])
        _rule(db, 'ACC-GL-222105', '应交所得税', [('account', '222105')])
        _rule(db, 'TAX-SUR-TEST', '附加税规则', [('tax_type', 'surcharge')])
        _rule(db, 'TAX-CIT-TEST', '企业所得税规则', [('tax_type', 'cit')])
        _rule(db, 'TAX-VAT-TEST', '增值税规则', [('tax_type', 'vat')])

        trace = build_number_trace(db, 1, statement='balance_sheet', line='BS-36',
                                   anchor=ANCHOR)

        ids = {rule['id'] for rule in trace['rules']}
        assert {'ACC-BS-036', 'ACC-GL-222110', 'ACC-GL-222105',
                'TAX-SUR-TEST', 'TAX-CIT-TEST'} <= ids
        # 本期没有增值税明细科目，不能把增值税规则硬套到应交税费上。
        assert 'TAX-VAT-TEST' not in ids
        assert all('body' not in rule for rule in trace['rules'])

        by_account = {item['account_code']: item for item in trace['components']}
        assert 'ACC-GL-222110' in by_account['222110']['rule_ids']
        assert 'TAX-SUR-TEST' in by_account['222110']['rule_ids']
        assert 'ACC-GL-222105' in by_account['222105']['rule_ids']
        assert 'TAX-CIT-TEST' in by_account['222105']['rule_ids']

    def test_trace_keeps_pending_when_no_rule_matches(self, db, ledger):
        _seed_report(db)
        trace = build_number_trace(db, 1, statement='balance_sheet', line='BS-39',
                                   anchor=ANCHOR)
        assert [rule['id'] for rule in trace['rules']] == ['RULE-PENDING']
        assert trace['rules'][0]['status'] == 'missing'
        assert all(item['rule_ids'] == [] for item in trace['components'])

    def test_trace_resolves_rule_version_by_period_end(self, db, ledger):
        report = _seed_report(db)
        _rule(db, 'ACC-BS-009', '存货列示（旧版）',
              [('report_line', 'balance_sheet:9')], version=1,
              effective_from='2020-01-01', effective_to='2025-12-31',
              status='superseded')
        _rule(db, 'ACC-BS-009', '存货列示（2026版）',
              [('report_line', 'balance_sheet:9')], version=2,
              effective_from='2026-01-01')
        old_version = _version_at(db, report, '2025-09-01', '2025-09-30')

        current = build_number_trace(db, 1, statement='balance_sheet', line='BS-9',
                                     anchor=ANCHOR)
        historical = build_number_trace(db, 1, statement='balance_sheet', line='BS-9',
                                        version_id=old_version.id)

        assert [(rule['id'], rule['version']) for rule in current['rules']] == [
            ('ACC-BS-009', 2)]
        assert [(rule['id'], rule['version']) for rule in historical['rules']] == [
            ('ACC-BS-009', 1)]

    @pytest.mark.parametrize('statement,line,line_rule_id', [
        ('balance_sheet', 'BS-39', 'ACC-BS-039'),
        ('balance_sheet', 'BS-9', 'ACC-BS-009'),
        ('balance_sheet', 'BS-36', 'ACC-BS-036'),
        ('balance_sheet', 'BS-51', 'ACC-BS-051'),
        ('income_statement', 'IS-31', 'ACC-IS-031'),
    ])
    def test_trace_matches_default_catalog_targets(self, db, ledger, statement, line,
                                                   line_rule_id):
        from knowledge.catalog import load_default_catalog
        from knowledge.seed import apply_catalog

        apply_catalog(db, load_default_catalog())
        _seed_report(db)
        trace = build_number_trace(db, 1, statement=statement, line=line, anchor=ANCHOR)
        ids = {rule['id'] for rule in trace['rules']}
        assert line_rule_id in ids
        assert 'RULE-PENDING' not in ids

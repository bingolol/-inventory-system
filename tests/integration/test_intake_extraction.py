"""从隔离上传/读取入口验证文字提取，不查询数据库内部。"""
from tests.fixtures.invoice_text_pdf import make_pdf, SAMPLE_LINES
from test_support.ledger_binding import discovered_test_selection
from helpers import make_headers, get_account_id
from tests.helpers import headers
import pytest




def upload(client, content, name='虚构发票.pdf'):
    response = client.post('/api/intakes/upload', files={'file': (name, content, 'application/pdf')}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


class TestLocalExtraction:
    def test_upload_keeps_candidates_separate_and_preserves_mixed_rates(self, client):
        pdf = make_pdf()
        data = upload(client, pdf)
        assert data['status'] == 'pending'
        assert data['invoice_id'] is None
        assert data['invoice_no'] is None
        extraction = data['extraction']
        assert extraction['status'] == 'extracted'
        fields = extraction['fields']
        assert fields['invoice_no']['value'] == '99990000000000000041'
        assert fields['issue_date']['value'] == '2026-09-28'
        assert fields['seller_name']['value'] == '虚构测试销方有限公司'
        assert fields['buyer_name']['value'] == '虚构测试买方有限公司'
        assert fields['tax_amount']['value'] == '19.00'
        assert fields['amount_with_tax']['value'] == '219.00'
        assert fields['amount_without_tax']['value'] == '200.00'
        assert fields['invoice_no']['page'] == 1
        assert '99990000000000000041' in fields['invoice_no']['text']
        assert 'tax_rate' not in fields
        assert [item['tax_rate'] for item in extraction['items']] == ['0.13', '0.06']
        assert [item['tax_amount'] for item in extraction['items']] == ['13.00', '6.00']
        assert client.get(f"/api/intakes/{data['id']}/file", headers=headers()).content == pdf
        saved = client.get(f"/api/intakes/{data['id']}", headers=headers()).json()
        assert saved['extraction'] == extraction

    def test_failed_pdf_scan_and_image_remain_available_for_manual_entry(self, client):
        cases = [('损坏.pdf', b'%PDF-broken'), ('扫描.pdf', make_pdf([])), ('图片.png', b'\x89PNG\r\n\x1a\nfictional')]
        for name, content in cases:
            data = upload(client, content, name)
            assert data['extraction']['status'] == 'manual'
            assert data['extraction']['warnings']
            assert data['extraction']['fields'] == {}
            assert data['issue_date'] is None
            assert data['tax_amount'] is None
            assert data['invoice_id'] is None
            assert client.get(f"/api/intakes/{data['id']}/file", headers=headers()).content == content
            edited = client.patch(f"/api/intakes/{data['id']}", json={"certification_status": 'n_a', "is_red_invoice": False, 'invoice_no': 'MANUAL-' + str(data['id'])}, headers=headers())
            assert edited.status_code == 200, edited.text
        # 只数本用例造的 3 条（按文件名过滤），不依赖前序用例留下的数据：
        # 原来 `>= 4` 既钉不住条数、又靠前序数据才成立（单跑会红）
        items = client.get('/api/intakes', headers=headers()).json()['items']
        mine = [item for item in items
                if item.get('original_filename') in {name for name, _ in cases}]
        assert len(mine) == len(cases), (
            f"本用例的 {len(cases)} 类坏件应各落一条收件，实际 {len(mine)}："
            f"{[item.get('original_filename') for item in mine]}")

    def test_amount_conflict_is_shown_without_inventing_corrected_values(self, client):
        lines = [line.replace('¥219.00', '¥999.00') for line in SAMPLE_LINES]
        data = upload(client, make_pdf(lines))
        result = data['extraction']
        assert result['status'] == 'partial'
        assert result['fields']['amount_with_tax']['value'] == '999.00'
        assert any('不一致' in warning for warning in result['warnings'])
        assert data['amount_with_tax'] is None

    def test_assistant_reads_same_candidates_and_reextract_keeps_user_correction(self, client):
        from mcp_server import tools
        data = upload(client, make_pdf(SAMPLE_LINES + ['备注：助手核对样例']))
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
        arguments = {'intake_id': data['id']}
        shared = tools.get_invoice_intake(arguments)
        assert shared['extraction'] == data['extraction']
        edited = client.patch(f"/api/intakes/{data['id']}", json={'tax_amount': '18.00'}, headers=headers())
        assert edited.status_code == 200, edited.text
        refreshed = tools.extract_invoice_intake(arguments)
        assert refreshed['tax_amount'] == '18.00'
        assert refreshed['extraction']['fields']['tax_amount']['value'] == '19.00'
        assert refreshed['invoice_id'] is None
        names = {tool['name'] for tool in tools.TOOL_TEMPLATES}
        assert {'get_invoice_intake', 'extract_invoice_intake'} <= names

    def test_unknown_and_conflicting_fields_are_not_filled_with_defaults(self, client):
        data = upload(client, make_pdf([
            '发票号码：99990000000000000042', '发票号码：99990000000000000043',
            '价税合计：¥0.00', '税额合计：¥0.00',
        ]))
        result = data['extraction']
        assert result['status'] == 'partial'
        assert 'invoice_no' not in result['fields']
        assert 'issue_date' not in result['fields']
        assert result['fields']['tax_amount']['value'] == '0.00'
        assert data['tax_amount'] is None
        assert any('不同候选' in text for text in result['warnings'])

    def test_other_account_cannot_read_or_reextract_the_source(self, client):
        from mcp_server import tools
        from errors import BusinessError
        data = upload(client, make_pdf(['备注：仅当前账本可读']))
        other = client.post('/api/accounts', json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构另一账本', 'code': 'extraction-other', 'type': 'company'}, headers=headers())
        assert other.status_code == 200, other.text
        other_id = other.json()['id']
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account(discovered_test_selection(tools, {'account_id': other_id, 'instance_id': identity['instance_id']}))
        try:
            for name in ('get_invoice_intake', 'extract_invoice_intake'):
                with pytest.raises(BusinessError) as failure:
                    tools.TOOL_HANDLERS[name]({'intake_id': data['id']})
                assert failure.value.code.value == 'INTAKE_NOT_FOUND'
            response = client.post(f"/api/intakes/{data['id']}/extract", headers=make_headers(operator='user', account_id=other_id))
            assert response.status_code == 404, response.text
        finally:
            tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))

    def test_incomplete_second_rate_line_never_becomes_single_rate_candidate(self, client):
        lines = [line.replace('*维修服务*检测服务 B2 次 1 100.00 100.00 6% 6.00', '*维修服务*检测服务 100.00 6% 6.00') for line in SAMPLE_LINES]
        result = upload(client, make_pdf(lines))['extraction']
        assert result['status'] == 'partial'
        assert 'tax_rate' not in result['fields']
        assert any('明细' in warning for warning in result['warnings'])

    def test_two_different_invoice_numbers_on_one_line_are_not_chosen(self, client):
        lines = [line.replace('发票号码：99990000000000000041', '发票号码：99990000000000000041 发票号码：99990000000000000049') for line in SAMPLE_LINES]
        result = upload(client, make_pdf(lines))['extraction']
        assert 'invoice_no' not in result['fields']
        assert any('发票号码' in warning and '不同候选' in warning for warning in result['warnings'])

    def test_unusable_numeric_text_does_not_rollback_saved_original(self, client):
        pdf = make_pdf(['价税合计：¥' + '9' * 40 + '.00'])
        data = upload(client, pdf)
        # 数值文本不可用时「部分抽取成功」：status 固定为 partial
        # （双接受时分不出「部分成功」与「完全转人工」）
        assert data['extraction']['status'] == 'partial', data['extraction']
        assert data['extraction']['warnings']
        assert client.get(f"/api/intakes/{data['id']}/file", headers=headers()).content == pdf

    def test_all_repeated_amount_labels_participate_in_conflict_check(self, client):
        result = upload(client, make_pdf(SAMPLE_LINES + ['税额合计：19.00 税额合计：99.00']))['extraction']
        assert result['status'] == 'partial'
        assert 'tax_amount' not in result['fields']
        assert 'tax_rate' not in result['fields']
        assert any('税额' in warning and '不同候选' in warning for warning in result['warnings'])

    def test_both_parties_on_same_line_are_kept_separate(self, client):
        result = upload(client, make_pdf([
            '购买方名称：虚构甲公司 销售方名称：虚构乙公司',
            '购买方名称：虚构冲突公司',
        ]))['extraction']
        assert result['fields']['seller_name']['value'] == '虚构乙公司'
        assert 'buyer_name' not in result['fields']
        assert any('购买方名称' in text and '不同候选' in text for text in result['warnings'])


class TestScrambledLayoutExtraction:
    """全电发票式乱序文字流：标签先画、值后画、明细跨基线换行。"""

    def test_scrambled_spans_are_rebuilt_into_visual_lines(self, client):
        from tests.fixtures.invoice_text_pdf import make_scrambled_pdf
        data = upload(client, make_scrambled_pdf())
        assert data['status'] == 'pending'
        extraction = data['extraction']
        assert extraction['status'] == 'extracted', extraction['warnings']
        fields = extraction['fields']
        assert fields['invoice_no']['value'] == '99990000000000000099'
        assert fields['issue_date']['value'] == '2026-10-25'
        assert fields['buyer_name']['value'] == '虚构乱序买方有限公司'
        assert fields['seller_name']['value'] == '虚构乱序卖方科技有限公司'
        assert fields['buyer_tax_id']['value'] == 'TESTBUYER000000002'
        assert fields['seller_tax_id']['value'] == 'TESTSELLER00000002'
        assert fields['amount_without_tax']['value'] == '1000.00'
        assert fields['tax_amount']['value'] == '60.00'
        assert fields['amount_with_tax']['value'] == '1060.00'
        assert fields['tax_rate']['value'] == '0.06'
        items = extraction['items']
        assert len(items) == 1, items
        row = items[0]
        assert row['name'] == '*测试服务*维修 除湿机调试 项目'
        assert row['quantity'] == '2'
        assert row['unit_price'] == '500.00'
        assert row['amount_without_tax'] == '1000.00'
        assert row['tax_rate'] == '0.06'
        assert row['tax_amount'] == '60.00'


def test_labelled_split_number_preserves_leading_zero_and_manual_edit(client):
    lines = [line.replace('99990000000000000041', '0000 00000000 00000041') for line in SAMPLE_LINES]
    data = upload(client, make_pdf(lines))
    number = data['extraction']['fields']['invoice_no']
    assert number == {'value': '00000000000000000041', 'page': 1,
                      'text': '发票号码：0000 00000000 00000041'}
    assert data['invoice_no'] is None
    path = f"/api/intakes/{data['id']}"
    corrected = client.patch(path, json={'invoice_no': '人工核对00041'}, headers=headers())
    assert corrected.status_code == 200, corrected.text
    refreshed = client.post(path + '/extract', headers=headers())
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()['invoice_no'] == '人工核对00041'
    assert refreshed.json()['extraction']['fields']['invoice_no'] == number


def test_truncated_label_is_not_completed_across_pages_or_posted(client):
    from io import BytesIO
    from pypdf import PdfWriter

    first = [line.replace('99990000000000000041', '0000 123456') for line in SAMPLE_LINES]
    writer = PdfWriter()
    writer.append(BytesIO(make_pdf(first)))
    writer.append(BytesIO(make_pdf(['0000000041'])))
    merged = BytesIO()
    writer.write(merged)
    data = upload(client, merged.getvalue())
    result = data['extraction']
    assert result['status'] == 'partial'
    assert 'invoice_no' not in result['fields']
    assert '0000 123456' in result['pages'][0]['text']
    assert '0000000041' in result['pages'][1]['text']
    assert any('第1页' in warning and '0000 123456' in warning for warning in result['warnings'])
    path = f"/api/intakes/{data['id']}"
    rejected = client.post(path + '/post', json=None, headers=headers())
    assert rejected.status_code == 422, rejected.text
    state = client.get(path, headers=headers()).json()
    assert state['status'] == 'pending' and state['invoice_id'] is None


def test_identical_detail_rows_survive_on_same_and_different_pages(client):
    from io import BytesIO
    from pypdf import PdfWriter

    item = SAMPLE_LINES[8]
    lines = SAMPLE_LINES[:8] + [item, item, SAMPLE_LINES[9],
                                '合计 ¥400.00 ¥45.00', '价税合计：¥445.00']
    writer = PdfWriter()
    writer.append(BytesIO(make_pdf(lines)))
    writer.append(BytesIO(make_pdf([SAMPLE_LINES[7], item])))
    merged = BytesIO()
    writer.write(merged)
    result = upload(client, merged.getvalue())['extraction']
    assert result['status'] == 'extracted', result['warnings']
    assert [(row['page'], row['name'], row['tax_amount']) for row in result['items']] == [
        (1, '*电子设备*过滤器', '13.00'), (1, '*电子设备*过滤器', '13.00'),
        (1, '*维修服务*检测服务', '6.00'), (2, '*电子设备*过滤器', '13.00'),
    ]
    assert 'tax_rate' not in result['fields']

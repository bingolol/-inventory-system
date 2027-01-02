"""#210 来源引用值对象：类型两族由真相源派生、标识成对非空、空标识落显式缺口。

只断言外部行为：错误码与结构，不断言消息文本，也不引用值对象的私有符号。
"""
import re
from datetime import date

import pytest
from pydantic import ValidationError

from enums import (ALL_ENUMS, ENUM_LABELS, EVIDENCE_SOURCE_TYPE_PATTERN, EVIDENCE_SOURCE_TYPE_VALUES,
                   REPORT_SOURCE_KIND_VALUES, SOURCE_REF_DOCUMENT_VALUES,
                   SOURCE_REF_TYPE_LABELS, SOURCE_REF_TYPE_VALUES, ReportSourceKind)
from errors import BusinessError, ErrorCode
from knowledge.spec import SOURCE_TYPES as RULE_EVIDENCE_SOURCE_TYPES
from operation_result import EntityType
from schemas.business_fact import FactRecordInput
from schemas.report_contract import SourceLinkInput
from services import report_contract
from source_ref import (SOURCE_GAP_CODE, SourceRef, collect_source_gaps, is_resolvable_source,
                        normalize_source_id, source_gap)


def test_document_family_is_exactly_the_entity_type_members():
    """单据族不得再维护一份手写子集：加一个 EntityType 成员，来源词汇表自动跟着长。"""
    assert set(SOURCE_REF_DOCUMENT_VALUES) == {member.value for member in EntityType}
    assert set(SOURCE_REF_TYPE_VALUES) == set(SOURCE_REF_DOCUMENT_VALUES) | set(REPORT_SOURCE_KIND_VALUES)
    assert not (set(SOURCE_REF_DOCUMENT_VALUES) & set(REPORT_SOURCE_KIND_VALUES))


def test_backend_legal_set_equals_the_exposed_interface_sets():
    """后端判的、接口暴露的、/api/enums 下发的是同一份集合，前端不再持有第二份。"""
    schema = SourceLinkInput.model_json_schema()
    pattern = schema['properties']['source_type']['pattern']
    exposed = frozenset(re.fullmatch(r'\^\(\?:(.*)\)\$', pattern).group(1).split('|'))
    assert exposed == frozenset(SOURCE_REF_TYPE_VALUES)
    assert set(ALL_ENUMS['source_ref_types']) == set(SOURCE_REF_TYPE_VALUES)
    with pytest.raises(ValidationError):
        SourceLinkInput(source_type='bank_transaction', source_id=1)
    assert SourceLinkInput(source_type=EntityType.BANK_ENTRY.value, source_id=1).source_type == 'bank_entry'


def test_third_writing_of_source_types_is_gone_from_the_vocabulary():
    """bank_txn/cash_txn/bank_transaction 这类第三种写法不在词汇表里，构不出来源引用。"""
    for stale in ('bank_txn', 'cash_txn', 'bank_transaction', 'business_fact_record'):
        assert stale not in SOURCE_REF_TYPE_VALUES
        assert SourceRef.of(stale, 1) is None
    assert SourceRef.of(ReportSourceKind.ACCOUNT_MOVE, 1) is not None


def test_related_document_kinds_are_registered_but_stay_out_of_source_ref_vocabulary():
    """核对/更正结果里的关联对象摘要种类登记在 enums，但不并入来源引用词汇表。"""
    from enums import RELATED_DOCUMENT_KIND_VALUES, RelatedDocumentKind

    assert set(RELATED_DOCUMENT_KIND_VALUES) == {
        'ledger', 'voucher', 'bank_account', 'bank_transaction',
        'stock_move', 'cash_flow_transaction', 'return_allocation', 'stock_reversal',
    }
    assert set(RELATED_DOCUMENT_KIND_VALUES) == {
        RelatedDocumentKind.LEDGER, RelatedDocumentKind.VOUCHER,
        RelatedDocumentKind.BANK_ACCOUNT, RelatedDocumentKind.BANK_TRANSACTION,
        RelatedDocumentKind.STOCK_MOVE, RelatedDocumentKind.CASH_FLOW_TRANSACTION,
        RelatedDocumentKind.RETURN_ALLOCATION, RelatedDocumentKind.STOCK_REVERSAL,
    }
    assert not set(RELATED_DOCUMENT_KIND_VALUES) & set(SOURCE_REF_TYPE_VALUES)
    for kind in RELATED_DOCUMENT_KIND_VALUES:
        assert SourceRef.of(kind, 1) is None


def test_source_type_labels_have_one_owner():
    """标签只有一张表：后端函数、/api/enums 下发的是 enums 里同一对象，抄本即红。"""
    from services.report_labels import source_type_label

    assert ENUM_LABELS['source_ref_types'] is SOURCE_REF_TYPE_LABELS
    assert set(SOURCE_REF_TYPE_LABELS) <= set(SOURCE_REF_TYPE_VALUES)
    for kind in REPORT_SOURCE_KIND_VALUES:
        assert source_type_label(kind) == SOURCE_REF_TYPE_LABELS[kind]
    # 词汇表外的写法不配得到具体名称，只剩中性兜底，界面不会显示后端没有的说法
    assert source_type_label('business_fact') == '来源'


def test_document_types_emitted_by_drilldown_are_all_labelled():
    """下钻实际会发出的单据族取值都有中文标签，界面不会露出内部编码。

    组成项逐条来自凭证行，source_model 取过账路径会写入的全部值（#266，
    值域经测试子集实测与过账写点静态枚举核对）；日常销售/采购凭证来源是
    订单，红字级联凭证来源是红票本身（INVOICE，#337）；商品/商品期初是
    照填清单来源，不写凭证 source_model，标签只服务来源显示。
    """
    emitted = frozenset(member.value for member in (
        EntityType.BANK_ENTRY, EntityType.BANK_FEE_ENTRY, EntityType.CASH_FLOW,
        EntityType.OPENING_BALANCE, EntityType.PERSONAL_ADVANCE,
        EntityType.PERSONAL_ADVANCE_REPAY, EntityType.PURCHASE_ORDER,
        EntityType.SALE_ORDER, EntityType.SALE_RETURN, EntityType.PURCHASE_RETURN,
        EntityType.EXPENSE, EntityType.PAYMENT, EntityType.RECEIPT,
        EntityType.FIXED_ASSET, EntityType.FIXED_ASSET_PURCHASE,
        EntityType.FIXED_ASSET_DEPRECIATION, EntityType.FIXED_ASSET_DISPOSAL,
        EntityType.INTANGIBLE_ASSET_PURCHASE, EntityType.INTANGIBLE_ASSET_AMORTIZATION,
        EntityType.INTANGIBLE_ASSET_DISPOSAL, EntityType.INVENTORY_ADJUSTMENT,
        EntityType.INVENTORY_ADJUSTMENT_APPROVAL, EntityType.PROJECT_COST_ENTRY,
        EntityType.PROJECT_ISSUE, EntityType.PROJECT_TRANSFER,
        # 商品期初入库：StockMove.source_type 的照填清单来源显示（R2b/P-2），
        # 不写凭证 source_model，与商品同类的显示型标签
        EntityType.PRODUCT_OPENING,
        EntityType.VAT_TRANSFER_OUT, EntityType.VAT_EXEMPTION,
        EntityType.TAX_SURCHARGE, EntityType.TAX_INCOME, EntityType.TAX_INCOME_REVERSAL,
        EntityType.TAX_INCOME_PRIOR_YEAR, EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL,
        EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE, EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL,
        EntityType.PERIOD_CLOSE, EntityType.YEAR_CLOSE,
        EntityType.INVOICE, EntityType.PRODUCT,
    ))
    assert all(SOURCE_REF_TYPE_LABELS[value] for value in emitted)
    # 反向钉死:单据族标签不超出「会发出的取值 ∪ 发票/商品」,防凭感觉加全量
    doc_family_labelled = {k for k in SOURCE_REF_TYPE_LABELS
                           if k not in set(REPORT_SOURCE_KIND_VALUES)}
    assert doc_family_labelled == emitted


@pytest.mark.parametrize("blank", ['', '   ', None, 0, -1, True])
def test_empty_source_identifier_is_refused(blank):
    with pytest.raises(BusinessError) as exc:
        SourceRef(ReportSourceKind.ACCOUNT_MOVE, blank)
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


def test_identifier_is_typed_by_the_value_object_not_by_the_caller():
    """标识同型：数字主键归一成 int，字符串定位符保持文本；序列化统一以文本发出。"""
    assert normalize_source_id('42') == 42
    assert normalize_source_id('https://dppt.example/xxx') == 'https://dppt.example/xxx'
    ref = SourceRef(EntityType.INVOICE, '7')
    assert ref.source_id == 7
    assert ref.is_document is True
    assert SourceRef(ReportSourceKind.RULE, 'ACC-GL-1122').is_document is False
    assert ref.to_dict(role='evidence') == {
        'source_type': 'invoice', 'source_id': '7', 'role': 'evidence'}


def test_source_ref_matches_entity_members_without_string_literals():
    ref = SourceRef.document(EntityType.BANK_ENTRY, 7)
    assert ref.matches(EntityType.BANK_ENTRY)
    assert not ref.matches(EntityType.CASH_FLOW)
    assert ref.normalized_id == 7


def test_unpairable_or_blank_payloads_are_not_resolvable():
    assert is_resolvable_source({'source_type': 'account_move', 'source_id': ''}) is False
    assert is_resolvable_source({'source_type': 'account_move', 'role': 'evidence'}) is False
    assert is_resolvable_source({'source_type': 'bank_txn', 'source_id': 3}) is False
    assert is_resolvable_source({'source_type': 'account_move', 'source_id': 3}) is True
    assert SourceRef.from_mapping(
        {'source_type': EntityType.CASH_FLOW.value, 'source_id': 3}).source_id == 3


def test_empty_identifier_lands_as_an_explicit_gap():
    """拒绝之后要有能对话的位置：组成项级缺口 + 行级 unknowns 各落一次，同码归集。"""
    component = {'label': '期初', 'amount': '100.00', 'sources': [],
                 'source_gap': source_gap('期初余额无逐笔凭证')}
    assert component['sources'] == []
    gaps = collect_source_gaps([component])
    assert [gap['code'] for gap in gaps] == [SOURCE_GAP_CODE]
    assert gaps[0]['item'] == '期初'
    assert gaps[0]['message'] == '期初余额无逐笔凭证'
    assert collect_source_gaps([{'label': '有来源', 'sources': [
        {'source_type': 'account_move', 'source_id': '1'}]}]) == []


def test_writing_a_blank_identifier_link_is_refused_and_persists_nothing(db):
    from tests.factories import ensure_default_account
    ensure_default_account(db, account_id=1)
    ref = SourceLinkInput(source_type=ReportSourceKind.ACCOUNT_MOVE, source_id='')
    with pytest.raises(BusinessError) as exc:
        report_contract.add_source_links(db, 1, 'warning', 'warning:1', [ref])
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    db.rollback()
    assert report_contract.list_source_links(db, 1, 'warning', 'warning:1') == []


def test_evidence_source_types_stay_out_of_the_source_reference_vocabulary():
    """#203 第 12 条边界：证据「出自哪份原件/哪种录入方式」不是「来自哪张单」。

    BusinessFactRecord.source_type（录入方式）与 KnowledgeRuleSource.source_type
    （官方文件出处）的取值不进来源引用词汇表；同名词 user_statement 分属两个
    命名空间，不构成合并理由。录入方式值集唯一入口 enums.EvidenceSourceType，
    schema 校验 pattern 由它派生（不再用 Literal 抄值集）。
    """
    evidence_intake = set(EVIDENCE_SOURCE_TYPE_VALUES)
    assert {'screenshot', 'system_query', 'file_recognition'} <= evidence_intake
    assert not (evidence_intake - {'user_statement'}) & set(SOURCE_REF_TYPE_VALUES)
    assert not set(RULE_EVIDENCE_SOURCE_TYPES) & set(SOURCE_REF_TYPE_VALUES)
    assert SourceRef.of('screenshot', 1) is None
    assert SourceRef.of('regulation', 1) is None
    # 字段校验真的接这份词汇：合法值放行，来源引用词汇不混入（改契约同轮升级断言）
    pattern = re.compile(EVIDENCE_SOURCE_TYPE_PATTERN)
    assert all(pattern.fullmatch(v) for v in evidence_intake)
    record = FactRecordInput(as_of=date(2026, 1, 1), subject_type='product', subject_id=1,
                             fact_kind='usage', source_type='screenshot', confirmed=False)
    assert record.source_type == 'screenshot'
    with pytest.raises(ValidationError):
        FactRecordInput(as_of=date(2026, 1, 1), subject_type='product', subject_id=1,
                        fact_kind='usage', source_type='account_move', confirmed=False)

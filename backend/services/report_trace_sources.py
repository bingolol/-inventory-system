"""报表行来源：当前原件定位、固定版本的既有来源链与保存前的来源快照。

读取和准备来源链，不落库；版本命令拥有落库与审计。
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy.orm import Session

import models
from crud.finance._snapshot import LedgerSnapshot
from models_finance import AccountMove
from models_reporting import (
    ReportSourceLink,
)
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENTS,
    format_amount, serialize_source_link,
)

from operation_result import EntityType
from enums import ReportSourceKind
from source_ref import SOURCE_DISPLAY_FIELDS, SourceRef

from services.report_trace_snapshot import (
    trace_amount, trace_components,
    trace_line_code, trace_periods, trace_source_scope_error,
)

ROW_SOURCE_TARGET_TYPES = ('report_line', 'trace_line')


def version_source_target_key(statement: str, line_code: str, version_id: int) -> str:
    """版本固化链的行定位键：行次锚带版本号，链随版本留存，不被下一次保存覆盖。"""
    return f'{statement}:{line_code}@v{version_id}'


def row_source_links(db: Session, account_id: int, statement: str, line_code: str,
                      version=None, *, ledger_id: int | None) -> list[dict]:
    """读取报表行级来源链接；没有来源时返回空列表，不伪造。"""
    line_no = line_code.split('-')[-1]
    if version is not None:
        # 旧版本不能混入行次相同的实时补充来源；版本链接只存默认列。
        keys = [version_source_target_key(statement, line_code, version.id)]
        target_types = ('report_line',)
    else:
        keys = [f'{statement}:{line_code}', f'{statement}:{line_no}', line_code]
        target_types = ROW_SOURCE_TARGET_TYPES
    rows = db.query(ReportSourceLink).filter(
        ReportSourceLink.account_id == account_id,
        ReportSourceLink.target_type.in_(target_types),
        ReportSourceLink.target_key.in_(keys),
    ).order_by(ReportSourceLink.id).all()
    # A frozen link is historical data, not a new proof of another ledger's
    # voucher. Preserve the stored record, but refuse a known foreign origin.
    # Missing historic vouchers remain historical references, not newly guessed
    # current source identities.
    move_ids = {ref.normalized_id for row in rows
                if row.source_type == ReportSourceKind.ACCOUNT_MOVE
                and (ref := SourceRef.of(row.source_type, row.source_id)) is not None
                and ref.normalized_id is not None}
    if version is None and move_ids and db.query(AccountMove.id).filter(
        AccountMove.id.in_(move_ids), AccountMove.ledger_id != ledger_id,
    ).first() is not None:
        raise trace_source_scope_error()
    result = [serialize_source_link(row) for row in rows]
    if version is not None:
        require_frozen_source_scope(db, account_id, ledger_id, result)
    return result


# 有可读单号列且按账本隔离的原表；其余类型（费用/付款/收款/现金流水/期初）没有编号列，
# 取不到可读标识就由界面落显式缺口，不退化成显示数据库主键（#237）。
SOURCE_DISPLAY_MODELS = {
    EntityType.INVOICE.value: models.Invoice,
    EntityType.PERSONAL_ADVANCE.value: models.PersonalAdvance,
    EntityType.BANK_ENTRY.value: models.BankTransaction,
}


def require_frozen_source_scope(db: Session, account_id: int, ledger_id: int | None,
                                 refs: list[dict]) -> None:
    """历史引用可保留已不存在的原件，但不得把已知其他账套的原件显示为本账证据。

    此处只读取来源实体的所有者，不读当前金额、分类或凭证组成。凭证按既有永久总账身份。
    """
    wanted: dict[str, set[int]] = defaultdict(set)
    for payload in refs:
        ref = SourceRef.from_mapping(payload)
        if ref is not None and ref.normalized_id is not None:
            wanted[ref.source_type].add(ref.normalized_id)
    scoped_models = {
        **SOURCE_DISPLAY_MODELS,
        EntityType.CASH_FLOW.value: models.CashFlowTransaction,
        EntityType.PRODUCT.value: models.Product,
        EntityType.OPENING_BALANCE.value: models.OpeningBalance,
        EntityType.PAYMENT.value: models.Payment,
        EntityType.RECEIPT.value: models.Receipt,
        EntityType.EXPENSE.value: models.Expense,
        EntityType.SALE_ORDER.value: models.SaleOrder,
        EntityType.PURCHASE_ORDER.value: models.PurchaseOrder,
    }
    for kind, identities in wanted.items():
        if kind == ReportSourceKind.ACCOUNT_MOVE:
            if db.query(AccountMove.id).filter(
                    AccountMove.id.in_(identities), AccountMove.ledger_id != ledger_id).first() is not None:
                raise trace_source_scope_error()
        elif kind in scoped_models:
            model = scoped_models[kind]
            if db.query(model.id).filter(model.id.in_(identities), model.account_id != account_id).first() is not None:
                raise trace_source_scope_error()


def saved_column_sources(row: dict, column: str) -> list[dict]:
    """只能复述快照该列保存的原始贡献或引用；不向当前业务表补查金额。"""
    prefix = column.removesuffix('_amount')
    sources = []
    for item in row.get(f'{prefix}_sources') or []:
        if not isinstance(item, dict):
            continue
        # 资产负债表保存的是引擎的AML贡献（包括原凭证号、金额）；现金流量表
        # 保存的是类型/ID，往往没有逐笔金额。两者不可互当完整组成树。
        ref = (SourceRef.of(ReportSourceKind.ACCOUNT_MOVE, item.get('move_id'))
               or SourceRef.from_mapping(item))
        if ref is None:
            continue
        source = ref.to_dict(
            amount=format_amount(item.get('amount')), period=item.get('move_date') or item.get('period'),
            note=item.get('move_name') or item.get('note') or '保存时该列的来源引用',
            source_basis='saved_column_snapshot',
        )
        if item.get('aml_id') is not None:
            source['aml_id'] = item['aml_id']
        if item.get('biz_doc_no'):
            source['original_document_no'] = item['biz_doc_no']
        sources.append(source)
    for move_id in row.get(f'{prefix}_move_ids') or []:
        ref = SourceRef.of(ReportSourceKind.ACCOUNT_MOVE, move_id)
        if ref is not None:
            sources.append(ref.to_dict(amount=None, period=None, note='保存时该列的明细凭证引用',
                                       source_basis='saved_column_snapshot'))
    return sources


def _display_ref_index(db: Session, account_id: int,
                       wanted: dict[str, set[int]]) -> dict[tuple[str, str], str]:
    """按来源类型批量回查可读单号，返回 (类型, 标识文本) → 单号。"""
    from services.finance_reads import return_documents
    index: dict[tuple[str, str], str] = {}
    for kind, (sid, number, _, _, _) in return_documents(db, account_id, wanted):
        if number and number.strip():
            index[(kind, str(sid))] = number.strip()
    for source_type, ids in wanted.items():
        model = SOURCE_DISPLAY_MODELS.get(source_type)
        field = SOURCE_DISPLAY_FIELDS.get(source_type)
        if model is None or not ids:
            continue
        rows = db.query(model.id, getattr(model, field)).filter(
            model.account_id == account_id, model.id.in_(ids)).all()
        for row_id, value in rows:
            text = str(value or '').strip()
            if text:
                index[(source_type, str(row_id))] = text
    return index


def attach_display_refs(db: Session, account_id: int, payloads: list[dict]) -> None:
    """给来源字典补可读单据标识：载荷已带单号就直取，否则按类型批量回查原表。"""
    pending: dict[str, set[int]] = defaultdict(set)
    for payload in payloads:
        field = SOURCE_DISPLAY_FIELDS.get(str(payload.get('source_type')))
        if not field or payload.get('display_ref'):
            continue
        if str(payload.get(field) or '').strip():
            payload['display_ref'] = str(payload[field]).strip()
            continue
        ref = SourceRef.of(payload.get('source_type'), payload.get('source_id'))
        if ref is not None and ref.normalized_id is not None:
            pending[ref.source_type].add(ref.normalized_id)
    index = _display_ref_index(db, account_id, pending)
    for payload in payloads:
        if payload.get('display_ref'):
            continue
        text = index.get((str(payload.get('source_type')), str(payload.get('source_id'))))
        if text:
            payload['display_ref'] = text


def build_version_source_chain(db: Session, account_id: int,
                               report: dict) -> dict[tuple[str, str], list[dict]]:
    """按快照各表默认列算出每一行的可回查来源链，供版本固化一次性落库。

    只收来源引用构得出的链接（类型与标识成对且标识非空）；构不出的是显式缺口，
    由下钻的 unknowns 呈现，不写成查不回原表的假链接。浏览式下钻不调用这里。
    """
    chain: dict[tuple[str, str], list[dict]] = {}
    for statement in STATEMENTS:
        column = DEFAULT_COLUMN[statement]
        start, end, opening_at = trace_periods(report, statement, column)
        sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                            period_end=end, opening_at=opening_at)
        for row in report.get(statement) or []:
            amount = trace_amount(row, column)
            if amount is None or amount == 0:
                continue
            components = trace_components(db, report, sn, statement, row, column, start, end,
                                         amount, account_id=account_id)
            refs: list[dict] = []
            seen: set[tuple[str, int | str]] = set()
            for component in components:
                for source in component.get('sources') or []:
                    ref = SourceRef.from_mapping(source)
                    if ref is None or (ref.source_type, ref.source_id) in seen:
                        continue
                    seen.add((ref.source_type, ref.source_id))
                    refs.append({
                        'source_type': ref.source_type, 'source_id': ref.source_id,
                        'amount': source.get('amount'), 'period': source.get('period'),
                        'note': str(source.get('note') or '')[:2000],
                    })
            if refs:
                chain[(statement, trace_line_code(statement, row.get('line_no')))] = refs
    return chain

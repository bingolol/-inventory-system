"""#166 C3：项目完工结转命令（借 6401 / 贷 4001）。

按票面验收：
- 结转凭证 借 6401 主营业务成本 / 贷 4001 生产成本，金额 = 未结转归集行合计；
- 同批次/整项目重复结转幂等（凭证数与 4001 余额不再变）；
- 红冲对称：红冲后归集行重新未结转，且不删除任何凭证或明细行（BR-8）；
- 台账勾稽：结转金额与归集行合计不一致时写库前拒绝；
- 按批次勾选只结选中行，其余仍未结转。

归集行用真实命令 CreateProjectCostEntry 生成（自带 借4001/贷付款通道 凭证），
保证 4001 有对应借方余额，结转再 借6401/贷4001 冲平。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from commands.base import dispatch
from commands.project_commands import CreateProjectCostEntry
from commands.project_transfer_commands import (
    ReverseProjectCostTransfer, TransferProjectCost,
    get_unclosed_project_entries,
)
from enums import ProjectCostChannel, ProjectCostEntryType, ProjectStatus
from errors import BusinessError, ErrorCode
from models import Project, ProjectCostTransfer, ProjectCostTransferItem
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from schemas.project import (
    ProjectCostEntryCreate, ProjectCostTransferCreate, ProjectCostTransferReverse,
)
from tests.factories import ensure_default_account


def _project(db):
    project = Project(account_id=1, name=f"项目-{uuid.uuid4().hex[:8]}",
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.flush()
    return project


def _collect(db, project, amount):
    """真实归集命令：借 4001 / 贷 2202，落一张归集行 + 一张过账凭证。"""
    return dispatch(CreateProjectCostEntry(account_id=1, data=ProjectCostEntryCreate(
        project_id=project.id,
        entry_type=ProjectCostEntryType.OUTSOURCE_SERVICES,
        amount=Decimal(amount),
        entry_date=date(2026, 6, 10),
        channel=ProjectCostChannel.PAYABLE,
        withholding_tax_amount=Decimal("0"),
    ), operator="test"), db)


def _voucher_rows(db, source_type, source_id):
    move = db.query(AccountMove).filter_by(
        source_type=source_type, source_id=source_id, is_reversal=False).one()
    rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id == move.id)
        .all()
    )
    debits = {code: debit for code, debit, _ in rows if debit}
    credits = {code: credit for code, _, credit in rows if credit}
    return move, debits, credits


def _net_balance(db, code):
    """某科目（含前缀）的累计借-贷净额，用于验证 4001 结转后回落。"""
    rows = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.code.like(f"{code}%")).all()
    )
    return sum(((debit or Decimal("0")) - (credit or Decimal("0"))
                for debit, credit in rows), Decimal("0"))


def _seed_project_with_costs(db, amounts):
    ensure_default_account(db, account_id=1)
    project = _project(db)
    entry_ids = []
    for amount in amounts:
        result = _collect(db, project, amount)
        entry_ids.append(result["entity_id"])
    db.commit()
    return project, entry_ids


def _transfer(db, project, **overrides):
    payload = dict(project_id=project.id, transfer_date=date(2026, 6, 30))
    payload.update(overrides)
    return dispatch(TransferProjectCost(
        account_id=1, data=ProjectCostTransferCreate(**payload), operator="test"), db)


# ── 结转凭证形态与金额 ──

def test_transfer_posts_debit_6401_credit_4001_for_all_unclosed(db):
    project, _ids = _seed_project_with_costs(db, ["5000.00", "587.00", "1500.00"])

    result = _transfer(db, project)
    db.commit()
    db.expire_all()

    batch = db.query(ProjectCostTransfer).one()
    assert result["entity_id"] == batch.id
    assert batch.amount_l1 == Decimal("7087.00")
    assert batch.entry_count == 3
    assert batch.status == "posted"

    _move, debits, credits = _voucher_rows(
        db, EntityType.PROJECT_TRANSFER.value, batch.id)
    assert debits == {MAIN_BUSINESS_COST: Decimal("7087.00")}
    assert credits == {PRODUCTION_COST: Decimal("7087.00")}

    # 结转后 4001 期末借方余额归零，6401 累计借方含此额
    assert _net_balance(db, PRODUCTION_COST) == Decimal("0.00")
    assert _net_balance(db, MAIN_BUSINESS_COST) == Decimal("7087.00")

    # 明细逐行关联被结转的归集行，金额快照与归集行一致
    items = db.query(ProjectCostTransferItem).filter_by(transfer_id=batch.id).all()
    assert {i.project_cost_entry_id for i in items} == set(_ids)
    assert sum((i.amount_l1 for i in items), Decimal("0")) == Decimal("7087.00")

    # 结转完成后无未结转行（月结将不再提示）
    assert get_unclosed_project_entries(db, 1, project.id) == []


def test_repeated_whole_project_transfer_is_idempotent(db):
    project, _ids = _seed_project_with_costs(db, ["1000.00", "2000.00"])

    first = _transfer(db, project)
    db.commit()
    second = _transfer(db, project)
    db.commit()
    db.expire_all()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True

    moves = db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value, is_reversal=False).count()
    assert moves == 1
    assert db.query(ProjectCostTransfer).count() == 1
    assert _net_balance(db, PRODUCTION_COST) == Decimal("0.00")


def test_reverse_makes_entries_unclosed_without_deleting_vouchers_or_lines(db):
    project, _ids = _seed_project_with_costs(db, ["3000.00"])

    batch_result = _transfer(db, project)
    db.commit()
    batch_id = batch_result["entity_id"]

    moves_before = db.query(AccountMove).count()
    lines_before = db.query(AccountMoveLine).count()

    reverse = dispatch(ReverseProjectCostTransfer(account_id=1, data=ProjectCostTransferReverse(
        transfer_id=batch_id), operator="test"), db)
    db.commit()
    db.expire_all()

    batch = db.query(ProjectCostTransfer).filter_by(id=batch_id).one()
    assert batch.status == "reversed"
    assert reverse["data"]["status"] == "reversed"

    # 归集行重新未结转
    assert {e.id for e in get_unclosed_project_entries(db, 1, project.id)} == set(_ids)

    # 不删除任何凭证或明细行（审计轨迹靠新红冲凭证 + 原凭证保留，BR-8）
    db.expire_all()
    assert db.query(AccountMove).count() > moves_before  # 新增了一张红冲凭证
    assert db.query(AccountMoveLine).count() > lines_before
    assert db.query(ProjectCostTransferItem).filter_by(transfer_id=batch_id).count() == 1

    # 红冲凭证：借 4001 / 贷 6401（把 4001 借方余额补回）
    reversal = db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value,
        source_id=batch_id, is_reversal=True).one()
    rev_rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id == reversal.id).all()
    )
    rev_debits = {c: d for c, d, _ in rev_rows if d}
    rev_credits = {c: cr for c, _, cr in rev_rows if cr}
    assert rev_debits == {PRODUCTION_COST: Decimal("3000.00")}
    assert rev_credits == {MAIN_BUSINESS_COST: Decimal("3000.00")}
    assert _net_balance(db, PRODUCTION_COST) == Decimal("3000.00")


def test_retransfer_after_reverse_creates_new_posted_batch(db):
    project, _ids = _seed_project_with_costs(db, ["4000.00"])

    first = _transfer(db, project)
    db.commit()
    dispatch(ReverseProjectCostTransfer(account_id=1, data=ProjectCostTransferReverse(
        transfer_id=first["entity_id"]), operator="test"), db)
    db.commit()

    second = _transfer(db, project)
    db.commit()
    db.expire_all()

    assert second["entity_id"] != first["entity_id"]
    assert second["data"]["idempotent_replay"] is False
    assert db.query(ProjectCostTransfer).filter_by(status="posted").count() == 1
    assert _net_balance(db, PRODUCTION_COST) == Decimal("0.00")


# ── 台账勾稽 ──

def test_transfer_rejects_expected_amount_mismatch_before_writing(db):
    project, _ids = _seed_project_with_costs(db, ["5000.00", "1500.00"])

    with pytest.raises(BusinessError) as exc:
        _transfer(db, project, expected_amount=Decimal("6000.00"))  # 台账合计是 6500.00
    assert exc.value.code == ErrorCode.PROJECT_TRANSFER_LEDGER_MISMATCH
    db.rollback()
    db.expire_all()

    assert db.query(ProjectCostTransfer).count() == 0
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value).count() == 0
    # 归集行仍未结转
    assert len(get_unclosed_project_entries(db, 1, project.id)) == 2


# ── 按批次勾选部分结转 ──

def test_partial_transfer_by_entry_ids_only_closes_selected(db):
    project, ids = _seed_project_with_costs(db, ["1000.00", "2000.00", "3000.00"])

    result = _transfer(db, project, entry_ids=ids[:2])
    db.commit()
    db.expire_all()

    batch = db.query(ProjectCostTransfer).filter_by(id=result["entity_id"]).one()
    assert batch.amount_l1 == Decimal("3000.00")
    assert batch.entry_count == 2
    assert {i.project_cost_entry_id for i in batch.items} == set(ids[:2])

    remaining = get_unclosed_project_entries(db, 1, project.id)
    assert [e.id for e in remaining] == [ids[2]]


def test_partial_reselect_already_closed_batch_is_idempotent(db):
    project, ids = _seed_project_with_costs(db, ["1000.00", "2000.00"])

    first = _transfer(db, project, entry_ids=ids)
    db.commit()
    second = _transfer(db, project, entry_ids=ids)
    db.commit()
    db.expire_all()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True
    assert db.query(ProjectCostTransfer).count() == 1


def test_partial_mixed_with_closed_entry_is_rejected(db):
    project, ids = _seed_project_with_costs(db, ["1000.00", "2000.00", "3000.00"])

    _transfer(db, project, entry_ids=ids[:1])
    db.commit()

    with pytest.raises(BusinessError) as exc:
        _transfer(db, project, entry_ids=ids[:2])  # 第一行已结转，混选拒绝
    assert exc.value.code == ErrorCode.PROJECT_TRANSFER_ENTRY_ALREADY_CLOSED
    db.rollback()


def test_empty_entry_ids_list_is_rejected_not_treated_as_transfer_all(db):
    """空列表必须显式拒绝：entry_ids=[] 曾被归一成 None，前端漏勾一行不选
    会静默升级成整项目结转。要么不传字段（结转全部）、要么至少选一行。"""
    project, _ids = _seed_project_with_costs(db, ["1000.00", "2000.00"])

    with pytest.raises(BusinessError) as exc:
        _transfer(db, project, entry_ids=[])
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    db.rollback()

    assert len(get_unclosed_project_entries(db, 1, project.id)) == 2

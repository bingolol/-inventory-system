"""#290 无票硬件关联入口与单笔结转：命令层验收。

票面验收四件事（bigboss 口径）：
1. 个人垫付仍只有一笔 5,387.00——关联不新增垫付单、不新增付款、不新增应付款；
2. 公司银行余额不变——关联与结转都不写银行流水；
3. 项目成本增加 5,387.00——归集行落库、台账合计随之增加；
4. 结转后生产成本减少、营业成本增加各 5,387.00。

另钉：重复提交同一垫付单关联被拒、重复结转被幂等命中或拒绝；说明里的「暂称 / 日期暂估 /
明细待核」必须跟着归集行与结转批次走，不能因为结转就把说明丢掉。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

from account_codes import (
    BANK_DEPOSITS, MAIN_BUSINESS_COST, OTHER_PAYABLES, PRODUCTION_COST,
)
from commands.base import dispatch
from commands.personal_advance_commands import CreatePersonalAdvance
from commands.project_commands import CreateProjectCostEntry
from commands.project_transfer_commands import TransferProjectCost
from domain.project_cost import PENDING_DETAILS_CAVEAT, missing_pending_details
from enums import ProjectCostEntryType, ProjectStatus
from errors import BusinessError, ErrorCode
from models import PersonalAdvance, Project, ProjectCostEntry, ProjectCostTransfer
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from schemas.personal_advance import PersonalAdvanceCreate
from schemas.project import ProjectCostEntryCreate, ProjectCostTransferCreate
from tests.factories import ensure_default_account

# 真实业务口径的说明（bigboss 指定：「交换机一批」是暂称、日期暂估、明细及票据待核）
HARDWARE_NOTES = (
    "联通项目硬件，暂称「交换机一批」（金额汇总口径，不代表已核实台数）；"
    "2026-06-30 为暂估记账日；明细、型号、供应商及票据待核，未取得发票"
)


db = command_fixtures.signed_db


def _project(db, name=None):
    project = Project(account_id=1, name=name or f"硬件项目-{uuid.uuid4().hex[:8]}",
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.flush()
    return project


def _advance_4001(db, amount="5387.00", advance_date=date(2026, 6, 30)):
    """真实垫付命令：借 4001 生产成本 / 贷 2241 其他应付款，一张垫付单 + 一张凭证。"""
    return dispatch(CreatePersonalAdvance(
        account_id=1,
        operator="user",
        data=PersonalAdvanceCreate(
            advancer_name="陈洪亮",
            amount=Decimal(amount),
            advance_date=advance_date,
            debit_account_code=PRODUCTION_COST,
            description="联通项目硬件，暂称交换机一批",
        ),
    ), db)


def _hardware_entry(db, project, advance_id, **overrides):
    payload = {
        "project_id": project.id,
        "entry_type": ProjectCostEntryType.HARDWARE_NO_INVOICE,
        "personal_advance_id": advance_id,
        "entry_date": date(2026, 6, 30),
        "withholding_tax_amount": Decimal("0"),
        "notes": HARDWARE_NOTES,
    }
    payload.update(overrides)
    return dispatch(CreateProjectCostEntry(
        account_id=1, data=ProjectCostEntryCreate(**payload), operator="user"), db)


def _transfer(db, project, **overrides):
    payload = dict(project_id=project.id, transfer_date=date(2026, 6, 30))
    payload.update(overrides)
    return dispatch(TransferProjectCost(
        account_id=1, data=ProjectCostTransferCreate(**payload), operator="user"), db)


def _net_balance(db, code):
    rows = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.code.like(f"{code}%")).all()
    )
    return sum(((debit or Decimal("0")) - (credit or Decimal("0"))
                for debit, credit in rows), Decimal("0"))


def _seed(db, amount="5387.00"):
    ensure_default_account(db, account_id=1)
    project = _project(db)
    advance_result = _advance_4001(db, amount=amount)
    db.commit()
    return project, advance_result


# ═══════════════════════════════════════════════════════════
# 1. 关联只建立关系：四件验收里的前三件
# ═══════════════════════════════════════════════════════════

def test_hardware_link_creates_entry_without_second_posting(db):
    """关联不生成付款、应付款或第二张生产成本凭证：垫付与银行都只动那一次。"""
    project, advance_result = _seed(db)
    advance_id = advance_result["entity_id"]

    db.expire_all()
    payable_before = _net_balance(db, OTHER_PAYABLES)
    cost_before = _net_balance(db, PRODUCTION_COST)
    bank_before = _net_balance(db, BANK_DEPOSITS)
    advances_before = db.query(PersonalAdvance).count()
    moves_before = db.query(AccountMove).count()

    result = _hardware_entry(db, project, advance_id)
    db.commit()
    db.expire_all()

    entry = db.query(ProjectCostEntry).one()
    assert result["entity_id"] == entry.id
    assert entry.entry_type == ProjectCostEntryType.HARDWARE_NO_INVOICE
    assert entry.amount_l1 == Decimal("5387.00")
    assert entry.source_type == EntityType.PERSONAL_ADVANCE.value
    assert entry.source_id == advance_id
    assert entry.notes.startswith("联通项目硬件")

    # ① 个人垫付仍只有一笔 5,387.00；不新增付款/垫付单
    assert db.query(PersonalAdvance).count() == advances_before
    assert _net_balance(db, OTHER_PAYABLES) == payable_before
    # ② 公司银行余额不变（关联不过银行）
    assert _net_balance(db, BANK_DEPOSITS) == bank_before
    # 不生成第二张生产成本凭证：凭证总数不变，归集行沿用垫付单那张
    assert db.query(AccountMove).count() == moves_before
    advance_voucher = db.query(AccountMove).filter_by(
        source_type=EntityType.PERSONAL_ADVANCE.value, source_id=advance_id,
        is_reversal=False).one()
    assert entry.voucher_ref == advance_voucher.id
    # 4001 也只动了垫付那一次，关联不再加一遍
    assert _net_balance(db, PRODUCTION_COST) == cost_before


def test_hardware_link_adds_project_cost(db):
    """③ 项目成本增加 5,387.00：归集行落库即计入项目台账。"""
    project, advance_result = _seed(db)
    _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()
    db.expire_all()

    from routers.projects import _project_amounts
    collected, transferred, unclosed = _project_amounts(db, 1, project)
    assert collected == Decimal("5387.00")
    assert transferred == Decimal("0.00")
    assert unclosed == Decimal("5387.00")


def test_hardware_link_records_pending_details_caveat(db):
    """说明随归集行落库：暂称口径与待核范围不能因为「关联成功」就消失。"""
    project, advance_result = _seed(db)
    _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()
    db.expire_all()

    entry = db.query(ProjectCostEntry).one()
    assert "暂称" in entry.notes
    assert "暂估" in entry.notes
    assert "待核" in entry.notes
    assert missing_pending_details(entry.notes, entry.entry_type) == []


def test_hardware_link_fills_standard_caveat_when_notes_short(db):
    """说明只写了一半时，系统补齐标准说明而不是拒绝——但要点本身不能被抹掉。"""
    project, advance_result = _seed(db)
    _hardware_entry(db, project, advance_result["entity_id"], notes="交换机一批，日期暂估，明细待核")
    db.commit()
    db.expire_all()

    entry = db.query(ProjectCostEntry).one()
    assert entry.notes.startswith("交换机一批，日期暂估，明细待核")
    assert "不代表已核实设备台数" in entry.notes


# ═══════════════════════════════════════════════════════════
# 2. 单笔结转：借 6401 / 贷 4001，只结这一行
# ═══════════════════════════════════════════════════════════

def test_hardware_entry_transfers_alone_by_entry_ids(db):
    """④ 结转后生产成本减少、营业成本增加各 5,387.00；按勾选只结这一行。"""
    project, advance_result = _seed(db)
    entry_result = _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()

    # 同项目再挂一笔普通外包成本：单笔结转不能把它一起结走
    other = dispatch(CreateProjectCostEntry(
        account_id=1, operator="user",
        data=ProjectCostEntryCreate(
            project_id=project.id,
            entry_type=ProjectCostEntryType.OUTSOURCE_SERVICES,
            amount=Decimal("1500.00"),
            entry_date=date(2026, 6, 28),
            channel="payable",
            withholding_tax_amount=Decimal("0"),
            notes="安装费",
        )), db)
    db.commit()
    db.expire_all()

    cost_before = _net_balance(db, PRODUCTION_COST)
    main_cost_before = _net_balance(db, MAIN_BUSINESS_COST)
    bank_before = _net_balance(db, BANK_DEPOSITS)

    transfer = _transfer(db, project, entry_ids=[entry_result["entity_id"]],
                         expected_amount=Decimal("5387.00"))
    db.commit()
    db.expire_all()

    batch = db.query(ProjectCostTransfer).one()
    assert transfer["entity_id"] == batch.id
    assert batch.amount_l1 == Decimal("5387.00")
    assert batch.entry_count == 1
    assert batch.status == "posted"

    # ④ 4001 减 5,387.00、6401 增 5,387.00（另一笔外包仍留在 4001）
    assert _net_balance(db, PRODUCTION_COST) == cost_before - Decimal("5387.00")
    assert _net_balance(db, MAIN_BUSINESS_COST) == main_cost_before + Decimal("5387.00")
    # 结转同样不碰银行
    assert _net_balance(db, BANK_DEPOSITS) == bank_before

    # 凭证形态：借 6401 / 贷 4001，金额 5,387.00
    move = db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value, source_id=batch.id,
        is_reversal=False).one()
    rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id == move.id).all()
    )
    assert {code: debit for code, debit, _ in rows if debit} == {MAIN_BUSINESS_COST: Decimal("5387.00")}
    assert {code: credit for code, _, credit in rows if credit} == {PRODUCTION_COST: Decimal("5387.00")}

    # 外包那笔仍未结转
    from commands.project_transfer_commands import get_unclosed_project_entries
    assert [e.id for e in get_unclosed_project_entries(db, 1, project.id)] == [other["entity_id"]]


def test_transfer_keeps_pending_details_on_batch(db):
    """结转批次备注必须带上待核说明：结转后行状态消失，说明不能跟着消失。"""
    project, advance_result = _seed(db)
    entry_result = _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()

    _transfer(db, project, entry_ids=[entry_result["entity_id"]], notes="6 月结转")
    db.commit()
    db.expire_all()

    batch = db.query(ProjectCostTransfer).one()
    assert batch.notes.startswith("6 月结转")
    assert PENDING_DETAILS_CAVEAT in batch.notes
    # 归集行自己的说明也还在
    entry = db.query(ProjectCostEntry).one()
    assert "待核" in entry.notes


# ═══════════════════════════════════════════════════════════
# 3. 重复提交与重复结转被阻止
# ═══════════════════════════════════════════════════════════

def test_duplicate_hardware_link_is_refused(db):
    """同一张垫付单只能关联一次：第二次被 PROJECT_COST_SOURCE_COLLECTED 拒绝。"""
    project, advance_result = _seed(db)
    _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()
    moves_after_first = db.query(AccountMove).count()

    with pytest.raises(BusinessError) as exc:
        _hardware_entry(db, project, advance_result["entity_id"])
    assert exc.value.code == ErrorCode.PROJECT_COST_SOURCE_COLLECTED
    db.rollback()
    db.expire_all()

    assert db.query(ProjectCostEntry).count() == 1
    assert db.query(AccountMove).count() == moves_after_first


def test_duplicate_hardware_link_via_idempotency_key_replays(db):
    """带幂等键重发：返回首次结果，不新增归集行、不二次过账。"""
    project, advance_result = _seed(db)
    first = _hardware_entry(db, project, advance_result["entity_id"], idempotency_key="hw-5387")
    db.commit()

    second = _hardware_entry(db, project, advance_result["entity_id"], idempotency_key="hw-5387")
    db.commit()
    db.expire_all()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True
    assert db.query(ProjectCostEntry).count() == 1


def test_duplicate_transfer_is_idempotent_or_refused(db):
    """重复结转同一行：同批重发幂等回原批次，不再生成第二张结转凭证。"""
    project, advance_result = _seed(db)
    entry_result = _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()

    first = _transfer(db, project, entry_ids=[entry_result["entity_id"]])
    db.commit()
    second = _transfer(db, project, entry_ids=[entry_result["entity_id"]])
    db.commit()
    db.expire_all()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True
    assert db.query(ProjectCostTransfer).count() == 1
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value).count() == 1


def test_whole_project_retransfer_after_single_entry_transfer_replays(db):
    """先单笔结转、再整项目结转：没有剩余未结转行，幂等回首次批次而不是空转。"""
    project, advance_result = _seed(db)
    entry_result = _hardware_entry(db, project, advance_result["entity_id"])
    db.commit()

    first = _transfer(db, project, entry_ids=[entry_result["entity_id"]])
    db.commit()
    second = _transfer(db, project)  # 不传 entry_ids = 整项目
    db.commit()
    db.expire_all()

    assert second["entity_id"] == first["entity_id"]
    assert db.query(ProjectCostTransfer).count() == 1
    assert _net_balance(db, PRODUCTION_COST) == Decimal("0.00")


# ═══════════════════════════════════════════════════════════
# 4. 入口形状：不许借用外包服务/人工，不许自己过账
# ═══════════════════════════════════════════════════════════

def test_hardware_entry_requires_an_existing_advance(db):
    """无票硬件不许自己过账：不传 personal_advance_id 直接拒绝。"""
    ensure_default_account(db, account_id=1)
    project = _project(db)
    db.commit()

    with pytest.raises(BusinessError) as exc:
        _hardware_entry(db, project, None, personal_advance_id=None,
                        amount=Decimal("5387.00"), channel="payable")
    assert exc.value.code == ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID
    db.rollback()


def test_hardware_entry_rejects_channel_and_partner(db):
    """贷方通道 / 付款对象 / 代扣个税 / 用工性质都不属于这条线，传了就拒绝。"""
    project, advance_result = _seed(db)

    # 四类非法入参共用一个错误码，只断 code 时任一条守卫缺失、或被别的守卫
    # 顺带拒绝都仍然绿；这里再钉 field_label 关键词，让每类能独立定位
    for overrides, label, keyword in (
        ({"channel": "payable"}, "channel", "channel="),
        ({"partner_id": 1, "partner_type": "supplier"}, "partner", "partner_id"),
        ({"withholding_tax_amount": Decimal("10.00")}, "withholding",
         "withholding_tax_amount"),
        ({"labor_engagement": "一次性劳务"}, "labor", "labor_engagement"),
    ):
        with pytest.raises(BusinessError) as exc:
            _hardware_entry(db, project, advance_result["entity_id"], **overrides)
        assert exc.value.code == ErrorCode.PROJECT_HARDWARE_ENTRY_INVALID, label
        assert keyword in str(exc.value.data), f"{label}: {exc.value.data}"
        db.rollback()


def test_hardware_entry_requires_caveat_notes(db):
    """说明缺要点时拒绝并点名缺哪几项，而不是替用户写一句看起来完整的默认值。"""
    project, advance_result = _seed(db)

    with pytest.raises(BusinessError) as exc:
        _hardware_entry(db, project, advance_result["entity_id"], notes="")
    assert exc.value.code == ErrorCode.PROJECT_HARDWARE_NOTE_REQUIRED
    assert "暂称" in str(exc.value.data.get("missing_fields", ""))
    db.rollback()


def test_outsource_and_labor_types_do_not_carry_pending_details(db):
    """反向判据：外包服务/人工行不受这条线约束，说明仍按调用方原文落库。"""
    ensure_default_account(db, account_id=1)
    project = _project(db)
    db.commit()

    result = dispatch(CreateProjectCostEntry(
        account_id=1, operator="user",
        data=ProjectCostEntryCreate(
            project_id=project.id,
            entry_type=ProjectCostEntryType.OUTSOURCE_SERVICES,
            amount=Decimal("1500.00"),
            entry_date=date(2026, 6, 10),
            channel="payable",
            withholding_tax_amount=Decimal("0"),
            notes="外包安装",
        )), db)
    db.commit()
    db.expire_all()

    entry = db.query(ProjectCostEntry).filter_by(id=result["entity_id"]).one()
    assert entry.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES
    assert entry.notes == "外包安装"
    assert result["data"]["pending_details"] is False


def test_hardware_entry_refuses_advance_from_other_ledger(db):
    """跨账本引用照样拒绝：垫付单必须在本账本内。"""
    project, advance_result = _seed(db)
    advance = db.query(PersonalAdvance).filter_by(id=advance_result["entity_id"]).one()
    advance.account_id = 2
    db.commit()

    with pytest.raises(BusinessError) as exc:
        _hardware_entry(db, project, advance_result["entity_id"])
    assert exc.value.code == ErrorCode.PROJECT_ADVANCE_NOT_COLLECTABLE
    db.rollback()

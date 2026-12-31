"""月结前置「未结转项目」提示单元测试（#168 第二片，ADR-0007 / 设计 §11 BR-12）

拍板口径：月结**不做**自动项目结转，只做前置提示——存在尚未结转到 6401 的
项目归集成本时，月结被阻断在"需确认"这一步（MONTH_END_CONFIRM_REQUIRED，
复用既有确认通道）；用户确认后（require_confirm=False）月结照常完成，
且不得生成任何 6401/4001 结转凭证。

覆盖:
  1. 有未结转归集行 → 月结返回提示（项目名 + 未结转金额合计）且阻断在"需确认"步，
     阻断发生在任何计提写库之前
  2. 确认后（require_confirm=False）月结照常完成，结果携带提示项，
     且没有生成任何贷记 4001 的结转分录（拍板红线断言）
  3. 无未结转项目（无归集行 / 归集行存在但 4001 期末借方余额为 0）→ 不出现该提示
  4. 提示文案金额逐项目可核对（行金额合计，非估算）

（4001 不进损益结转清单已由 tests/unit/test_engine_period_close.py 的
test_production_cost_not_in_pnl_close_lists 与
test_production_cost_balance_survives_period_close 双重锁住，此处不重复。）
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
from account_codes import PRODUCTION_COST
from commands.base import dispatch
from commands.project_transfer_commands import TransferProjectCost
from enums import ProjectCostEntryType, ProjectStatus
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from commands.month_end import MonthEndClose, collect_unclosed_project_costs
from schemas.project import ProjectCostTransferCreate
from tests.factories import ensure_default_account
from tests.unit.test_engine_period_close import net_balance, post_manual_move


db = command_fixtures.signed_db


def make_project(db, name, status=ProjectStatus.ACTIVE):
    project = models.Project(account_id=1, name=name, status=status)
    db.add(project)
    db.flush()
    return project


def make_entry(db, project, amount):
    """造一条领料归集行。

    领料行在真实链路里必然挂着一张已过账的 PROJECT_ISSUE 凭证（voucher_ref），
    结转前置检查按那张凭证认业务日；只造归集行而不造凭证，等于造了一条
    生产上不存在的行，检查会（正确地）拒绝结转。
    """
    move = AccountMove(
        ledger_id=_ledger_id(db), move_type="project_issue",
        source_type=EntityType.PROJECT_ISSUE.value, source_id=project.id,
        date_l1=datetime(2026, 6, 10), state="posted", amount_total_l2=Decimal(amount),
    )
    db.add(move)
    db.flush()
    entry = models.ProjectCostEntry(
        account_id=1, project_id=project.id,
        entry_type=ProjectCostEntryType.ISSUE_MATERIALS,
        amount_l1=Decimal(amount), voucher_ref=move.id,
        source_type=EntityType.PROJECT_ISSUE.value,
    )
    db.add(entry)
    db.flush()
    return entry


def _ledger_id(db):
    from finance_integration import get_existing_ledger_id
    return get_existing_ledger_id(db, 1)


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


def seed_unclosed_projects(db, ledger):
    """两个项目的归集行合计 7,087.00 元，4001 借方同额挂账，均未结转 6401。"""
    p1 = make_project(db, "联通园区弱电柜改造")
    make_entry(db, p1, "5000.00")
    make_entry(db, p1, "587.00")
    p2 = make_project(db, "厂区监控线路迁移")
    make_entry(db, p2, "1500.00")
    post_manual_move(db, ledger.id, [
        (PRODUCTION_COST, Decimal("7087.00"), Decimal("0")),
    ], datetime(2026, 6, 20))
    db.commit()
    return p1, p2


class TestUnclosedProjectPrompt:
    def test_prompt_blocks_month_end_at_confirm_step(self, db, ledger):
        """①有未结转归集行：月结被阻断在"需确认"，提示项携带可核对数字，且未发生任何计提写库。"""
        seed_unclosed_projects(db, ledger)
        before = db.query(AccountMove).count()  # 布景凭证（领料凭证 + 4001 挂账）数

        cmd = MonthEndClose(account_id=1, operator="user", period="2026-06", require_confirm=True)
        with pytest.raises(BusinessError) as exc:
            dispatch(cmd, db)

        err = exc.value
        assert err.code is ErrorCode.MONTH_END_CONFIRM_REQUIRED
        assert err.action.value == "user_confirm"
        msg = err.data["user_message"]
        assert "联通园区弱电柜改造" in msg and "5,587.00" in msg
        assert "厂区监控线路迁移" in msg and "1,500.00" in msg
        assert "7,087.00" in msg  # 未结转合计与 4001 期末借方余额都在文案里
        assert err.data["require_confirm"] is True
        assert err.data["unclosed_projects"]["total_unclosed"] == 7087.0
        assert err.data["unclosed_projects"]["production_cost_balance"] == 7087.0
        # 阻断在任何写库之前：没有计提/折旧/结转凭证（凭证数与布景后完全一致）
        assert db.query(AccountMove).count() == before
        db.rollback()

    def test_confirmed_month_end_completes_without_project_transfer(self, db, ledger):
        """②确认后月结照常完成；结果携带提示项；未生成任何贷记 4001 的结转分录（红线）。"""
        seed_unclosed_projects(db, ledger)

        cmd = MonthEndClose(account_id=1, operator="user", period="2026-06",
                            require_confirm=False)
        result = dispatch(cmd, db)

        assert result["status"] == "ok"
        unclosed = result["unclosed_projects"]
        assert unclosed and any("尚未结转到 6401 主营业务成本" in w for w in unclosed["warnings"])
        # 红线：没有任何项目结转——4001 子科目累计贷方仍为 0，借方余额原样滞留 BS 存货类
        credit_4001 = sum(
            (ln.credit_l2 or Decimal("0"))
            for ln in db.query(AccountMoveLine).join(
                LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
            ).filter(LedgerAccount.code.like(f"{PRODUCTION_COST}%")).all()
        )
        assert credit_4001 == Decimal("0")
        assert net_balance(db, ledger.id, PRODUCTION_COST) == Decimal("7087.00")

    def test_no_prompt_when_no_unclosed_entries(self, db, ledger):
        """③a无归集行（空台账）：不出现该提示，require_confirm=True 也不阻断（防空库永真）。"""
        cmd = MonthEndClose(account_id=1, operator="user", period="2026-06", require_confirm=True)
        result = dispatch(cmd, db)
        assert result["unclosed_projects"] is None

    def test_no_prompt_when_production_cost_balance_zero(self, db, ledger):
        """③b归集行存在但 4001 期末借方余额为 0：判据不成立，不出现该提示。"""
        p = make_project(db, "已结转样例项目")
        make_entry(db, p, "1200.00")
        db.commit()
        assert collect_unclosed_project_costs(db, 1, "2026-06") is None

        cmd = MonthEndClose(account_id=1, operator="user", period="2026-06", require_confirm=True)
        result = dispatch(cmd, db)
        assert result["unclosed_projects"] is None


class TestPrecheckDetails:
    def test_warning_text_numbers_are_per_project_truth(self, db, ledger):
        """提示金额逐项目取归集行合计（真相源），并给出 4001 期末借方余额供核对。"""
        seed_unclosed_projects(db, ledger)
        # 4001 再挂一笔非月结期的历史余额，验证"期末借方余额"按 close_dt 截断口径
        post_manual_move(db, ledger.id, [
            (PRODUCTION_COST, Decimal("300.00"), Decimal("0")),
        ], datetime(2026, 5, 31))
        db.commit()

        unclosed = collect_unclosed_project_costs(db, 1, "2026-06")
        assert [i["project_name"] for i in unclosed["items"]] == ["联通园区弱电柜改造", "厂区监控线路迁移"]
        assert unclosed["items"][0]["unclosed_amount"] == 5587.00
        assert unclosed["items"][0]["entry_count"] == 2
        assert unclosed["items"][1]["unclosed_amount"] == 1500.00
        assert unclosed["total_unclosed"] == 7087.00
        assert unclosed["production_cost_balance"] == 7387.00
        # 合计行的数字钉按前缀定位（P1-2 后 warnings 末尾追加了口径说明行，索引不钉）
        assert any(w.startswith("未结转项目成本合计 7,087.00 元")
                   for w in unclosed["warnings"])

    def test_zero_amount_project_not_listed(self, db, ledger):
        """归集行金额为 0 的项目不进提示项（≥Q2 才算未结转），全零时整体不提示。"""
        p = make_project(db, "零金额项目")
        make_entry(db, p, "0.00")
        post_manual_move(db, ledger.id, [
            (PRODUCTION_COST, Decimal("50.00"), Decimal("0")),
        ], datetime(2026, 6, 10))
        db.commit()
        assert collect_unclosed_project_costs(db, 1, "2026-06") is None


def collect_cost(db, project, amount):
    """结转场景通过实际归集命令生成原始来源和 4001 借方。"""
    from commands.project_commands import CreateProjectCostEntry
    from enums import ProjectCostChannel
    from schemas.project import ProjectCostEntryCreate

    return dispatch(CreateProjectCostEntry(
        account_id=1, operator="user", data=ProjectCostEntryCreate(
            project_id=project.id, entry_type=ProjectCostEntryType.OUTSOURCE_SERVICES,
            amount=Decimal(amount), entry_date=date(2026, 6, 10),
            channel=ProjectCostChannel.PAYABLE, withholding_tax_amount=Decimal("0"),
        )), db)


def _transfer_project(db, project_id):
    dispatch(TransferProjectCost(account_id=1, data=ProjectCostTransferCreate(
        project_id=project_id, transfer_date=date(2026, 6, 30)), operator="user"), db)
    db.commit()
    db.expire_all()


class TestRowLevelTransferFilter:
    """#166 落地后月结提示改按行级过滤：只算未结转归集行（红冲批次不计）。"""

    def test_fully_transferred_project_excluded_but_in_progress_remains(self, db, ledger):
        """一个项目整项目结转完后被剔除，另一未完工项目仍按剩余未结转行金额提示。"""
        p1 = make_project(db, "已完工项目")
        collect_cost(db, p1, "5000.00")
        collect_cost(db, p1, "587.00")
        p2 = make_project(db, "在建项目")
        collect_cost(db, p2, "1500.00")
        # 4001 借方挂 p1(5587)+p2(1500)=7087
        db.commit()

        before = collect_unclosed_project_costs(db, 1, "2026-06")
        assert {i["project_id"] for i in before["items"]} == {p1.id, p2.id}

        _transfer_project(db, p1.id)  # 借 6401/贷 4001 结转 p1 全部行，4001 剩 1500

        after = collect_unclosed_project_costs(db, 1, "2026-06")
        # p1 全部行已结转 → 行级过滤剔除；只剩 p2 的那一行，金额=那一行 1500
        assert [i["project_id"] for i in after["items"]] == [p2.id]
        assert after["items"][0]["unclosed_amount"] == 1500.00
        assert after["items"][0]["entry_count"] == 1
        assert after["total_unclosed"] == 1500.00
        assert after["production_cost_balance"] == 1500.00

    def test_all_entries_transferred_month_end_no_longer_blocks(self, db, ledger):
        """全部归集行结转完：collect 返回 None，月结 require_confirm=True 不再被未结转阻断。"""
        p = make_project(db, "唯一项目")
        collect_cost(db, p, "2000.00")
        db.commit()

        _transfer_project(db, p.id)
        assert collect_unclosed_project_costs(db, 1, "2026-06") is None

    def test_reverse_transfer_restores_unclosed_prompt(self, db, ledger):
        """红冲结转批次后归集行重新未结转，月结提示金额回到那一行（行级过滤对称）。"""
        from commands.project_transfer_commands import ReverseProjectCostTransfer
        from schemas.project import ProjectCostTransferReverse

        p = make_project(db, "红冲样例项目")
        collect_cost(db, p, "4000.00")
        db.commit()

        _transfer_project(db, p.id)
        assert collect_unclosed_project_costs(db, 1, "2026-06") is None

        from models import ProjectCostTransfer
        batch = db.query(ProjectCostTransfer).filter_by(project_id=p.id).one()
        dispatch(ReverseProjectCostTransfer(account_id=1, data=ProjectCostTransferReverse(
            transfer_id=batch.id), operator="user"), db)
        db.commit()
        db.expire_all()

        restored = collect_unclosed_project_costs(db, 1, "2026-06")
        assert restored is not None
        assert restored["total_unclosed"] == 4000.00
        assert restored["items"][0]["unclosed_amount"] == 4000.00

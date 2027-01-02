"""月结预检（只读 preview/precheck）命令层测试（P0-3 + P1-2）。

判据：
  1. preview 是纯读函数——前后逐表断言无变化（HTTP 层全量回归在
     tests/integration/test_month_end_close_preview_http.py，这里锁命令层）。
  2. 资格待核：small_micro_unconfirmed=True 时 preview 仍可读（不抛异常），
     非零 delta 参考值阻断，零 delta 不新增计提/冲回仍显示待核；
     判定取 IncomeTaxResult.postable，不在这里另判优惠。
  3. 预计损益结转与执行同源：预检 items 与 PeriodCloseEngine.execute 实际
     过账的凭证行一一对应（科目/方向/金额），12 月 year_close 金额一致。
  4. 银行对账状态：与执行前置共用 read_bank_reconciliation_status。未建调节表
     = 未对账（state=not_started、all_confirmed=False）但不阻断；有表未确认
     才阻断；无账户 no_accounts；读取失败 unavailable 且不填 all_confirmed=True。
  5. 总账未初始化等异常账态：返回阻断项而不是抛异常。
  6. 未结转项目 → 阻断项 + unclosed_projects 沿用 collect_unclosed_project_costs
     现有形态。
  7. P1-2：warnings 文案钉关键口径词（月结确认不自动结转/不改用工性质/
     两套校验分离/4001 留存/当期利润未含成本/require_confirm=False/不强选性质）。
  8. 展示与权限分开：closed_state 取 is_period_closed 唯一判据，can_close 只由
     阻断项决定；已月结不影响资料待核，资料待核也不冒充已月结。
  9. 待核事项汇总：只汇总已结构化来源（pending 收件/用工性质待核/待分配偿还/
     银行未完成/未结转成本），金额未知留 None 不填 0，查询失败整体报错。
"""
import re
from datetime import datetime
from decimal import Decimal

import pytest
from test_support.period_source import explicit_test_period_id
from test_support import command_session as command_fixtures

import models
import models_bank
from account_codes import MAIN_BUSINESS_INCOME, PRODUCTION_COST
from commands.base import dispatch
from commands.month_end import collect_unclosed_project_costs
from commands.month_end_preview import preview_month_close
from enums import ProjectCostEntryType, ProjectStatus
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import (
    clear_qualification_facts,
    ensure_default_account,
    seed_qualification_fact,
)
from tests.unit.test_engine_period_close import post_manual_move

PERIOD = "2026-06"


db = command_fixtures.command_session


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    from test_support.command_session import signed_in
    with signed_in(db, 1):
        yield db.query(Ledger).filter(Ledger.code == "test").one()


def seed_unclosed_200(db, ledger):
    """200 元项目归集场景：一个项目一笔 200.00 归集行 + 4001 借方同额挂账。"""
    project = models.Project(account_id=1, name="200元临时工项目",
                             status=ProjectStatus.ACTIVE)
    db.add(project)
    db.flush()
    db.add(models.ProjectCostEntry(
        account_id=1, project_id=project.id,
        entry_type=ProjectCostEntryType.ISSUE_MATERIALS,
        amount_l1=Decimal("200.00"),
    ))
    post_manual_move(db, ledger.id, [
        (PRODUCTION_COST, Decimal("200.00"), Decimal("0")),
    ], datetime(2026, 6, 20))
    db.commit()
    return project


def _table_snapshot(db):
    """逐表快照：preview 前后必须完全一致（只读红线）。"""
    lines = db.query(AccountMoveLine).all()
    return {
        "moves": db.query(AccountMove).count(),
        "move_sources": sorted(r[0] for r in db.query(AccountMove.source_type).distinct()),
        "lines": len(lines),
        "line_debit_sum": sum((ln.debit_l2 or Decimal("0") for ln in lines), Decimal("0")),
        "line_credit_sum": sum((ln.credit_l2 or Decimal("0") for ln in lines), Decimal("0")),
        "projects": [(p.id, p.name, p.status) for p in db.query(models.Project)],
        "entries": [(e.id, e.project_id, e.entry_type, str(e.amount_l1))
                    for e in db.query(models.ProjectCostEntry)],
        "bank_recs": [(r.id, r.period, r.status) for r in db.query(models_bank.BankReconciliation)],
        "op_logs": db.query(models.OperationLog).count(),
    }


class TestReadOnlyContract:
    def test_preview_changes_no_tables(self, db, ledger):
        """①preview 前后逐表断言无变化：凭证/分录/项目/归集行/调节表/操作日志。"""
        seed_unclosed_200(db, ledger)
        before = _table_snapshot(db)

        result = preview_month_close(db, 1, PERIOD)

        db.expire_all()
        assert _table_snapshot(db) == before
        assert result["readonly"] is True
        assert result["period"] == PERIOD
        assert {"can_close", "blockers", "qualification", "projected_income_tax",
                "projected_pnl_carry", "unclosed_projects", "bank_reconciliation",
                "sources"} <= set(result)

    def test_missing_ledger_returns_blocker_not_exception(self, db):
        """⑤总账未初始化（账本都没有）：预检仍可读，阻断项进清单而不是抛异常。"""
        result = preview_month_close(db, 99, PERIOD)  # account 99 不存在
        assert result["can_close"] is False
        codes = [b["code"] for b in result["blockers"]]
        # 所得税预计与损益结转沿用 VALIDATION_ERROR；月结放行核对阻断用专用码 OBSERVATION_BLOCKED
        # （#485 起放行核对把业务核对读取失败列为阻断并写明原因）
        assert codes == [
            "VALIDATION_ERROR", "VALIDATION_ERROR", "OBSERVATION_BLOCKED"], codes
        messages = "；".join(b["message"] for b in result["blockers"])
        assert "总账未初始化" in messages
        release_blocker = next(
            b for b in result["blockers"]
            if b.get("condition") == "key_fact_missing_or_read_failure")
        assert release_blocker["enforced"] is True
        assert "读取失败" in release_blocker["message"]
        assert result["projected_pnl_carry"]["items"] == []
        assert result["projected_income_tax"]["postable"] is False

    def test_every_blocker_has_code_message_source(self, db, ledger):
        """阻断项三件套：code/message/source 齐全，且 source 能定位到具体实现。

        原来只断 `source` 非空，`source="x"` 也算过——那不叫「可回查」。
        这里钉住 source 必须指到具体函数（与同文件其他阻断项的写法一致）。
        """
        seed_unclosed_200(db, ledger)
        result = preview_month_close(db, 1, PERIOD)
        assert result["blockers"], "有未结转项目时必须有阻断项"
        for blocker in result["blockers"]:
            assert blocker["code"], blocker
            assert blocker["message"], blocker
            # 来源必须可回查：带模块/函数限定名，不是随便一个非空串
            source = blocker["source"]
            assert source, blocker
            assert "." in source, f"来源应指到模块.函数，实际 {source!r}"

    def test_no_schema_database_degrades_to_blocker_package(self, db):
        """极端异常账态（连表都没有）：预检降级为阻断包，不抛异常、仍可读。"""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        with Session(create_engine("sqlite:///:memory:")) as empty:
            result = preview_month_close(empty, 1, PERIOD)

        assert result["readonly"] is True
        assert result["can_close"] is False
        assert result["blockers"], "无 schema 时必须有阻断项而不是抛异常"
        assert result["projected_income_tax"]["postable"] is False
        assert result["projected_pnl_carry"]["items"] == []
        assert result["unclosed_projects"] is None
        assert {"period", "account_id", "blockers", "qualification",
                "projected_income_tax", "projected_pnl_carry",
                "unclosed_projects", "bank_reconciliation", "sources"} <= set(result)
        # Error-AP1：降级说明只写中文原因，不把 SQLAlchemy/SQLite 英文异常带进用户文案
        assert all("no such table" not in b["message"] for b in result["blockers"])
        assert all("OperationalError" not in b["message"] for b in result["blockers"])


class TestQualificationAndProjectedTax:
    def _unset_small_micro_facts(self, db):
        """清空属期资格事实 → 待核（P0-2 接线：资格真相是事实行，不是 Account 值）。"""
        clear_qualification_facts(db, 1)

    def _seed_revenue(self, db, ledger, amount="1000.00"):
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal(amount)),
        ], datetime(2026, 6, 10))
        db.commit()

    def test_pending_qualification_blocks_and_marks_delta_reference(self, db, ledger):
        """②资格待核：200 + can_close=False + 资格阻断项 + delta 参考值不可过账。"""
        self._unset_small_micro_facts(db)
        self._seed_revenue(db, ledger)

        result = preview_month_close(db, 1, PERIOD)

        assert result["can_close"] is False
        qualification = result["qualification"]
        assert qualification["small_micro_unconfirmed"] is True
        assert qualification["status"] == "unconfirmed"
        assert set(qualification["missing_fields"]) == \
            {"从业人数", "资产总额", "行业限制判定"}
        assert "参考值" in qualification["note"]
        assert "不可过账" in qualification["note"]

        projected = result["projected_income_tax"]
        assert projected["postable"] is False
        assert projected["delta"] == projected["target"] - projected["posted"]
        assert projected["profit"] == 1000.0

        blocker = next(b for b in result["blockers"]
                       if b["code"] == "INCOME_TAX_QUALIFICATION_PENDING")
        assert "从业人数" in blocker["message"] or "小微资格" in blocker["message"]
        assert "IncomeTaxEngine" in blocker["source"]

    def test_pending_qualification_zero_delta_uses_engine_postable(self, db, ledger):
        self._unset_small_micro_facts(db)
        result = preview_month_close(db, 1, PERIOD)
        assert result["qualification"]["small_micro_unconfirmed"] is True
        assert result["qualification"]["status"] == "unconfirmed"
        assert result["projected_income_tax"]["delta"] == 0
        assert result["projected_income_tax"]["postable"] is True
        assert "待核" in result["qualification"]["note"]
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING" for b in result["blockers"])

    def test_zero_delta_pending_qualification_does_not_bypass_bank_gate(self, db, ledger):
        self._unset_small_micro_facts(db)
        bank = models.BankAccount(account_id=1, bank_name="虚构未确认对账银行",
                                  account_number="QUAL-ZERO-BANK", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        db.add(models_bank.BankReconciliation(bank_account_id=bank.id, account_id=1,
                                               period=PERIOD, status="matching"))
        db.commit()
        result = preview_month_close(db, 1, PERIOD)
        assert result["qualification"]["status"] == "unconfirmed"
        assert result["projected_income_tax"]["delta"] == 0
        assert result["projected_income_tax"]["postable"] is True
        assert result["can_close"] is False
        assert result["bank_reconciliation"]["blocking"] is True
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING" for b in result["blockers"])

    def test_confirmed_qualification_does_not_block(self, db, ledger):
        """资格事实齐备（2026 Q2 预缴口径已核实符合）：资格不阻断，delta 可过账。"""
        clear_qualification_facts(db, 1)
        seed_qualification_fact(db, 1, caliber="prepayment", year=2026, quarter=2)
        self._seed_revenue(db, ledger)

        result = preview_month_close(db, 1, PERIOD)

        assert result["qualification"]["status"] == "confirmed"
        assert result["qualification"]["qualification_status"] == "qualified"
        assert result["qualification"]["small_micro_unconfirmed"] is False
        assert result["projected_income_tax"]["postable"] is True
        assert not any(b["code"] == "INCOME_TAX_QUALIFICATION_PENDING"
                       for b in result["blockers"])


class TestProjectedPnlCarry:
    def _executed_lines(self, db, ledger_id):
        """取 PeriodCloseEngine.execute 刚过账的 period_close 凭证行。"""
        move = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == "period_close",
        ).one()
        rows = db.query(
            LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2
        ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
            AccountMoveLine.move_id == move.id).all()
        return {(code, float(debit or 0), float(credit or 0)) for code, debit, credit in rows}

    def test_projection_matches_period_close_execution(self, db, ledger):
        """③预检 items 与真实结转执行（execute 过账行）科目/方向/金额一一对应。"""
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("5000.00")),
        ], datetime(2026, 6, 10))
        post_manual_move(db, ledger.id, [
            (PRODUCTION_COST, Decimal("0"), Decimal("0")),
        ], datetime(2026, 6, 10))  # 4001 布景：确认不在损益结转清单里
        db.commit()

        preview = preview_month_close(db, 1, PERIOD)
        items = {(i["code"], i["amount"], i["direction"])
                 for i in preview["projected_pnl_carry"]["items"]}
        # 预检只读：损益科目余额原样
        assert ("6001", 5000.0, "debit") in items
        assert not any(code.startswith("4001") for code, _, _ in items)
        assert preview["projected_pnl_carry"]["net_profit"] == 5000.0
        assert preview["projected_pnl_carry"]["year_end"] is False

        # 执行真实结转（测试库允许写），凭证行必须与预检 items 一一对应
        from engine_period_close import PeriodCloseEngine
        result = PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))
        assert result["status"] == "ok"
        executed = self._executed_lines(db, ledger.id)
        executed_normalized = {
            (code, (debit or credit), "debit" if debit > 0 else "credit")
            for code, debit, credit in executed if debit > 0 or credit > 0
        }
        assert items == executed_normalized

    def test_december_year_end_transfer_projected(self, db, ledger):
        """12 月：year_end=True，预计 4103→4104 金额与 execute 实际年结一致。"""
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("10000.00")),
        ], datetime(2026, 1, 10))
        db.commit()

        preview = preview_month_close(db, 1, "2026-12")
        carry = preview["projected_pnl_carry"]
        assert carry["year_end"] is True
        assert carry["year_end_transfer"] == 10000.0

        from engine_period_close import PeriodCloseEngine
        result = PeriodCloseEngine(db).execute(1, "2026-12", account_period_id=explicit_test_period_id(db, 1, "2026-12"))
        assert result["year_close"]["transferred"] == 10000.0

    def test_already_closed_period_flagged(self, db, ledger):
        """已结转属期：预检如实标注 already_closed，不伪装成还能再结转。"""
        from engine_period_close import PeriodCloseEngine
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("800.00")),
        ], datetime(2026, 6, 10))
        db.commit()
        assert PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))["status"] == "ok"

        preview = preview_month_close(db, 1, PERIOD)
        assert preview["projected_pnl_carry"]["already_closed"] is True
        assert preview["projected_pnl_carry"]["items"] == []


class TestBankReconciliationBlocker:
    def _make_bank_account(self, db):
        ba = models.BankAccount(account_id=1, bank_name="测试银行",
                                account_number="622200001", balance_l4=Decimal("0"))
        db.add(ba)
        db.flush()
        return ba

    def test_draft_reconciliation_blocks(self, db, ledger):
        """③银行对账未确认 → 阻断项，且与 handle 前置同一口径。

        「同一口径」要真调 handle 才能证：预检说阻断、月结命令也说阻断，
        才算两处一致。只断预检一侧时，handle 那侧的口径漂移看不出来。
        """
        from commands.month_end import MonthEndClose
        from errors import BusinessError, ErrorCode

        ba = self._make_bank_account(db)
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="draft"))
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        assert result["bank_reconciliation"]["all_confirmed"] is False
        assert result["bank_reconciliation"]["state"] == "unconfirmed"
        assert result["bank_reconciliation"]["blocking"] is True
        blocker = next(b for b in result["blockers"] if "银行对账" in b["message"])
        assert blocker["code"] == "VALIDATION_ERROR"
        assert "测试银行" in blocker["message"]
        assert "draft" in blocker["message"]
        assert result["can_close"] is False

        # handle 侧对照：同一份数据下月结命令也必须以同一错误码拒绝
        with pytest.raises(BusinessError) as failure:
            dispatch(
                MonthEndClose(account_id=1, operator="user", period=PERIOD,
                              require_confirm=False), db)
        assert failure.value.code is ErrorCode.MONTH_END_PRECHECK_FAILED
        assert "银行对账未完成" in failure.value.data["details"]

    def test_no_reconciliation_row_is_not_started_not_confirmed(self, db, ledger):
        """未建调节表 = 未对账：all_confirmed=False、state=not_started，但不阻断执行。

        在独立合成账上同时验证预检和实际关账。
        """
        from commands.month_end import MonthEndClose
        self._make_bank_account(db)
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        # 阻断项为空时 any() 恒假：先钉住该账户真的进了评估清单（items 非空），
        # 否则「没有阻断项」可能只是根本没扫到银行账户。
        assert "blockers" in result, result
        bank = result["bank_reconciliation"]
        assert [item["bank_name"] for item in bank["items"]] == ["测试银行"], bank
        assert bank["state"] == "not_started"
        assert bank["all_confirmed"] is False, "没有调节表不得显示全部已确认"
        assert bank["blocking"] is False, "未开始对账不改变既有执行门禁"
        assert bank["items"][0]["state"] == "not_started"
        assert bank["items"][0]["confirmed"] is False
        assert bank["items"][0]["status"] is None
        assert not any("银行对账" in b["message"] for b in result["blockers"])
        # 展示状态与执行权限分开：未对账不冒充已完成，也不新增硬阻断
        assert result["can_close"] is True

        # 在独立测试库真关账，明确核实未建表不会阻断。
        closed = dispatch(MonthEndClose(
            account_id=1, operator="user", period=PERIOD, require_confirm=False,
        ), db)
        assert closed["status"] == "ok"

    def test_confirmed_reconciliation_does_not_block(self, db, ledger):
        ba = self._make_bank_account(db)
        from services.reconciliation_inputs import digest, freeze_inputs
        from utils.period import period_bounds

        start, end = period_bounds(PERIOD)
        statement = models_bank.BankStatement(
            account_id=1, bank_account_id=ba.id, period_start=start, period_end=end,
            opening_balance_l1=Decimal("0"), closing_balance_l1=Decimal("0"),
            basis_source_type="screenshot", basis_source_detail="合成空户六月银行月结单",
            basis_confirmed=True, operator="user",
        )
        db.add(statement)
        db.flush()
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="confirmed",
            book_balance_l4=Decimal("0"), statement_id=statement.id,
            seed_fingerprint=digest([]), seed_payload=freeze_inputs([], []),
        ))
        db.commit()

        result = preview_month_close(db, 1, PERIOD)
        bank = result["bank_reconciliation"]
        assert bank["state"] == "confirmed"
        assert bank["all_confirmed"] is True
        assert bank["items"][0]["state"] == "confirmed"
        assert not any("银行对账" in b["message"] for b in result["blockers"])

    def test_no_bank_account_is_no_accounts_state(self, db, ledger):
        """无适用账户：独立取值 no_accounts，不靠余额为零推断，也不说"已对账"。"""
        result = preview_month_close(db, 1, PERIOD)
        bank = result["bank_reconciliation"]
        assert bank["state"] == "no_accounts"
        assert bank["all_confirmed"] is False
        assert bank["blocking"] is False
        assert bank["items"] == []

    def test_unreadable_bank_state_is_unavailable_not_confirmed(self, db, ledger, monkeypatch):
        """读取失败 → unavailable + all_confirmed=False，不能填 True 冒充已对账。"""
        import commands.month_end_precheck as preview_mod

        def boom(db_, account_id, period):
            raise RuntimeError("模拟调节表读取失败")

        monkeypatch.setattr(preview_mod, "read_bank_reconciliation_status", boom)

        result = preview_month_close(db, 1, PERIOD)

        bank = result["bank_reconciliation"]
        assert bank["state"] == "unavailable"
        assert bank["all_confirmed"] is False
        assert bank["items"] == []
        assert result["can_close"] is False
        assert any("银行对账状态读取失败" in b["message"] for b in result["blockers"])
        # Error-AP1：异常原文只进日志，不进用户可见的说明与阻断文案
        assert "模拟调节表读取失败" not in bank["note"]
        assert all("模拟调节表读取失败" not in b["message"] for b in result["blockers"])

    def test_月结执行前置读取失败不暴露异常原文(self, db, ledger, monkeypatch):
        """assert_bank_reconciliation_ready 读取失败：阻断并给中文原因，异常原文只进日志。"""
        import commands.month_end as month_end_mod
        from commands.month_end import assert_bank_reconciliation_ready
        from errors import BusinessError

        def boom(db_, account_id, period):
            raise RuntimeError("内部异常细节 boom")

        monkeypatch.setattr(month_end_mod, "read_bank_reconciliation_status", boom)

        with pytest.raises(BusinessError) as exc:
            assert_bank_reconciliation_ready(db, 1, PERIOD)
        details = exc.value.data["details"]
        assert "银行对账状态读取失败" in details
        assert "内部异常细节 boom" not in details
        assert "RuntimeError" not in details


class TestUnclosedProjectsBlocker:
    def test_unclosed_projects_block_with_existing_shape(self, db, ledger):
        """④未结转项目 → 阻断项，unclosed_projects 形态与 collect 函数完全一致。"""
        seed_unclosed_200(db, ledger)

        result = preview_month_close(db, 1, PERIOD)

        assert result["can_close"] is False
        blocker = next(b for b in result["blockers"]
                       if b["code"] == "MONTH_END_CONFIRM_REQUIRED")
        assert "collect_unclosed_project_costs" in blocker["source"]

        direct = collect_unclosed_project_costs(db, 1, PERIOD)
        assert result["unclosed_projects"] == direct
        assert result["unclosed_projects"]["total_unclosed"] == 200.0
        assert result["unclosed_projects"]["items"][0]["project_name"] == "200元临时工项目"
        assert set(result["unclosed_projects"]["items"][0]) == {
            "project_id", "project_name", "entry_count", "unclosed_amount"}

    def test_no_unclosed_no_blocker(self, db, ledger):
        result = preview_month_close(db, 1, PERIOD)
        assert result["unclosed_projects"] is None
        assert not any(b["code"] == "MONTH_END_CONFIRM_REQUIRED"
                       for b in result["blockers"])


class TestP12WarningCopy:
    """P1-2：未结转项目确认与人工成本结转是两套校验，提示钉关键口径词（防回退）。"""

    def test_warnings_carry_p1_2_key_phrases(self, db, ledger):
        seed_unclosed_200(db, ledger)

        result = collect_unclosed_project_costs(db, 1, PERIOD)

        text = "；".join(result["warnings"])
        # 去掉 `warnings[-1].startswith(...) or ...` 那半句：
        # `[-1]` 命中的元素必然也被 any(...) 命中，前半句是死判据；
        # 且 warnings 为空时 `[-1]` 会先抛 IndexError 变成 error 而非断言失败
        assert any(w.startswith("未结转项目成本合计 200.00 元")
                   for w in result["warnings"]), result["warnings"]
        for phrase in (
            "不会自动结转项目成本",
            "不会改变用工性质",
            "两套校验分离",
            "4001",
            "当期利润未包含该成本",
            "require_confirm=False",
            "不强选工资/劳务性质",
        ):
            assert phrase in text, f"warnings 缺关键口径词: {phrase}\n全文: {text}"

    def test_warnings_still_string_list_backward_compatible(self, db, ledger):
        """warnings 仍是字符串清单，原有逐项目行与合计行保留（向后兼容）。"""
        seed_unclosed_200(db, ledger)

        result = collect_unclosed_project_costs(db, 1, PERIOD)

        assert isinstance(result["warnings"], list)
        assert all(isinstance(w, str) for w in result["warnings"])
        assert any("200元临时工项目" in w and "尚未结转到 6401 主营业务成本" in w
                   for w in result["warnings"])
        assert any(re.search(r"合计 200\.00 元", w) for w in result["warnings"])

class TestClosedStateSeparatedFromPermission:
    """展示状态与执行权限分开：已月结、可执行、资料核清三件事各说各的。"""

    def test_not_closed_state_but_can_close(self, db, ledger):
        result = preview_month_close(db, 1, PERIOD)
        assert result["closed_state"]["closed"] is False
        assert result["closed_state"]["label"] == "未月结"
        assert result["can_close"] is True

    def test_closed_state_does_not_fake_pending_clean(self, db, ledger):
        """已月结不等于资料已核清：状态各自独立，can_close 仍只看阻断项。"""
        from engine_period_close import PeriodCloseEngine
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("800.00")),
        ], datetime(2026, 6, 10))
        db.commit()
        assert PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))["status"] == "ok"

        result = preview_month_close(db, 1, PERIOD)

        assert result["closed_state"]["closed"] is True
        assert result["closed_state"]["label"] == "已月结"
        # 已月结仍如实回报待核清单，不因为"已月结"就把待核清空
        assert "pending_items" in result
        assert result["pending_items"]["total"] is not None

    def test_closed_state_uses_period_closed_source(self, db, ledger):
        result = preview_month_close(db, 1, PERIOD)
        assert "accounting_periods.is_period_closed" in result["closed_state"]["source"]


class TestPendingItemsAggregation:
    """待核事项汇总：只汇总已结构化来源，金额未知留 None，不填 0。"""

    def _pending_intake(self, db, status="pending", filename="房租发票.jpg"):
        row = models.InvoiceIntake(
            account_id=1, source="upload", status=status,
            original_filename=filename, amount_with_tax=Decimal("1300.00"))
        db.add(row)
        db.flush()
        return row

    def test_pending_intake_listed_with_amount(self, db, ledger):
        row = self._pending_intake(db)
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        items = [i for i in result["pending_items"]["items"]
                 if i["source_type"] == "invoice_intake"]
        assert len(items) == 1
        assert items[0]["amount"] == 1300.0
        assert items[0]["period"] is None, "收件没有结构化属期，不得按文件时间猜"
        assert items[0]["route"] == "/intake"
        assert items[0]["detail"]["intake_id"] == row.id
        assert "尚未入账" in items[0]["impact"]

    def test_linked_or_posted_intake_not_listed(self, db, ledger):
        self._pending_intake(db, status="linked", filename="已关联.jpg")
        self._pending_intake(db, status="posted", filename="已入账.jpg")
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        assert not [i for i in result["pending_items"]["items"]
                    if i["source_type"] == "invoice_intake"]

    def test_unknown_amount_stays_none_not_zero(self, db, ledger):
        db.add(models.InvoiceIntake(
            account_id=1, source="upload", status="pending",
            original_filename="无金额.jpg"))  # amount_with_tax 未填
        db.commit()

        result = preview_month_close(db, 1, PERIOD)
        pending = result["pending_items"]

        item = next(i for i in pending["items"] if i["source_type"] == "invoice_intake")
        assert item["amount"] is None
        assert pending["amount_unknown_count"] >= 1

    def test_unallocated_repayment_listed_without_reposting(self, db, ledger):
        """待分配偿还：汇总金额、不重复记账、不改垫付台账。"""
        advance = models.PersonalAdvance(
            account_id=1, advancer_name="陈洪亮", amount_l1=Decimal("10000.00"),
            paid_amount_l4=Decimal("10000.00"), advance_date_l1=datetime(2026, 6, 1),
            debit_account_code="6601", repayment_status="paid")
        db.add(advance)
        db.flush()
        repayment = models.PersonalAdvanceRepayment(
            account_id=1, advance_id=None, amount_l1=Decimal("10000.00"),
            repayment_date_l1=datetime(2026, 6, 20), allocation_status="pending")
        db.add(repayment)
        db.commit()
        moves_before = db.query(AccountMove).count()

        result = preview_month_close(db, 1, PERIOD)

        items = [i for i in result["pending_items"]["items"]
                 if i["source_type"] == "personal_advance_repayment"]
        assert len(items) == 1
        assert items[0]["amount"] == 10000.0
        assert "不得再次付款" in items[0]["impact"]
        assert db.query(AccountMove).count() == moves_before, "预检不得生成凭证"
        assert db.query(models.PersonalAdvance).one().paid_amount_l4 == Decimal("10000.00")

    def test_bank_not_started_listed_as_pending(self, db, ledger):
        ba = models.BankAccount(account_id=1, bank_name="测试银行",
                                account_number="622200009", balance_l4=Decimal("0"))
        db.add(ba)
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        items = [i for i in result["pending_items"]["items"]
                 if i["source_type"] == "bank_reconciliation"]
        assert len(items) == 1
        assert "未开始" in items[0]["subject"]
        assert "未对账不等于已对账" in items[0]["impact"]

    def test_unclosed_project_cost_in_pending_and_blockers(self, db, ledger):
        seed_unclosed_200(db, ledger)

        result = preview_month_close(db, 1, PERIOD)

        items = [i for i in result["pending_items"]["items"]
                 if i["source_type"] == "project_cost_entry"]
        assert items and items[0]["amount"] == 200.0
        assert items[0]["period"] == PERIOD
        assert any(b["code"] == "MONTH_END_CONFIRM_REQUIRED" for b in result["blockers"])

    def test_coverage_gaps_declared(self, db, ledger):
        result = preview_month_close(db, 1, PERIOD)
        gaps = "；".join(result["pending_items"]["coverage_gaps"])
        assert "无票费用" in gaps, "未结构化的缺口必须显式声明，不能假装覆盖"
        assert "不等于已核清" in result["pending_items"]["note"]

    def test_query_failure_raises_not_empty_list(self, db, ledger, monkeypatch):
        """查询失败整体报错，不能返回空清单冒充"没有待核"。"""
        import commands.month_end_precheck as preview_mod
        from errors import BusinessError

        def boom(*args, **kwargs):
            raise BusinessError(code=preview_mod.ErrorCode.TODO_QUERY_FAILED,
                                data={"details": "模拟待核查询失败"})

        monkeypatch.setattr(preview_mod, "collect_pending_items", boom)

        with pytest.raises(BusinessError) as excinfo:
            preview_month_close(db, 1, PERIOD)
        assert excinfo.value.code.value == "TODO_QUERY_FAILED"

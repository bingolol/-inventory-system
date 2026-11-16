"""月结预检（只读 preview/precheck）命令层测试（P0-3 + P1-2）。

判据：
  1. preview 是纯读函数——前后逐表断言无变化（HTTP 层全量回归在
     tests/integration/test_month_end_close_preview_http.py，这里锁命令层）。
  2. 资格待核：small_micro_unconfirmed=True 时 preview 仍可读（不抛异常），
     但 can_close=False、delta 标注参考值不可过账（postable=False）、
     缺失字段进阻断原因——资格判定必须来自 IncomeTaxEngine.calculate，
     不在这里另判优惠。
  3. 预计损益结转与执行同源：预检 items 与 PeriodCloseEngine.execute 实际
     过账的凭证行一一对应（科目/方向/金额），12 月 year_close 金额一致。
  4. 银行调节表未确认 → 阻断项（与 handle 前置同一读法：有调节表且非
     confirmed 才阻断，无调节表不阻断）。
  5. 总账未初始化等异常账态：返回阻断项而不是抛异常。
  6. 未结转项目 → 阻断项 + unclosed_projects 沿用 collect_unclosed_project_costs
     现有形态。
  7. P1-2：warnings 文案钉关键口径词（月结确认不自动结转/不改用工性质/
     两套校验分离/4001 留存/当期利润未含成本/require_confirm=False/不强选性质）。
"""
import re
from datetime import datetime
from decimal import Decimal

import pytest

import models
import models_bank
from account_codes import MAIN_BUSINESS_INCOME, PRODUCTION_COST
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


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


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
        # 实测两个阻断项都是 VALIDATION_ERROR；原来宽容二选一，
        # 分不出「总账未初始化」与「真相源字段缺失」两条不同分支
        assert codes == ["VALIDATION_ERROR", "VALIDATION_ERROR"], codes
        messages = "；".join(b["message"] for b in result["blockers"])
        assert "总账未初始化" in messages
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
        from database import Base
        Base.metadata.drop_all(bind=db.get_bind())

        result = preview_month_close(db, 1, PERIOD)

        assert result["readonly"] is True
        assert result["can_close"] is False
        assert result["blockers"], "无 schema 时必须有阻断项而不是抛异常"
        assert result["projected_income_tax"]["postable"] is False
        assert result["projected_pnl_carry"]["items"] == []
        assert result["unclosed_projects"] is None
        assert {"period", "account_id", "blockers", "qualification",
                "projected_income_tax", "projected_pnl_carry",
                "unclosed_projects", "bank_reconciliation", "sources"} <= set(result)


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
        result = PeriodCloseEngine(db).execute(1, PERIOD)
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
        result = PeriodCloseEngine(db).execute(1, "2026-12")
        assert result["year_close"]["transferred"] == 10000.0

    def test_already_closed_period_flagged(self, db, ledger):
        """已结转属期：预检如实标注 already_closed，不伪装成还能再结转。"""
        from engine_period_close import PeriodCloseEngine
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("800.00")),
        ], datetime(2026, 6, 10))
        db.commit()
        assert PeriodCloseEngine(db).execute(1, PERIOD)["status"] == "ok"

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
        from commands.month_end import MonthEndClose, MonthEndCloseHandler
        from errors import BusinessError, ErrorCode

        ba = self._make_bank_account(db)
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="draft"))
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        assert result["bank_reconciliation"]["all_confirmed"] is False
        blocker = next(b for b in result["blockers"] if "银行对账" in b["message"])
        assert blocker["code"] == "VALIDATION_ERROR"
        assert "测试银行" in blocker["message"]
        assert "draft" in blocker["message"]
        assert result["can_close"] is False

        # handle 侧对照：同一份数据下月结命令也必须以同一错误码拒绝
        with pytest.raises(BusinessError) as failure:
            MonthEndCloseHandler().handle(
                MonthEndClose(account_id=1, operator="test", period=PERIOD,
                              require_confirm=False), db)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "银行对账未完成" in failure.value.data["details"]

    def test_no_reconciliation_row_does_not_block(self, db, ledger):
        """无调节表记录不阻断（与 handle 前置语义一致：有表且非 confirmed 才拦）。

        「同一口径」靠真调 handle 来证：预检不阻断时，月结命令也不得因
        「银行对账未完成」拒绝。handle 会真执行月结并写库，故整段调用
        包在 SAVEPOINT 里回滚，不污染后续用例。
        """
        from commands.month_end import MonthEndClose, MonthEndCloseHandler
        from errors import BusinessError

        self._make_bank_account(db)
        db.commit()

        result = preview_month_close(db, 1, PERIOD)

        # 阻断项为空时 any() 恒假：先钉住该账户真的进了评估清单（items 非空），
        # 否则「没有阻断项」可能只是根本没扫到银行账户。
        assert "blockers" in result, result
        assert result["bank_reconciliation"]["all_confirmed"] is True
        assert [item["bank_name"] for item in result["bank_reconciliation"]["items"]] == ["测试银行"], \
            result["bank_reconciliation"]
        assert result["bank_reconciliation"]["items"][0]["status"] is None
        assert not any("银行对账" in b["message"] for b in result["blockers"])

        # handle 侧对照：无调节表时不得以「银行对账未完成」为由拒绝
        # （月结可能因别的业务前置被拒，故只钉这一条原因）。
        # handle 成功时会真月结写库，用 SAVEPOINT 包起来后整体回滚。
        raised = None
        savepoint = db.begin_nested()
        try:
            MonthEndCloseHandler().handle(
                MonthEndClose(account_id=1, operator="test", period=PERIOD,
                              require_confirm=False), db)
        except BusinessError as failure:
            raised = failure
        finally:
            savepoint.rollback()
        detail = str(raised.data) if raised is not None else ""
        assert "银行对账未完成" not in detail, (
            f"无调节表时 handle 仍以银行对账为由拒绝：{detail}")

    def test_confirmed_reconciliation_does_not_block(self, db, ledger):
        ba = self._make_bank_account(db)
        db.add(models_bank.BankReconciliation(
            bank_account_id=ba.id, account_id=1, period=PERIOD, status="confirmed"))
        db.commit()

        result = preview_month_close(db, 1, PERIOD)
        assert result["bank_reconciliation"]["all_confirmed"] is True
        assert not any("银行对账" in b["message"] for b in result["blockers"])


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

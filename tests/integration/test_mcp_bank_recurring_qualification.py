"""MCP 侧补齐银行流水、定期费用计划、小微资格事实与应收核销（此前只能走 HTTP）。

判据落在「与 HTTP 同一个业务入口」：十二个工具只做入参转换与结果整形，业务写入走
commands.bank_commands / recurring_plan_commands / receivable_reconciliation_commands
与 crud.finance.qualification（与 routers 下同名路由同一批入口），
会话、事务与写权限由 tool_dispatcher 提供，工具自己不写真相源表。
全部使用虚构数据与测试独立库，不触真实账本。
"""
import uuid
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id, make_headers
from models_finance import EntityQualificationFact

NEW_TOOLS = (
    "create_bank_transaction",
    "recognize_bank_transaction",
    "reverse_bank_transaction",
    "list_recurring_expense_plans",
    "list_recurring_expense_gaps",
    "create_recurring_expense_plan",
    "decide_recurring_expense_period",
    "add_qualification_fact",
    "update_qualification_fact",
    "delete_qualification_fact",
    "apply_receivable_reconciliation",
    "revert_receivable_reconciliation",
)


@pytest.fixture
def mcp(client, fresh_tables, db, monkeypatch):
    """用真实合成登录身份选中测试账本，返回工具及独立读取会话。"""
    from mcp_server import account_context, tools
    from test_support.auth import test_auth_headers
    from test_support.ledger_binding import discovered_test_selection

    account_id = get_account_id()
    authorization = test_auth_headers(account_id=account_id, db=db)["Authorization"]
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", authorization.removeprefix("Bearer "))
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account(discovered_test_selection(
        tools, {"account_id": account_id, "instance_id": identity["instance_id"]}))
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0
        account_context._current_ledger_uid = None
        account_context._current_lifecycle_revision = None


def _bank_id(client):
    """开户只能余额为 0：期初余额必须走 OpeningBalance 流程，不能在开户时直接录入。"""
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构2g测试银行",
        "account_number": f"6222{uuid.uuid4().hex[:8]}",
    }, headers=make_headers(account_id=get_account_id()))
    assert response.status_code == 200, response.text
    body = response.json()
    return body.get("id") or body.get("data", {}).get("id")


def _fund_bank(client, amount, bank_id):
    """给银行账户注入余额：走期初余额（资产 = 负债 + 权益），系统自动过账 1002。"""
    account_id = get_account_id()
    response = client.post("/api/opening-balances", json={
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": str(amount),
        "accounts_receivable": "0", "inventory_value": "0",
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": str(amount), "retained_earnings": "0",
        "force": False,
        "bank_items": [{"bank_account_id": bank_id, "amount": str(amount)}],
    }, headers=make_headers(account_id=account_id))
    assert response.status_code == 200, response.text


def _entity_id(result):
    """工具返回的标识位置按实际命令层返回形状取：OperationResult 用 entity_id，ORM 用 id。"""
    if isinstance(result, dict):
        if "entity_id" in result:
            return result["entity_id"]
        if "id" in result:
            return result["id"]
    raise AssertionError(f"无法从返回结果取标识：{result!r}")


class Test工具契约登记:
    def test_十二个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露；只读工具不得带必填入参。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        assert templates["list_recurring_expense_plans"]["inputSchema"]["properties"] == {}
        # 缺漏提示必须带属期，不猜月份
        assert templates["list_recurring_expense_gaps"]["inputSchema"]["required"] == ["period"]

    def test_参数从后端模型派生(self, mcp):
        """参数面来自后端输入模型；路径参数单列；禁自造字段。"""
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}

        bank = templates["create_bank_transaction"]["inputSchema"]
        assert set(bank["required"]) == {"bank_account_id", "transaction_type",
                                         "amount", "transaction_date"}

        recognize = templates["recognize_bank_transaction"]["inputSchema"]
        assert recognize["required"] == ["bank_transaction_id", "entry_type"]

        plan = templates["create_recurring_expense_plan"]["inputSchema"]
        assert {"category", "functional_category", "period_start",
                "amount_kind", "fact_source"} <= set(plan["required"])

        fact = templates["add_qualification_fact"]["inputSchema"]
        assert {"caliber", "year", "verify_status"} <= set(fact["required"])


class Test银行流水:
    def test_录入流水只记银行事实(self, mcp, client):
        """流水是已发生的银行事实：只记事实，金额与日期原样落库。"""
        tools, db = mcp
        bank_id = _bank_id(client)

        created = tools.create_bank_transaction({
            "bank_account_id": bank_id, "transaction_type": "inflow",
            "amount": "2000.00", "transaction_date": "2026-06-15",
            "description": "虚构：客户回款",
            "client_request_id_l1": f"req-{uuid.uuid4().hex[:10]}",
        })
        assert created["ok"] is True, created
        tx_id = _entity_id(created["result"])

        db.expire_all()
        row = db.query(models.BankTransaction).filter(
            models.BankTransaction.id == tx_id).first()
        assert row is not None
        assert Decimal(str(row.amount_l1)) == Decimal("2000.00")

    def test_同一请求号不落第二笔(self, mcp, client):
        """client_request_id_l1 是幂等键：重复提交返回首次结果。"""
        tools, db = mcp
        bank_id = _bank_id(client)
        request_id = f"req-{uuid.uuid4().hex[:10]}"
        payload = {
            "bank_account_id": bank_id, "transaction_type": "inflow",
            "amount": "300.00", "transaction_date": "2026-06-16",
            "description": "虚构：幂等验证", "client_request_id_l1": request_id,
        }
        first = tools.create_bank_transaction(payload)
        second = tools.create_bank_transaction(payload)
        assert first["ok"] is True and second["ok"] is True

        db.expire_all()
        assert db.query(models.BankTransaction).filter(
            models.BankTransaction.client_request_id_l1 == request_id).count() == 1

    def test_红冲保留原流水(self, mcp, client):
        """红冲生成镜像流水冲回，原记录保留审计轨迹。"""
        tools, db = mcp
        bank_id = _bank_id(client)
        _fund_bank(client, "5000.00", bank_id)
        created = tools.create_bank_transaction({
            "bank_account_id": bank_id, "transaction_type": "outflow",
            "amount": "150.00", "transaction_date": "2026-06-17",
            "description": "虚构：要红冲的支出",
        })
        tx_id = _entity_id(created["result"])

        reversed_tx = tools.reverse_bank_transaction({"bank_transaction_id": tx_id})
        assert reversed_tx["ok"] is True, reversed_tx

        db.expire_all()
        row = db.query(models.BankTransaction).filter(
            models.BankTransaction.id == tx_id).first()
        assert row is not None, "红冲保留原流水，不物理删除"


class Test写工具规格与预演:
    """银行流水三个写工具改走 tool_spec.WriteTool：dry_run 只读不写。"""

    WRITE_TOOLS = ("create_bank_transaction", "recognize_bank_transaction",
                   "reverse_bank_transaction")

    def test_契约声明dry_run(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name in self.WRITE_TOOLS:
            template = templates[name]
            prop = template["inputSchema"]["properties"]["dry_run"]
            assert prop["type"] == "boolean" and prop["default"] is False, name
            assert "dry_run=true" in template["description"], f"{name} 未写明预演口径"

    def test_预演确认流水性质不被extra_forbid拒绝(self, mcp, client):
        """BankTransactionRecognize 是 extra=forbid：dry_run 是工具信封字段，不得漏进模型。"""
        from models_finance import AccountMove

        tools, db = mcp
        bank_id = _bank_id(client)
        created = tools.create_bank_transaction({
            "bank_account_id": bank_id, "transaction_type": "inflow",
            "amount": "80.00", "transaction_date": "2026-06-18",
            "description": "虚构：利息到账",
            "client_request_id_l1": f"req-{uuid.uuid4().hex[:10]}",
        })
        tx_id = _entity_id(created["result"])

        db.expire_all()
        moves_before = db.query(AccountMove).count()
        out = tools.recognize_bank_transaction({
            "bank_transaction_id": tx_id, "entry_type": "interest_income", "dry_run": True,
        })
        assert out["dry_run"] is True and out["bank_transaction_id"] == tx_id
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "dry_run 必须一笔凭证都不写"


class Test定期费用计划:
    def test_只写计划不生成费用与凭证(self, mcp):
        """登记计划只写计划表：不生成费用、不生成凭证、不产生流水。"""
        tools, db = mcp
        db.expire_all()
        expenses_before = db.query(models.Expense).count()

        created = tools.create_recurring_expense_plan({
            "category": "房租", "functional_category": "管理费用",
            "period_start": "2026-01", "amount_kind": "confirmed",
            "amount": "3000.00", "fact_source": "虚构：租赁合同 2026 年起每月 3000",
            "notes": "虚构计划",
        })
        assert created["ok"] is True, created

        db.expire_all()
        assert db.query(models.Expense).count() == expenses_before, "计划不得生成费用单"

    def test_金额未知必须留空不填零(self, mcp):
        """amount_kind=unknown 时金额必须为空：0 是金额值，不是「不知道」。"""
        tools, _ = mcp
        created = tools.create_recurring_expense_plan({
            "category": "水电", "functional_category": "管理费用",
            "period_start": "2026-01", "amount_kind": "unknown",
            "fact_source": "虚构：金额未定",
        })
        assert created["ok"] is True, created

        listed = tools.list_recurring_expense_plans({})
        assert listed["ok"] is True, listed
        rows = [row for row in listed["plans"] if row.get("amount_kind") == "unknown"]
        assert rows, "刚登记的计划应出现在清单里"
        assert rows[-1].get("amount") is None, "未知金额必须原样为空，不得被填成 0"

    def test_缺漏提示不猜未登记的计划(self, mcp):
        """只检查用户登记过的计划：没有计划就不猜该有什么支出。"""
        tools, _ = mcp
        gaps = tools.list_recurring_expense_gaps({"period": "2019-01"})
        assert gaps["ok"] is True, gaps
        # 2019-01 没有任何计划覆盖，不应凭空报出缺漏项
        payload = gaps["result"]
        items = payload.get("items") if isinstance(payload, dict) else None
        assert not items, "没有计划覆盖的属期不应报缺漏"


class Test小微资格事实:
    def test_新增与删除资格事实行(self, mcp):
        tools, db = mcp
        created = tools.add_qualification_fact({
            "caliber": "prepayment", "year": 2027, "quarter": 1,
            "employee_count": 3,
            "asset_input_value": "0.18", "asset_input_unit": "万元",
            "verify_status": "pending_review",
        })
        assert created["ok"] is True, created
        # 命令返回操作回执（fact_id + 换算后的元值），不再回整行快照
        fact_id = created["result"]["fact_id"]
        assert Decimal(str(created["result"]["total_assets_yuan"])) == Decimal("1800.0")

        db.expire_all()
        row = db.query(EntityQualificationFact).filter(
            EntityQualificationFact.id == fact_id).first()
        assert row is not None
        # 万元按 10000 换算成元落库，原表表述保留
        assert Decimal(str(row.total_assets_yuan)) == Decimal("1800.00")
        assert "0.18" in (row.asset_input_text or "")

        deleted = tools.delete_qualification_fact({"fact_id": fact_id})
        assert deleted["ok"] is True, deleted
        db.expire_all()
        assert db.query(EntityQualificationFact).filter(
            EntityQualificationFact.id == fact_id).first() is None

    def test_资产值与单位必须成对(self, mcp):
        """只给值不给单位会被拒：不猜单位。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as unpaired:
            tools.add_qualification_fact({
                "caliber": "prepayment", "year": 2027, "quarter": 2,
                "asset_input_value": "0.18",
                "verify_status": "pending_review",
            })
        assert unpaired.value.code == ErrorCode.QUALIFICATION_ASSET_INPUT_INVALID

    def test_年度口径不带季度(self, mcp):
        """annual 不带 quarter，prepayment 必带 quarter：口径与季度必须自洽。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as annual_with_quarter:
            tools.add_qualification_fact({
                "caliber": "annual", "year": 2027, "quarter": 2,
                "verify_status": "pending_review",
            })
        assert annual_with_quarter.value.code == ErrorCode.QUALIFICATION_FACT_INPUT_INVALID

        with pytest.raises(BusinessError) as prepay_without_quarter:
            tools.add_qualification_fact({
                "caliber": "prepayment", "year": 2027,
                "verify_status": "pending_review",
            })
        assert prepay_without_quarter.value.code == ErrorCode.QUALIFICATION_FACT_INPUT_INVALID


class Test应收核销:
    def test_回退必须写原因(self, mcp):
        """reason 必填：回退要写明为什么，系统不替用户编理由。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as no_reason:
            tools.revert_receivable_reconciliation({"record_ids": [1]})
        assert no_reason.value.code == ErrorCode.VALIDATION_ERROR

    def test_核销每笔必须带确认人与依据(self, mcp):
        """系统不替用户确认：缺 confirmed_by / evidence 直接拒绝。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as no_evidence:
            tools.apply_receivable_reconciliation({
                "as_of": "2026-06-30",
                "plan_hash": "a" * 64,
                "confirmations": [{
                    "receipt_id": 1, "sale_order_id": 1, "amount": "100.00",
                    "confirmed_by": "bigboss", "confirmed_at": "2026-06-30T10:00:00",
                }],
            })
        assert no_evidence.value.code == ErrorCode.VALIDATION_ERROR


def test_reconciliation_mcp_requires_explicit_action(mcp):
    tools, _ = mcp
    with pytest.raises(BusinessError) as error:
        tools.apply_receivable_reconciliation({
            "as_of": "2026-06-30", "plan_hash": "a" * 64,
            "confirmations": [{"receipt_id": 1, "sale_order_id": 1, "amount": "100.00",
                               "confirmed_by": "bigboss", "confirmed_at": "2026-06-30T10:00:00",
                               "evidence": "合成银行回单"}],
        })
    assert error.value.code == ErrorCode.VALIDATION_ERROR

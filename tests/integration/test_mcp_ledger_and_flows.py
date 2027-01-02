"""MCP 侧补齐期初余额、历史税务证据、现金流水与个人流水（此前只能走 HTTP）。

判据落在「与 HTTP 同一个业务入口」：六个工具只做入参转换与结果整形，业务写入一律走
commands.finance_commands / commands.tax_evidence_commands / commands.personal_commands
（与 routers/opening_balances.py、tax_evidence.py、cash_flows.py、personal.py 同一批命令），
会话、事务与写权限由 tool_dispatcher 提供，工具自己不写真相源表。
全部使用虚构数据与测试独立库，不触真实账本。

返回形状按 OperationResult 实测：标识在 result.entity_id。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from enums import FlowCategory
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine

NEW_TOOLS = (
    "create_opening_balance",
    "record_historical_tax_evidence",
    "create_cash_flow",
    "reverse_cash_flow",
    "create_personal_txn",
    "update_personal_txn",
)

# 期初余额十三个字段：模型全部必填，缺一项即拒（不补 0）
OPENING_FIELDS = {
    "date": "2026-01-01",
    "cash_balance": "0", "bank_balance": "0", "accounts_receivable": "0",
    "inventory_value": "0", "fixed_assets_original": "0",
    "accumulated_depreciation": "0", "intangible_assets_original": "0",
    "accumulated_amortization": "0", "accounts_payable": "0", "tax_payable": "0",
    "long_term_borrowings": "0", "paid_in_capital": "0", "retained_earnings": "0",
    "force": False,
}


@pytest.fixture
def mcp(client, fresh_tables, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _opening(tools, **overrides):
    """期初余额：资产 = 负债 + 权益是硬约束（命令层 BALANCE_SHEET_UNBALANCED）。

    默认 实收资本 10000 = 银行存款 10000，两边相等；期初现金入口未开放，现金恒为 0。
    """
    payload = {**OPENING_FIELDS, "paid_in_capital": "10000.00",
               "bank_balance": "10000.00", **overrides}
    return tools.create_opening_balance(payload)


def _cash_business_snapshot(db):
    """拒绝后不能新增现金、改记银行或生成凭证。"""
    db.expire_all()
    tables = (models.CashFlowTransaction, models.BankAccount, models.BankTransaction,
              AccountMove, AccountMoveLine)
    return tuple(
        tuple(tuple(row) for row in db.execute(table.__table__.select().order_by(table.id)))
        for table in tables
    )


def _seed_available_test_bank(db):
    """合成账上有可用银行，防止把回落误通过当作停写。"""
    db.add(models.BankAccount(
        account_id=get_account_id(), bank_name="虚构测试银行",
        account_number="synthetic-not-a-bank-number", balance_l4=Decimal("123.45"),
    ))
    db.commit()


MANUAL_CASH_ARGS = {
    "type": "outflow", "amount": "30.00",
    "description": "虚构：停写回归", "transaction_date": "2026-06-10",
    "counter_account_code": "6601",
}


class Test工具契约登记:
    def test_六个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露；税务证据还必须写明不申报不过账。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        descriptions = {t["name"]: t["description"] for t in tools.TOOL_TEMPLATES}
        assert "不申报" in descriptions["record_historical_tax_evidence"]
        assert "停用" in descriptions["create_cash_flow"]
        assert "可查历史" in descriptions["create_cash_flow"]
        assert "不自动改到银行" in descriptions["create_cash_flow"]

    def test_参数从后端模型派生(self, mcp):
        """参数面来自后端输入模型；路径参数单列；禁自造字段。"""
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}

        opening = templates["create_opening_balance"]["inputSchema"]
        assert opening["additionalProperties"] is False
        # 十三个余额字段 + date + force 全部必填
        assert len(opening["required"]) == 15

        cash = templates["create_cash_flow"]["inputSchema"]
        assert set(cash["required"]) == {"type", "amount", "transaction_date",
                                         "counter_account_code"}
        assert "对方科目" in cash["properties"]["counter_account_code"]["description"]

        reverse = templates["reverse_cash_flow"]["inputSchema"]
        assert reverse["required"] == ["transaction_id"]

        personal = templates["create_personal_txn"]["inputSchema"]
        assert set(personal["required"]) == {"type", "amount", "date"}

        update = templates["update_personal_txn"]["inputSchema"]
        assert update["required"] == ["tx_id"]
        assert "tx_id" in update["properties"]


class Test写工具规格与预演:
    """保留 dry_run 契约；停写工具不能回报成功预演或正式回执。"""

    WRITE_TOOLS = ("create_cash_flow", "reverse_cash_flow",
                   "create_personal_txn", "update_personal_txn")

    def test_契约声明dry_run(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name in self.WRITE_TOOLS:
            template = templates[name]
            prop = template["inputSchema"]["properties"]["dry_run"]
            assert prop["type"] == "boolean" and prop["default"] is False, name
            if name == "create_cash_flow":
                for description in (template["description"], prop["description"]):
                    assert "预演" in description and "停用" in description, name
            else:
                assert "dry_run=true" in template["description"], f"{name} 未写明预演口径"
        assert "dry_run" in templates["create_opening_balance"]["inputSchema"]["properties"]

    @pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "formal"])
    def test_现金新建预演和执行均拒且没有业务写入(self, mcp, dry_run):
        tools, db = mcp
        _seed_available_test_bank(db)
        before = _cash_business_snapshot(db)

        with pytest.raises(BusinessError) as stopped:
            tools.create_cash_flow({**MANUAL_CASH_ARGS, "dry_run": dry_run})

        assert stopped.value.code == ErrorCode.VALIDATION_ERROR
        assert "未记账" in stopped.value.message and "不自动改到银行" in stopped.value.message
        assert "STOP_RETRYING" in stopped.value.ai_instruction
        assert _cash_business_snapshot(db) == before

    def test_预演红冲现金流水不改凭证(self, mcp):
        """预演只回显、不落凭证、不改原单状态。"""
        tools, db = mcp
        tx = models.CashFlowTransaction(
            account_id=get_account_id(), type="inflow",
            amount_l1=Decimal("500.00"), flow_category_l2=FlowCategory.OPERATING,
            transaction_date_l1=datetime(2026, 6, 11),
            description="虚构：待红冲货款",
        )
        db.add(tx)
        db.flush()
        tx_id = tx.id
        db.commit()

        db.expire_all()
        moves_before = db.query(AccountMove).count()
        out = tools.reverse_cash_flow({"transaction_id": tx_id, "dry_run": True})
        assert out["dry_run"] is True and out["transaction_id"] == tx_id
        assert "result" not in out, "红冲回执沿用旧形状：没有 result 段"
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before
        # 预演不得把原单标成已冲红。
        row = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == tx_id).first()
        assert row.is_reversed is False


class Test期初余额:
    def test_全零期初明确拒绝不静默落空(self, mcp):
        """全零通常意味着漏传数据：与 HTTP 同一道闸，明确拒绝。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as zero:
            tools.create_opening_balance({**OPENING_FIELDS})
        assert zero.value.code == ErrorCode.VALIDATION_ERROR
        assert "全部为 0" in str(zero.value.data.get("details", ""))

    def test_正常期初落库且可读回(self, mcp):
        tools, db = mcp
        created = _opening(tools)
        assert created["ok"] is True, created
        opening_id = created["result"]["id"]

        db.expire_all()
        row = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.id == opening_id).first()
        assert row is not None
        assert Decimal(str(row.cash_balance_l1)) == Decimal("0.00")
        assert Decimal(str(row.bank_balance_l1)) == Decimal("10000.00")
        assert Decimal(str(row.paid_in_capital_l1)) == Decimal("10000.00")

    def test_opening_correction_mcp_actual_preview_matches_http_and_stale_rejects(self, client, fresh_tables, db, monkeypatch):
        from tests.integration.test_ledger_identity import _mcp_auth, _physical_snapshot, _sdk

        context = _mcp_auth(db, monkeypatch)
        own, = [row for row in context["accounts"] if row["id"] == get_account_id()]
        denied, selected = _sdk("set_current_account", {
            "account_id": own["id"], "instance_id": context["identity"]["instance_id"],
            "ledger_uid": own["ledger_uid"],
        })
        assert not denied and selected["current_account"]["ledger_uid"] == own["ledger_uid"], selected

        def call(args):
            denied, result = _sdk("create_opening_balance", args)
            assert not denied and result["ok"] is True, result
            return result

        first = call({**OPENING_FIELDS, "bank_balance": "10000", "paid_in_capital": "10000"})
        old_id = first["result"]["id"]
        h = make_headers(account_id=get_account_id())
        target = {**OPENING_FIELDS, "bank_balance": "15000", "paid_in_capital": "15000", "force": True}
        stale = {**OPENING_FIELDS, "bank_balance": "20000", "paid_in_capital": "20000", "force": True}
        def snap():
            db.rollback()
            return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
        before = snap()
        actual = call({**target, "dry_run": True})
        delayed = call({**stale, "dry_run": True})
        http = client.post("/api/opening-balances/preview",
                           headers=h, json={k: v for k, v in target.items() if k != "force"})
        assert http.status_code == 200, http.text
        assert actual["preview_scope"] == delayed["preview_scope"] == "opening_correction"
        proof = actual["preview"]["review"]
        stale_proof = delayed["preview"]["review"]
        assert proof == http.json()["review"]
        assert proof["expected_current_ids"] == stale_proof["expected_current_ids"] == [old_id]
        assert actual["preview"]["can_apply"] is delayed["preview"]["can_apply"] is True
        assert snap() == before

        def confirm(payload, review):
            return {**payload, "expected_current_ids": review["expected_current_ids"],
                    "expected_preview_fingerprint": review["expected_preview_fingerprint"]}
        created = call(confirm(target, proof))
        assert created["ok"] is True, created
        assert created["existing_fact_readback"] is False
        new_id = created["result"]["id"]
        assert new_id != old_id
        after = snap()
        repeated = call(confirm(target, proof))
        assert repeated["result"]["id"] == new_id
        assert repeated["existing_fact_readback"] is True and "未重复登记" in repeated["message"]
        assert snap() == after
        for payload in (stale, confirm(stale, stale_proof)):
            denied, refused = _sdk("create_opening_balance", payload)
            assert denied and refused["error"]["code"] == ErrorCode.OPENING_BALANCE_PREVIEW_STALE.value, refused
            assert snap() == after
        active = client.get("/api/opening-balances", headers=h).json()
        assert [row["id"] for row in active] == [new_id]
        assert Decimal(str(active[0]["bank_balance"])) == Decimal("15000")

    def test_不平衡的期初明确拒绝(self, mcp):
        """资产 ≠ 负债 + 权益时拒绝，不静默落一条不平的期初。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as unbalanced:
            _opening(tools, paid_in_capital="10000.00",
                     cash_balance="0", bank_balance="0")
        assert unbalanced.value.code == ErrorCode.BALANCE_SHEET_UNBALANCED

    def test_缺字段明确拒绝不补默认值(self, mcp):
        """少一个余额字段就拒绝：期初是事实，缺值不能当 0。"""
        tools, _ = mcp
        payload = {**OPENING_FIELDS, "paid_in_capital": "10000.00"}
        payload.pop("bank_balance")
        with pytest.raises(BusinessError) as missing:
            tools.create_opening_balance(payload)
        assert missing.value.code == ErrorCode.VALIDATION_ERROR


class Test历史税务证据:
    def test_只存事实不产生凭证(self, mcp):
        """登记历史税务证据不动总账、不生成凭证。"""
        tools, db = mcp
        db.expire_all()
        moves_before = db.query(AccountMove).count()

        created = tools.record_historical_tax_evidence({
            "record_type": "declaration",
            "tax_name": "虚构增值税",
            "source_reference": "虚构申报表",
            "source_position": "第 1 页第 2 行",
            "period_start": "2026-01-01",
            "period_end": "2026-03-31",
            "amount": "1234.56",
            "verification_status": "pending",
        })
        assert created["ok"] is True, created

        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "只存事实，不得生成凭证"

    def test_缺来源位置与来源标识明确拒绝(self, mcp):
        """不传 source_key 又不填 source_position 会被拒，不自动编一个来源。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as no_source:
            tools.record_historical_tax_evidence({
                "record_type": "payment",
                "tax_name": "虚构附加税",
                "source_reference": "虚构缴款书",
                "amount": "100.00",
            })
        assert no_source.value.code == ErrorCode.VALIDATION_ERROR

    def test_所属期起止必须成对(self, mcp):
        tools, _ = mcp
        with pytest.raises(BusinessError) as half:
            tools.record_historical_tax_evidence({
                "record_type": "declaration",
                "tax_name": "虚构所得税",
                "source_reference": "虚构申报表",
                "source_position": "第 2 页",
                "period_start": "2026-01-01",
            })
        assert half.value.code == ErrorCode.VALIDATION_ERROR


class Test现金流水:
    def test_网页现金新建拒绝且没有业务写入(self, client, fresh_tables, db):
        _seed_available_test_bank(db)
        before = _cash_business_snapshot(db)
        answer = client.post("/api/cash-flows/transactions", json=MANUAL_CASH_ARGS,
                             headers=make_headers(account_id=get_account_id()))

        assert answer.status_code == 422
        error = answer.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "未记账" in error["message"] and "不自动改到银行" in error["message"]
        assert "STOP_RETRYING" in error["ai_instruction"]
        assert _cash_business_snapshot(db) == before

    def test_缺对方科目明确拒绝(self, mcp):
        """没有对方科目也不能改变停写结论，不能提示补参数继续。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as missing:
            tools.create_cash_flow({
                "type": "inflow", "amount": "100.00",
                "description": "虚构：现金收入",
                "transaction_date": "2026-06-10",
            })
        assert missing.value.code == ErrorCode.VALIDATION_ERROR
        assert "未记账" in missing.value.message and "STOP_RETRYING" in missing.value.ai_instruction

    def test_红冲入口未开放时拒绝且原记录不动(self, mcp):
        """手工现金冲红未开放：与新建同一道闸，工具层在写入前拒绝，原记录不被动。"""
        tools, db = mcp
        tx = models.CashFlowTransaction(
            account_id=get_account_id(), type="inflow",
            amount_l1=Decimal("500.00"), flow_category_l2=FlowCategory.OPERATING,
            transaction_date_l1=datetime(2026, 6, 11), is_reversed=False,
            description="虚构：现金收到货款",
        )
        db.add(tx)
        db.flush()
        tx_id = tx.id
        db.commit()

        with pytest.raises(BusinessError) as rejected:
            tools.reverse_cash_flow({"transaction_id": tx_id})
        assert rejected.value.code == ErrorCode.VALIDATION_ERROR
        assert "冲红未开放" in rejected.value.data["details"]
        assert "STOP_RETRYING" in rejected.value.ai_instruction

        db.expire_all()
        row = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == tx_id).first()
        assert row is not None, "拒绝不得删除原记录"
        assert row.is_reversed is False and row.reversed_at is None


class Test个人流水:
    def test_创建与更新不改公司总账(self, mcp):
        """个人流水是老板个人台账，不进公司总账、不生成凭证。"""
        tools, db = mcp
        db.expire_all()
        moves_before = db.query(AccountMove).count()

        created = tools.create_personal_txn({
            "type": "expense", "amount": "88.00",
            "category": "餐饮", "description": "虚构：个人午餐",
            "date": "2026-06-12",
        })
        assert created["ok"] is True, created
        tx_id = created["result"]["id"]

        updated = tools.update_personal_txn({
            "tx_id": tx_id, "amount": "99.00", "description": "虚构：个人午餐（更正）",
        })
        assert updated["ok"] is True, updated

        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "个人流水不得生成凭证"
        rows = db.query(models.PersonalTransaction).filter(
            models.PersonalTransaction.id == tx_id).all()
        assert rows, "更新后记录仍在"

    def test_日期必填不猜今天(self, mcp):
        """date 必填（BR-21）：缺值拒绝，不回退 datetime.now()。"""
        tools, _ = mcp
        with pytest.raises(BusinessError) as missing:
            tools.create_personal_txn({
                "type": "expense", "amount": "10.00", "category": "虚构",
            })
        assert missing.value.code == ErrorCode.VALIDATION_ERROR

    def test_更新不存在的记录明确拒绝(self, mcp):
        tools, _ = mcp
        with pytest.raises(BusinessError) as not_found:
            tools.update_personal_txn({"tx_id": 999999, "amount": "1.00"})
        assert not_found.value.code == ErrorCode.ORDER_NOT_FOUND

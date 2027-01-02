"""MCP 侧补齐个人垫付的后续动作：偿还 / 红冲 / 待分配偿还 / 分配明细（此前只能走 HTTP）。

判据落在「与 HTTP 同一个业务入口」：八个工具只做入参转换与结果整形，业务写入一律走
commands.personal_advance_commands（与 routers/personal_advances.py 同一批命令），
会话、事务与写权限由 tool_dispatcher 提供，工具自己不写真相源表。
全部使用虚构数据与测试独立库，不触真实账本。
"""
import uuid
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id, get_entity_id, make_headers
from models_finance import AccountMove
from operation_result import EntityType
from test_support.ledger_binding import discovered_test_selection
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401

H = make_headers(operator="user", account_id=1)

NEW_TOOLS = (
    "repay_personal_advance",
    "reverse_personal_advance",
    "reverse_personal_advance_repayment",
    "list_unallocated_repayments",
    "create_unallocated_repayment",
    "reverse_unallocated_repayment",
    "allocate_repayment",
    "reverse_repayment_allocation",
)


@pytest.fixture
def mcp(authenticated_cash_mcp, db):
    """真正登录的合成 MCP 宿主，选定已发现的永久账本身份。"""
    from mcp_server import tools

    context = tools.get_connection_context({})
    assert context["current_account"] is None
    selection = discovered_test_selection(tools, {
        "account_id": get_account_id(),
        "instance_id": context["identity"]["instance_id"],
    })
    selected = tools.set_current_account(selection)
    assert selected["ok"] is True
    assert selected["current_account"]["id"] == selection["account_id"]
    assert selected["current_account"]["ledger_uid"] == selection["ledger_uid"]
    yield tools, db


def _advance_id(tools, amount, description):
    created = tools.create_personal_advance({
        "advancer_name": "虚构垫付人",
        "amount": amount,
        "advance_date": "2026-06-01",
        "debit_account_code": "6601",
        "description": description,
    })
    assert created["ok"] is True, created
    return created["result"]["data"]["id"]


def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行",
        "account_number": f"6222{uuid.uuid4().hex[:8]}",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False, "date": "2026-01-01",
        "bank_balance": str(balance), "paid_in_capital": str(balance),
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _record_outflow(client, bank_id, amount, date="2026-11-06"):
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "outflow",
        "amount": str(amount),
        "transaction_date": date,
        "description": "虚构：公司转给垫付人偿还个人垫款，暂不分配到具体垫付单",
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


class Test工具契约登记:
    def test_八个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露；红冲类还必须写明不可逆后果。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        descriptions = {t["name"]: t["description"] for t in tools.TOOL_TEMPLATES}
        for name in ("reverse_personal_advance", "reverse_personal_advance_repayment",
                     "reverse_unallocated_repayment", "reverse_repayment_allocation"):
            assert "不可逆" in descriptions[name], f"{name} 未写明红冲不可逆"

    def test_偿还与分配参数从后端模型派生(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}

        repay = templates["repay_personal_advance"]["inputSchema"]
        assert repay["required"] == ["advance_id", "amount", "repayment_date"]
        assert repay["additionalProperties"] is False
        assert set(repay["properties"]) == {"advance_id", "amount", "repayment_date",
                                            "bank_account_id", "description", "request_id", "dry_run"}
        assert "手工现金未开放" in repay["properties"]["bank_account_id"]["description"]
        assert "同一笔" in repay["properties"]["request_id"]["description"]

        allocate = templates["allocate_repayment"]["inputSchema"]
        assert allocate["required"] == ["repayment_id", "allocations"]
        assert "$defs" in allocate, "嵌套模型不带 $defs 会让 $ref 悬空"
        assert allocate["additionalProperties"] is False

        unallocated = templates["create_unallocated_repayment"]["inputSchema"]
        assert unallocated["required"] == ["bank_transaction_id"]
        # 金额/日期/银行账户只能取流水真相源：参数面同样不得出现
        assert "amount" not in unallocated["properties"]
        assert "repayment_date" not in unallocated["properties"]
        assert "bank_account_id" not in unallocated["properties"]

    def test_红冲类工具只接单据ID(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name, required in (
            ("reverse_personal_advance", ["advance_id"]),
            ("reverse_personal_advance_repayment", ["advance_id", "repayment_id"]),
            ("reverse_unallocated_repayment", ["repayment_id"]),
            ("reverse_repayment_allocation", ["repayment_id", "allocation_id"]),
        ):
            schema = templates[name]["inputSchema"]
            assert schema["required"] == required
            assert schema["additionalProperties"] is False


class Test偿还与红冲链路:
    def test_分期偿还到付清超额被拒再红冲(self, mcp, client):
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        advance_id = _advance_id(tools, 1000.00, "虚构垫付-偿还链路")

        first = tools.repay_personal_advance({
            "advance_id": advance_id, "amount": "400.00", "repayment_date": "2026-06-05",
            "bank_account_id": bank_id,
        })
        assert first["ok"] is True, first
        first_advance = first["result"]["data"]["advance"]
        assert first_advance["repayment_status"] == "partial"
        assert Decimal(str(first_advance["remaining_amount"])) == Decimal("600.00")
        first_repayment_id = first["result"]["data"]["repayment"]["id"]

        second = tools.repay_personal_advance({
            "advance_id": advance_id, "amount": "600.00", "repayment_date": "2026-06-06",
            "bank_account_id": bank_id,
        })
        assert second["ok"] is True, second
        second_advance = second["result"]["data"]["advance"]
        assert second_advance["repayment_status"] == "paid"
        assert Decimal(str(second_advance["remaining_amount"])) == Decimal("0.00")
        second_repayment_id = second["result"]["data"]["repayment"]["id"]

        # 付清后再还（超额）必须被拒，不许外溢
        with pytest.raises(BusinessError) as over:
            tools.repay_personal_advance({
                "advance_id": advance_id, "amount": "0.01", "repayment_date": "2026-06-07",
                "bank_account_id": bank_id,
            })
        assert over.value.code == ErrorCode.VALIDATION_ERROR

        # 还有未冲红的偿还记录时，垫付单不能直接红冲
        with pytest.raises(BusinessError) as blocked:
            tools.reverse_personal_advance({"advance_id": advance_id})
        assert blocked.value.code == ErrorCode.VALIDATION_ERROR

        reversed_first = tools.reverse_personal_advance_repayment({
            "advance_id": advance_id, "repayment_id": first_repayment_id,
        })
        assert reversed_first["ok"] is True, reversed_first
        assert reversed_first["result"]["data"]["advance"]["repayment_status"] == "partial"

        reversed_second = tools.reverse_personal_advance_repayment({
            "advance_id": advance_id, "repayment_id": second_repayment_id,
        })
        assert reversed_second["ok"] is True, reversed_second
        assert reversed_second["result"]["data"]["advance"]["repayment_status"] == "unpaid"

        reversed_advance = tools.reverse_personal_advance({"advance_id": advance_id})
        assert reversed_advance["ok"] is True, reversed_advance
        assert reversed_advance["result"]["data"]["is_reversed"] is True

        db.expire_all()
        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id).first()
        assert advance is not None, "红冲保留原单，不物理删除"
        assert advance.is_reversed is True
        assert Decimal(str(advance.paid_amount_l4)) == Decimal("0")

    def test_缺金额与缺单号明确拒绝(self, mcp):
        tools, _ = mcp
        advance_id = _advance_id(tools, 500.00, "虚构垫付-缺参")

        with pytest.raises(BusinessError) as missing_id:
            tools.repay_personal_advance({"amount": "100.00", "repayment_date": "2026-06-05"})
        assert missing_id.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING

        with pytest.raises(BusinessError) as missing_amount:
            tools.repay_personal_advance({"advance_id": advance_id, "repayment_date": "2026-06-05"})
        assert missing_amount.value.code == ErrorCode.VALIDATION_ERROR

        with pytest.raises(BusinessError) as bad_id:
            tools.reverse_personal_advance({"advance_id": "1"})
        assert bad_id.value.code == ErrorCode.VALIDATION_ERROR



class Test红冲偿还凭证来源:
    def test_红冲偿还落红字凭证且来源类型一致(self, mcp, client):
        """红冲走的是同一个凭证来源类型，防止工具侧另起一套。"""
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        advance_id = _advance_id(tools, 300.00, "虚构垫付-凭证来源")
        repaid = tools.repay_personal_advance({
            "advance_id": advance_id, "amount": "300.00", "repayment_date": "2026-06-05",
            "bank_account_id": bank_id,
        })
        repayment_id = repaid["result"]["data"]["repayment"]["id"]
        tools.reverse_personal_advance_repayment({
            "advance_id": advance_id, "repayment_id": repayment_id,
        })
        db.expire_all()
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PERSONAL_ADVANCE_REPAY.value,
            AccountMove.source_id == repayment_id,
        ).all()
        assert len(moves) == 2, "一笔蓝字凭证 + 一笔红字凭证"
        assert any(move.is_reversal for move in moves)


class Test待分配偿还补建与分配:
    def test_补建待分配偿还并分配到多张垫付单(self, mcp, client):
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        advance_a = _advance_id(tools, 7000.00, "虚构垫付甲")
        advance_b = _advance_id(tools, 5000.00, "虚构垫付乙")
        tx_id = _record_outflow(client, bank_id, Decimal("10000"))

        db.expire_all()
        before_count = db.query(models.BankTransaction).count()

        created = tools.create_unallocated_repayment({"bank_transaction_id": tx_id})
        assert created["ok"] is True, created
        repayment = created["result"]["data"]["repayment"]
        repayment_id = repayment["id"]
        assert repayment["advance_id"] is None, "待分配偿还不指定垫付单"

        db.expire_all()
        assert db.query(models.BankTransaction).count() == before_count, \
            "关联已有流水绝不能新建银行支出"

        # 同一流水重复提交返回原记录（唯一标识幂等）
        again = tools.create_unallocated_repayment({"bank_transaction_id": tx_id})
        assert again["result"]["data"]["repayment"]["id"] == repayment_id

        listed = tools.list_unallocated_repayments({})
        assert listed["ok"] is True, listed
        row = next(item for item in listed["repayments"] if item["id"] == repayment_id)
        assert Decimal(str(row["unallocated_amount"])) == Decimal("10000.00")

        allocated = tools.allocate_repayment({
            "repayment_id": repayment_id,
            "allocations": [
                {"advance_id": advance_a, "amount": "7000.00"},
                {"advance_id": advance_b, "amount": "3000.00"},
            ],
        })
        assert allocated["ok"] is True, allocated
        allocation_ids = [row["id"] for row in allocated["result"]["data"]["allocations"]]
        assert len(allocation_ids) == 2
        assert Decimal(str(allocated["result"]["data"]["unallocated_amount"])) == Decimal("0.00")

        # 分完即出列
        listed_after = tools.list_unallocated_repayments({})
        assert all(item["id"] != repayment_id for item in listed_after["repayments"])

        # 剩余可分配额为 0 时再分配必须被拒
        with pytest.raises(BusinessError) as exceeds:
            tools.allocate_repayment({
                "repayment_id": repayment_id,
                "allocations": [{"advance_id": advance_a, "amount": "0.01"}],
            })
        assert exceeds.value.code == ErrorCode.ALLOCATION_EXCEEDS_REPAYMENT

        # 撤销一条分配明细：待分配额回升，垫付单台账按明细重算
        undone = tools.reverse_repayment_allocation({
            "repayment_id": repayment_id, "allocation_id": allocation_ids[0],
        })
        assert undone["ok"] is True, undone
        assert Decimal(str(undone["result"]["data"]["unallocated_amount"])) == Decimal("7000.00")

        db.expire_all()
        advance_row = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_a).first()
        assert Decimal(str(advance_row.paid_amount_l4)) == Decimal("0")

        # 红冲待分配偿还：只冲凭证，银行流水原样保留，剩余分配明细一并回滚
        reversed_repayment = tools.reverse_unallocated_repayment({"repayment_id": repayment_id})
        assert reversed_repayment["ok"] is True, reversed_repayment
        assert reversed_repayment["result"]["data"]["is_reversed"] is True

        db.expire_all()
        assert db.query(models.BankTransaction).count() == before_count, \
            "红冲待分配偿还不得镜像流水"
        assert db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,  # noqa: E712
        ).count() == 0


class Test待分配偿还参数拒绝:
    def test_不接受金额日期与银行账户(self, mcp, client):
        tools, _ = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        tx_id = _record_outflow(client, bank_id, Decimal("1000"))

        for extra in ({"amount": "9999"}, {"repayment_date": "2026-01-01"},
                      {"bank_account_id": 999}):
            with pytest.raises(BusinessError) as rejected:
                tools.create_unallocated_repayment({"bank_transaction_id": tx_id, **extra})
            assert rejected.value.code == ErrorCode.VALIDATION_ERROR


class Test分配上限与重复:
    def test_不得超过垫付单未还余额且同单只允许一条活跃明细(self, mcp, client):
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        advance_id = _advance_id(tools, 1000.00, "虚构垫付-分配超限")
        tx_id = _record_outflow(client, bank_id, Decimal("5000"))
        created = tools.create_unallocated_repayment({"bank_transaction_id": tx_id})
        repayment_id = created["result"]["data"]["repayment"]["id"]

        with pytest.raises(BusinessError) as too_much:
            tools.allocate_repayment({
                "repayment_id": repayment_id,
                "allocations": [{"advance_id": advance_id, "amount": "1500.00"}],
            })
        assert too_much.value.code == ErrorCode.ALLOCATION_EXCEEDS_ADVANCE_BALANCE

        tools.allocate_repayment({
            "repayment_id": repayment_id,
            "allocations": [{"advance_id": advance_id, "amount": "800.00"}],
        })
        with pytest.raises(BusinessError) as duplicate:
            tools.allocate_repayment({
                "repayment_id": repayment_id,
                "allocations": [{"advance_id": advance_id, "amount": "100.00"}],
            })
        assert duplicate.value.code == ErrorCode.ALLOCATION_DUPLICATE

        db.expire_all()
        assert db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == repayment_id,
            models.PersonalAdvanceRepayment.advance_id.is_(None),
        ).count() == 1


class Test写工具规格与预演:
    """这批工具改走 tool_spec.WriteTool：dry_run 只读不写，正式回执键序不变。"""

    WRITE_TOOLS = (
        "repay_personal_advance",
        "reverse_personal_advance",
        "reverse_personal_advance_repayment",
        "create_unallocated_repayment",
        "reverse_unallocated_repayment",
        "allocate_repayment",
        "reverse_repayment_allocation",
    )

    def test_契约声明dry_run且只读工具不声明(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name in self.WRITE_TOOLS:
            assert "dry_run" in templates[name]["inputSchema"]["properties"], name
        assert "dry_run" not in templates["list_unallocated_repayments"]["inputSchema"]["properties"]

    def test_描述写明预演口径且与参数说明一致(self, mcp):
        """调用方只看描述也该知道 dry_run 怎么用；参数说明同源。"""
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name in self.WRITE_TOOLS:
            template = templates[name]
            assert "dry_run=true" in template["description"], f"{name} 未写明预演口径"
            prop = template["inputSchema"]["properties"]["dry_run"]
            assert prop["type"] == "boolean" and prop["default"] is False
            assert "不写库" in prop["description"], f"{name} 参数说明缺少不写库"

    def test_预演偿还只回显不落库(self, mcp, client):
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        advance_id = _advance_id(tools, 1000.00, "虚构垫付-预演偿还")

        db.expire_all()
        before = (
            db.query(models.PersonalAdvanceRepayment).count(),
            db.query(AccountMove).count(),
            db.query(models.BankTransaction).count(),
        )

        out = tools.repay_personal_advance({
            "advance_id": advance_id, "amount": "100.00",
            "repayment_date": "2026-06-05", "bank_account_id": bank_id,
            "dry_run": True,
        })
        assert out["ok"] is True and out["dry_run"] is True
        assert out["operation"] == "repay_personal_advance"
        assert out["advance_id"] == advance_id
        assert out["amount_with_tax"] == 100.0
        assert out["message"] and out["accounting_hint"]

        db.expire_all()
        after = (
            db.query(models.PersonalAdvanceRepayment).count(),
            db.query(AccountMove).count(),
            db.query(models.BankTransaction).count(),
        )
        assert after == before, "dry_run 必须一笔都不写"

        # 预演过之后正式调用照常落地，回执键序与旧版一致
        done = tools.repay_personal_advance({
            "advance_id": advance_id, "amount": "100.00",
            "repayment_date": "2026-06-05", "bank_account_id": bank_id,
        })
        assert list(done) == ["ok", "operation", "advance_id", "result", "accounting_hint"]

    def test_预演红冲不翻标记(self, mcp):
        tools, db = mcp
        advance_id = _advance_id(tools, 800.00, "虚构垫付-预演红冲")

        out = tools.reverse_personal_advance({"advance_id": advance_id, "dry_run": True})
        assert out["dry_run"] is True and out["advance_id"] == advance_id

        db.expire_all()
        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id).first()
        assert advance is not None and advance.is_reversed is False

class Test预演信封字段:
    """工具信封字段不属于业务输入模型：dry_run 不能在 extra=forbid 模型上被拒。"""

    def test_预演待分配偿还的信封字段不进模型(self, mcp, client):
        """UnallocatedRepaymentCreate 是 extra=forbid：dry_run 是工具信封字段，不得漏进模型。"""
        tools, db = mcp
        bank_id = _seed_bank(client, Decimal("50000"))
        tx_id = _record_outflow(client, bank_id, Decimal("800"))

        db.expire_all()
        before = (db.query(models.PersonalAdvanceRepayment).count(),
                  db.query(AccountMove).count())
        out = tools.create_unallocated_repayment({"bank_transaction_id": tx_id, "dry_run": True})
        assert out["ok"] is True and out["dry_run"] is True
        assert out["operation"] == "create_unallocated_repayment"
        assert out["bank_transaction_id"] == tx_id
        db.expire_all()
        assert (db.query(models.PersonalAdvanceRepayment).count(),
                db.query(AccountMove).count()) == before

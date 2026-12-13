"""MCP 侧补齐项目成本归集全族（此前只能走 HTTP）。

判据落在「与 HTTP 同一个业务入口」：七个工具只做入参转换与结果整形，业务写入一律走
commands.project_commands / commands.project_transfer_commands（与 routers/projects.py
同一批命令），会话、事务与写权限由 tool_dispatcher 提供，工具自己不写真相源表。
全部使用虚构数据与测试独立库，不触真实账本。

返回形状按 OperationResult 实测：标识在 result.entity_id，不是 result.data.id。
"""
import uuid
from decimal import Decimal

import pytest

import models
from enums import ProjectCostTransferStatus
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

NEW_TOOLS = (
    "create_project",
    "create_project_issue",
    "create_project_cost_entry",
    "confirm_project_labor",
    "transfer_project_cost",
    "reverse_project_transfer",
    "list_collectable_advances",
)


@pytest.fixture
def mcp(client, fresh_tables, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。

    fresh_tables 让每个用例从干净账本开始：本模块多处断言 4001/6401 的借贷净额，
    类级重置会让同类的后一个用例叠上前一个用例的凭证。
    """
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _key(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _supplier_id(tools, name):
    return tools.add_supplier({"name": name})["supplier"]["id"]


def _product_id(tools, sku, name="MCP项目成本验证商品"):
    return tools.add_product({
        "name": name, "sku": sku, "category": "商品", "unit": "个",
        "track_inventory": True,
    })["product"]["id"]


def _stocked_product(tools, supplier_id, product_id, quantity=10, unit_price="100.00"):
    """无票采购入库：给实物商品建立账面成本（领用出库必须按移动加权实际成本结转）。"""
    tools.create_no_invoice_purchase({
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
        "idempotency_key": _key("mcp-project-stock"),
    })


def _project_id(tools, name="MCP项目成本验证项目"):
    """create_project 返回 OperationResult，标识在 entity_id。"""
    return tools.create_project({"name": f"{name}-{uuid.uuid4().hex[:8]}",
                                 "status": "active"})["result"]["entity_id"]


def _advance_id(tools, amount, debit_code="4001", description="虚构项目垫付"):
    """create_personal_advance 的 amount 必须给数值：工具直接做 amount <= 0 比较。"""
    created = tools.create_personal_advance({
        "advancer_name": "虚构项目垫付人", "amount": float(amount),
        "advance_date": "2026-06-03", "debit_account_code": debit_code,
        "description": description,
    })
    assert created["ok"] is True, created
    return created["result"]["entity_id"]


def _net(db, code):
    """当前账本某科目的（借方合计, 贷方合计）。"""
    from finance_integration import get_or_create_ledger_id

    ledger_id = get_or_create_ledger_id(db, get_account_id())
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).all()
    debit = sum((Decimal(str(row[0] or 0)) for row in rows), Decimal("0"))
    credit = sum((Decimal(str(row[1] or 0)) for row in rows), Decimal("0"))
    return debit, credit


class Test工具契约登记:
    def test_七个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露；结转类还必须写明借贷科目方向。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, NEW_TOOLS)
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

        descriptions = {t["name"]: t["description"] for t in tools.TOOL_TEMPLATES}
        assert "4001" in descriptions["create_project_issue"]
        assert "6401" in descriptions["transfer_project_cost"]
        assert "4001" in descriptions["transfer_project_cost"]

    def test_参数从后端模型派生(self, mcp):
        """参数面来自后端输入模型；路径参数单列；禁自造字段。"""
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}

        issue = templates["create_project_issue"]["inputSchema"]
        assert issue["additionalProperties"] is False
        assert set(issue["required"]) == {"project_id", "product_id", "quantity", "issue_date"}

        transfer = templates["transfer_project_cost"]["inputSchema"]
        assert set(transfer["required"]) == {"project_id", "transfer_date"}
        assert "entry_ids" in transfer["properties"]

        confirm = templates["confirm_project_labor"]["inputSchema"]
        assert set(confirm["required"]) == {"entry_id", "labor_engagement",
                                           "labor_evidence_source", "labor_evidence_detail"}

        reverse = templates["reverse_project_transfer"]["inputSchema"]
        assert set(reverse["required"]) == {"transfer_id"}

        collectable = templates["list_collectable_advances"]["inputSchema"]
        assert collectable["properties"] == {}
        assert collectable["additionalProperties"] is False


WRITE_TOOLS = (
    "create_project",
    "update_project",
    "create_project_issue",
    "create_project_cost_entry",
    "confirm_project_labor",
    "transfer_project_cost",
    "reverse_project_transfer",
)


class Test写工具规格与预演:
    """这批工具改走 tool_spec.WriteTool：dry_run 只读不写，正式回执键序不变。"""

    def test_契约声明dry_run且只读工具不声明(self, mcp):
        tools, _ = mcp
        templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
        for name in WRITE_TOOLS:
            template = templates[name]
            prop = template["inputSchema"]["properties"]["dry_run"]
            assert prop["type"] == "boolean" and prop["default"] is False, name
            assert "dry_run=true" in template["description"], f"{name} 未写明预演口径"
        assert "dry_run" not in templates["list_collectable_advances"]["inputSchema"]["properties"]

    def test_预演成本归集与确认用工不落库(self, mcp):
        """dry_run 不得写归集行/凭证；确认用工的模型是 extra=forbid，信封字段不能漏进去。"""
        tools, db = mcp
        project_id = _project_id(tools)

        db.expire_all()
        before = (db.query(models.ProjectCostEntry).count(), db.query(AccountMove).count())
        preview = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "outsource_services",
            "amount": "1500.00", "entry_date": "2026-06-05", "channel": "payable",
            "withholding_tax_amount": "0", "dry_run": True,
        })
        assert preview["dry_run"] is True
        assert preview["operation"] == "create_project_cost_entry"
        assert preview["amount_with_tax"] == 1500.0
        db.expire_all()
        assert (db.query(models.ProjectCostEntry).count(),
                db.query(AccountMove).count()) == before, "dry_run 必须一笔都不写"

        advance_id = _advance_id(tools, 700)
        created = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "labor",
            "entry_date": "2026-06-04", "personal_advance_id": advance_id,
            "withholding_tax_amount": "0", "labor_engagement": "用工性质待核",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "虚构：用户口头说明，性质待核",
        })
        entry_id = created["result"]["entity_id"]

        confirm_preview = tools.confirm_project_labor({
            "entry_id": entry_id, "labor_engagement": "一次性劳务",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "虚构：用户 2026-06-05 确认按一次性劳务处理",
            "dry_run": True,
        })
        assert confirm_preview["dry_run"] is True
        assert confirm_preview["entry_id"] == entry_id

        # 预演没有写业务事实：待核人工仍挡结转
        with pytest.raises(BusinessError) as blocked:
            tools.transfer_project_cost({
                "project_id": project_id, "transfer_date": "2026-06-30",
            })
        assert blocked.value.code == ErrorCode.PROJECT_LABOR_ENGAGEMENT_PENDING

    def test_正式回执键序保持(self, mcp):
        tools, _ = mcp
        project_id = _project_id(tools)
        updated = tools.update_project({"project_id": project_id, "status": "closed"})
        assert list(updated) == ["ok", "operation", "project_id", "result", "accounting_hint"]


class Test领用出库与结转:
    def test_领用出库记4001再完工结转6401(self, mcp):
        """完整链路：领用出库 → 借 4001 生产成本 → 完工结转 → 借 6401。"""
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP项目成本供应商")
        product_id = _product_id(tools, f"mcp-proj-{uuid.uuid4().hex[:8]}")
        _stocked_product(tools, supplier_id, product_id, quantity=10, unit_price="100.00")
        project_id = _project_id(tools)

        issued = tools.create_project_issue({
            "project_id": project_id, "product_id": product_id,
            "quantity": 4, "issue_date": "2026-06-02",
            "idempotency_key": _key("mcp-project-issue"),
        })
        assert issued["ok"] is True, issued
        entry_id = issued["result"]["entity_id"]

        db.expire_all()
        entry = db.query(models.ProjectCostEntry).filter(
            models.ProjectCostEntry.id == entry_id).first()
        assert entry is not None
        # 金额取移动加权实际成本（4 × 100），不是调用方手写值
        assert Decimal(str(entry.amount_l1)) == Decimal("400.00")

        # 领用出库：借 4001 / 贷存货科目
        debit_4001, _ = _net(db, "4001")
        assert debit_4001 == Decimal("400.00")

        transferred = tools.transfer_project_cost({
            "project_id": project_id, "transfer_date": "2026-06-30",
        })
        assert transferred["ok"] is True, transferred

        debit_6401, _ = _net(db, "6401")
        assert debit_6401 == Decimal("400.00"), "结转把 4001 全额转到 6401"

    def test_同一幂等键不重复出库(self, mcp):
        """idempotency_key 是业务幂等键：重发同一 key 返回首次结果，不产生第二笔出库。"""
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP项目幂等供应商")
        product_id = _product_id(tools, f"mcp-proj-idem-{uuid.uuid4().hex[:8]}")
        _stocked_product(tools, supplier_id, product_id, quantity=10)
        project_id = _project_id(tools)
        key = _key("mcp-project-idem")

        first = tools.create_project_issue({
            "project_id": project_id, "product_id": product_id,
            "quantity": 2, "issue_date": "2026-06-02", "idempotency_key": key,
        })
        second = tools.create_project_issue({
            "project_id": project_id, "product_id": product_id,
            "quantity": 2, "issue_date": "2026-06-02", "idempotency_key": key,
        })
        assert first["result"]["entity_id"] == second["result"]["entity_id"]

        db.expire_all()
        assert db.query(models.ProjectCostEntry).filter(
            models.ProjectCostEntry.project_id == project_id).count() == 1


class Test成本归集行形态:
    def test_自有通道归集行自建凭证(self, mcp):
        """channel 形态：本行自己过账 借 4001 / 贷通道科目（payable → 2202）。"""
        tools, db = mcp
        project_id = _project_id(tools)

        created = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "outsource_services",
            "amount": "1500.00", "entry_date": "2026-06-05", "channel": "payable",
            "withholding_tax_amount": "0", "notes": "虚构外包服务费",
        })
        assert created["ok"] is True, created

        debit_4001, _ = _net(db, "4001")
        assert debit_4001 == Decimal("1500.00")
        _, credit_2202 = _net(db, "2202")
        assert credit_2202 == Decimal("1500.00")

    def test_引用垫付单不重复过账(self, mcp):
        """引用形态：归集行沿用垫付单已过的凭证，不产生第二张 4001 凭证。"""
        tools, db = mcp
        project_id = _project_id(tools)
        advance_id = _advance_id(tools, 2000, description="虚构项目硬件垫付")

        db.expire_all()
        debit_before, _ = _net(db, "4001")
        moves_before = db.query(AccountMove).count()

        created = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "hardware_no_invoice",
            "entry_date": "2026-06-03", "personal_advance_id": advance_id,
            "withholding_tax_amount": "0",
            "notes": "暂称：项目硬件，日期暂估，明细及票据待核",
        })
        assert created["ok"] is True, created

        db.expire_all()
        debit_after, _ = _net(db, "4001")
        assert debit_after == debit_before, "引用垫付单不得再过一次 4001"
        assert db.query(AccountMove).count() == moves_before, "不得新建凭证"

    def test_引用垫付单时禁止再指定通道与代扣(self, mcp):
        """两种付款形态互斥：同时给 channel 会被明确拒绝，不静默取其一。"""
        tools, _ = mcp
        project_id = _project_id(tools)
        advance_id = _advance_id(tools, 800)

        with pytest.raises(BusinessError) as both:
            tools.create_project_cost_entry({
                "project_id": project_id, "entry_type": "outsource_services",
                "entry_date": "2026-06-03", "personal_advance_id": advance_id,
                "channel": "cash", "withholding_tax_amount": "0",
            })
        assert both.value.code == ErrorCode.VALIDATION_ERROR

        with pytest.raises(BusinessError) as withholding:
            tools.create_project_cost_entry({
                "project_id": project_id, "entry_type": "outsource_services",
                "entry_date": "2026-06-03", "personal_advance_id": advance_id,
                "withholding_tax_amount": "50.00",
            })
        assert withholding.value.code == ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID


class Test待核人工确认与结转阻断:
    def test_待核人工未确认前拒绝结转确认后可结转(self, mcp):
        """待核只许关联垫付单；确认前禁结转，确认后放行。"""
        tools, db = mcp
        project_id = _project_id(tools)
        advance_id = _advance_id(tools, 1200, description="虚构待核人工垫付")

        created = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "labor",
            "entry_date": "2026-06-04", "personal_advance_id": advance_id,
            "withholding_tax_amount": "0",
            "labor_engagement": "用工性质待核",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "虚构：用户口头说明，性质待核",
        })
        assert created["ok"] is True, created
        entry_id = created["result"]["entity_id"]

        with pytest.raises(BusinessError) as blocked:
            tools.transfer_project_cost({
                "project_id": project_id, "transfer_date": "2026-06-30",
            })
        assert blocked.value.code == ErrorCode.PROJECT_LABOR_ENGAGEMENT_PENDING

        confirmed = tools.confirm_project_labor({
            "entry_id": entry_id, "labor_engagement": "一次性劳务",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "虚构：用户 2026-06-05 确认按一次性劳务处理",
        })
        assert confirmed["ok"] is True, confirmed

        transferred = tools.transfer_project_cost({
            "project_id": project_id, "transfer_date": "2026-06-30",
        })
        assert transferred["ok"] is True, transferred

        db.expire_all()
        debit_6401, _ = _net(db, "6401")
        assert debit_6401 == Decimal("1200.00")


class Test结转红冲与候选清单:
    def test_红冲结转批次归集行重新未结转(self, mcp):
        """红冲只翻批次状态，凭证与明细保留（不物理删除）。"""
        tools, db = mcp
        project_id = _project_id(tools)
        created = tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "outsource_services",
            "amount": "900.00", "entry_date": "2026-06-06", "channel": "payable",
            "withholding_tax_amount": "0",
        })
        assert created["ok"] is True, created

        transferred = tools.transfer_project_cost({
            "project_id": project_id, "transfer_date": "2026-06-30",
        })
        transfer_id = transferred["result"]["entity_id"]

        reversed_batch = tools.reverse_project_transfer({
            "transfer_id": transfer_id, "reversal_date": "2026-06-30",
        })
        assert reversed_batch["ok"] is True, reversed_batch

        db.expire_all()
        batch = db.query(models.ProjectCostTransfer).filter(
            models.ProjectCostTransfer.id == transfer_id).first()
        assert batch is not None, "红冲保留批次，不物理删除"
        # 批次状态取真相源 enums.ProjectCostTransferStatus：reversed = 已红冲
        assert batch.status == ProjectCostTransferStatus.REVERSED

        # 归集行重新可结转，且落的是新批次
        again = tools.transfer_project_cost({
            "project_id": project_id, "transfer_date": "2026-07-02",
        })
        assert again["ok"] is True, again
        assert again["result"]["entity_id"] != transfer_id

    def test_候选只列借方4001未冲红且未归集的垫付单(self, mcp):
        """候选清单是「关联哪张」的唯一依据，不能手填金额或单据号。"""
        tools, _ = mcp
        project_id = _project_id(tools)
        collectable = _advance_id(tools, 600, debit_code="4001",
                                  description="虚构可归集硬件垫付")
        not_collectable = _advance_id(tools, 300, debit_code="6601",
                                      description="虚构费用垫付")

        listed = tools.list_collectable_advances({})
        assert listed["ok"] is True, listed
        ids = [item["id"] for item in listed["result"]["items"]]
        assert collectable in ids
        assert not_collectable not in ids, "借方非 4001 的垫付单不是项目成本候选"
        row = next(item for item in listed["result"]["items"] if item["id"] == collectable)
        assert row["collectable"] is True
        assert Decimal(str(row["amount"])) == Decimal("600.00")

        # 归集过之后不再可选
        tools.create_project_cost_entry({
            "project_id": project_id, "entry_type": "hardware_no_invoice",
            "entry_date": "2026-06-07", "personal_advance_id": collectable,
            "withholding_tax_amount": "0",
            "notes": "暂称：项目硬件，日期暂估，明细及票据待核",
        })
        after = tools.list_collectable_advances({})
        row_after = next((item for item in after["result"]["items"]
                          if item["id"] == collectable), None)
        assert row_after is not None
        assert row_after["collectable"] is False
        assert row_after["collected_entry_id"] is not None

"""MCP 会话接缝（#322 候选③）：会话生命周期、事务与审计身份。

放在集成层而不是单元层，是因为这里要验证的行为——`run_write` 自己开 Session、
commit、rollback、close，以及 `execute_command` 写入时的 operator——**本质上是
会话生命周期**。单元层用共享内存 fixture 测不到：`run_write` 自己
`database.SessionLocal()` 开会话，把会话 mock 掉就等于没测被改的东西。

静态判据（工具层不得出现 `SessionLocal(`）在 tests/unit/test_mcp_session_seam_static.py。
"""
import pytest

import database
import models
from errors import BusinessError, ErrorCode
from mcp_server import tool_dispatcher

ACCOUNT_ID = 1


@pytest.fixture
def seam(client, db):
    """选中默认账本并灌好知识目录，返回集成层的 db 会话供断言。

    不自建引擎、不用 SessionLocal：集成层 conftest 已经把 database.SessionLocal
    指向本层专用的临时库，run_write 自开的会话与这里的 db 落在同一个库上。
    """
    from helpers import get_account_id
    from knowledge.catalog import load_default_catalog
    from knowledge.seed import apply_catalog
    from mcp_server import account_context, tools

    database.set_maintenance_mode(True)
    try:
        apply_catalog(db, load_default_catalog())
        db.commit()
    finally:
        database.set_maintenance_mode(False)

    context = tools.get_connection_context({})
    selected = next(row for row in context["accounts"] if row["id"] == get_account_id())
    tools.set_current_account({"account_id": selected["id"], "ledger_uid": selected["ledger_uid"],
                               "instance_id": context["identity"]["instance_id"]})
    try:
        yield db
    finally:
        account_context._current_account_id = 0


# ══════════════════════════════════════════════════════════════
# 1. 只读工具走派发入口仍返回正确数据
# ══════════════════════════════════════════════════════════════
class Test只读工具走派发入口仍返回正确数据:
    def test_知识规则搜索按目标过滤(self, seam):
        """search_knowledge_rules 经 run_readonly 后仍按目标键过滤，并回填规则号。"""
        from mcp_server import tools

        result = tools.search_knowledge_rules({
            "target_type": "report_line", "target_key": "income_statement:1"})
        assert result["ok"] is True
        assert result["items"], "按 income_statement:1 应至少命中一条规则"
        assert result["items"][0]["rule_id"] == "ACC-IS-001"

    def test_覆盖矩阵仍给出完整分类计数(self, seam):
        """get_knowledge_coverage 经 run_readonly 后仍返回六类覆盖矩阵。"""
        from mcp_server import tools

        result = tools.get_knowledge_coverage({})
        assert result["ok"] is True
        # 键集合是返回契约：少一个分类就是行为变了
        assert set(result) >= {"ok", "reports", "accounts", "taxes",
                               "business_scenes", "transaction_scenes", "summary"}
        assert result["summary"]["missing"] == 0

    def test_单条规则按号取回(self, seam):
        """get_knowledge_rule 经 run_readonly 后仍按 rule_id 取回同一条规则。"""
        from mcp_server import tools
        from services import knowledge_rules as service

        agent = tools.get_knowledge_rule({"rule_id": "ACC-IS-001"})
        direct = service.get_rule(seam, "ACC-IS-001")
        assert agent["ok"] is True
        assert agent["rule_id"] == direct["rule_id"]
        assert agent["version"] == direct["version"]
        assert agent["title"] == direct["title"]

    def test_资产负债表仍返回汇总与对账块(self, seam):
        """get_balance_sheet 经 run_readonly 后仍返回 summary/balance_sheet/reconciliation。"""
        from mcp_server import tools

        result = tools.get_balance_sheet({"date": "2026-06-30"})
        assert result["ok"] is True
        assert result["date"] == "2026-06-30"
        assert result["account_id"] == ACCOUNT_ID
        # 三个块的键集合是 agent 依赖的返回契约
        assert set(result) >= {"ok", "date", "account_id", "summary",
                               "balance_sheet", "reconciliation"}
        assert result["reconciliation"]["report_type"] == "balance_sheet"
        # 会计恒等式在空账套下也必须成立
        assert result["summary"]["total_assets"] == \
            result["summary"]["total_liabilities"] + result["summary"]["total_equity"]

    def test_只读工具不写审计日志(self, seam):
        """只读路径不开写权限，也不产生审计记录。"""
        from mcp_server import tools

        before = seam.query(models.OperationLog).count()
        tools.get_balance_sheet({"date": "2026-06-30"})
        tools.get_income_statement({"start_date": "2026-01-01", "end_date": "2026-06-30"})
        tools.search_knowledge_rules({"q": "增值税"})
        assert seam.query(models.OperationLog).count() == before


# ══════════════════════════════════════════════════════════════
# 2. 写工具仍以 operator='ai' 写审计
# ══════════════════════════════════════════════════════════════
class Test写工具仍以ai身份写审计:
    def test_命令层写入记录ai操作员(self, seam):
        """execute_command 路径的审计 operator 必须是 'ai'。

        主数据 ORM 写入（add_product/setup_basic_data）不写 OperationLog，
        所以审计判据用采购单+发票（CreateInvoiceIntake → PostInvoiceIntake）
        这条真实命令链取证。
        """
        from mcp_server import tools

        tools.setup_basic_data({"suppliers": ["接缝供应商甲"]})
        product_id = tools.add_product({
            "name": "接缝票商品", "sku": "SEAM-AUDIT-1", "category": "商品",
            "unit": "个", "track_inventory": True})["product"]["id"]

        before = seam.query(models.OperationLog).count()
        tools.create_purchase_order_with_invoice({
            "supplier_name": "接缝供应商甲", "purchase_date": "2026-06-19",
            "issue_date": "2026-06-19", "invoice_no": "SEAM-AUDIT-1",
            "invoice_type": "special", "amount_with_tax": 1130, "tax_amount": 130,
            "payment_method": "company",
            "items": [{"product_id": product_id, "quantity": 1,
                       "unit_price": 1000, "tax_rate": 0.13}],
        })

        rows = seam.query(models.OperationLog).order_by(
            models.OperationLog.id.asc()).offset(before).all()
        assert rows, "命令层写入必须写审计日志"
        assert {row.operator for row in rows} == {"ai"}, \
            [(row.entity_type, row.operation, row.operator) for row in rows]
        # 审计要覆盖到真实实体，不能只有一张空壳
        assert {"invoice_intake", "invoice"} <= {row.entity_type for row in rows}

    def test_固定资产建卡走命令层并以ai身份写审计(self, seam):
        """create_fixed_asset 经 CreateFixedAssetWithJournal 建卡并过账，审计 operator='ai'。"""
        from mcp_server import tools

        before_log = seam.query(models.OperationLog).count()
        result = tools.create_fixed_asset({
            "name": "接缝设备", "cost": 1000, "purchase_date": "2026-06-01",
            "useful_life": 36, "salvage_rate": 0.05, "category": "电子设备",
            "tax_rate": 0, "payment_method": "company",
        })

        assert result["asset_id"], result
        rows = seam.query(models.OperationLog).order_by(
            models.OperationLog.id.asc()).offset(before_log).all()
        assert rows, "建卡必须写审计日志"
        assert {row.operator for row in rows} == {"ai"}, \
            [(row.entity_type, row.operation, row.operator) for row in rows]
        assert seam.query(models.FixedAsset).count() == 1

    def test_切换纳税人类型落身份记录(self, seam):
        """run_write 路径要把身份变更落进真相源表并标记已确认。"""
        from mcp_server import tools

        tools.switch_taxpayer_type({"taxpayer_type": "general",
                                    "effective_date": "2026-06-17", "basis": "合成身份通知"})

        rows = seam.query(models.TaxpayerTypeHistory).filter(
            models.TaxpayerTypeHistory.account_id == ACCOUNT_ID).all()
        assert rows, "切换纳税人类型必须落身份记录"
        assert rows[-1].taxpayer_type_l3 == "general"
        assert rows[-1].confirmation_status == "confirmed"

    def test_指定主数据写入恰好记一条ai创建日志(self, seam):
        """统一主数据写命令：单条与批量共用同事务审计，每个真实实体恰好一条。"""
        from helpers import uniq
        from mcp_server import tools

        log = models.OperationLog
        last_id = seam.query(log.id).order_by(log.id.desc()).limit(1).scalar() or 0
        product_id = tools.add_product({"name": "接缝商品甲", "sku": "SEAM-001",
                                        "category": "商品", "unit": "个",
                                        "track_inventory": True})["product"]["id"]
        supplier_name = uniq("接缝审计供应商")
        supplier_id = tools.add_supplier({"name": supplier_name})["supplier"]["id"]
        assert seam.query(models.Product).filter_by(
            account_id=ACCOUNT_ID, id=product_id, sku="SEAM-001").count() == 1
        assert seam.query(models.Supplier).filter_by(
            account_id=ACCOUNT_ID, id=supplier_id, name=supplier_name).count() == 1

        rows = seam.query(log).filter(log.id > last_id).order_by(log.id).all()
        assert [
            (r.account_id, r.entity_type, r.entity_id, r.operation, r.operator) for r in rows
        ] == [
            (ACCOUNT_ID, "product", product_id, "create", "ai"),
            (ACCOUNT_ID, "supplier", supplier_id, "create", "ai"),
        ]

        before_setup = seam.query(log).count()
        customer_name = uniq("接缝批量铺底客户")
        setup = tools.setup_basic_data({"customers": [customer_name]})
        assert setup["ok"] is True
        customer_id = setup["result"]["customers"][0]["id"]
        assert seam.query(models.Customer).filter_by(
            account_id=ACCOUNT_ID, id=customer_id, name=customer_name).count() == 1
        assert seam.query(log).count() == before_setup + 1
        latest = seam.query(log).order_by(log.id.desc()).first()
        assert (latest.account_id, latest.entity_type, latest.entity_id, latest.operation, latest.operator) == (
            ACCOUNT_ID, "customer", customer_id, "create", "ai")



# ══════════════════════════════════════════════════════════════
# 3. run_write 的 commit / rollback / close
# ══════════════════════════════════════════════════════════════
class TestRunWrite事务边界:
    def test_成功路径真的提交(self, seam):
        """不抛异常时记录必须落库，且另一条会话看得见（证明 commit 真的发生）。"""
        marker = "提交探针商品"

        def _write_ok(session, aid):
            obj = models.Product(account_id=aid, name=marker, sku="COMMIT-001",
                                 category="商品", unit="个", track_inventory_l3=True)
            session.add(obj)
            session.flush()
            return obj.id

        new_id = tool_dispatcher.run_write(_write_ok, account_id=ACCOUNT_ID)
        assert new_id > 0
        observer = database.SessionLocal()
        try:
            assert observer.query(models.Product).filter(
                models.Product.id == new_id).count() == 1
        finally:
            observer.close()

    def test_函数抛异常时未提交的写入不落库(self, seam):
        """同一事务里写一条再抛异常：异常抛出后库里不能有那条记录。"""
        marker = "回滚探针商品"

        def _write_then_fail(session, aid):
            session.add(models.Product(account_id=aid, name=marker, sku="ROLLBACK-001",
                                       category="商品", unit="个",
                                       track_inventory_l3=True))
            session.flush()
            raise RuntimeError("故意失败，验证回滚")

        with pytest.raises(RuntimeError):
            tool_dispatcher.run_write(_write_then_fail, account_id=ACCOUNT_ID)

        observer = database.SessionLocal()
        try:
            assert observer.query(models.Product).filter(
                models.Product.name == marker).count() == 0, "未提交的写入必须被回滚"
        finally:
            observer.close()

    def test_异常后会话必须显式回滚(self, seam, monkeypatch):
        """删掉 rollback 会让「已 flush 的行」留在会话里，只是恰好被 close 丢掉。

        判据用 Session 的 after_rollback 事件：只有显式 session.rollback() 才触发，
        session.close() 不触发（close 走的是引擎级回滚，实测两者不同）。
        只看最终数据会把「显式 rollback」和「靠 close 兜底」判成一样。
        """
        from sqlalchemy import event
        from sqlalchemy.orm import Session

        calls = []

        def _record(session):
            calls.append("after_rollback")

        # 监听 Session 基类：run_write 自己 new 会话，测试拿不到那个对象
        event.listen(Session, "after_rollback", _record)
        try:
            def _write_then_fail(session, aid):
                session.add(models.Product(account_id=aid, name="残留探针商品",
                                           sku="ROLLBACK-002", category="商品",
                                           unit="个", track_inventory_l3=True))
                session.flush()
                raise RuntimeError("故意失败")

            with pytest.raises(RuntimeError):
                tool_dispatcher.run_write(_write_then_fail, account_id=ACCOUNT_ID)
        finally:
            event.remove(Session, "after_rollback", _record)

        assert calls, "run_write 在异常路径必须显式回滚，不能只靠 close() 兜底"

    def test_业务错误同样回滚且原样透传(self, seam):
        """BusinessError 也要回滚，且不被包装成别的异常类型。"""
        marker = "回滚探针客户"

        def _write_then_raise_business(session, aid):
            session.add(models.Customer(account_id=aid, name=marker))
            session.flush()
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "故意失败"})

        with pytest.raises(BusinessError) as caught:
            tool_dispatcher.run_write(_write_then_raise_business, account_id=ACCOUNT_ID)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR

        observer = database.SessionLocal()
        try:
            assert observer.query(models.Customer).filter(
                models.Customer.name == marker).count() == 0
        finally:
            observer.close()

    def test_异常后会话被关闭(self, seam, monkeypatch):
        """异常路径也必须 close：否则连接泄漏，长跑进程会耗尽连接池。

        判据是 close 是否被调用，不是「close 后再查询会不会抛错」——实测
        Session.close() 之后再次 query 会重开连接，不抛错，拿它当判据是假绿。
        """
        captured = []
        original = tool_dispatcher._open_session

        def _capture():
            session = original()
            closed = []
            original_close = session.close

            def _close():
                closed.append(True)
                original_close()

            session.close = _close
            captured.append((session, closed))
            return session

        def _write_then_fail(session, aid):
            raise RuntimeError("故意失败")

        monkeypatch.setattr(tool_dispatcher, "_open_session", _capture)
        with pytest.raises(RuntimeError):
            tool_dispatcher.run_write(_write_then_fail, account_id=ACCOUNT_ID)

        assert captured, "run_write 必须自己开会话（这是本票收进派发入口的前提）"
        assert captured[0][1], "run_write 异常路径必须关闭会话，不能泄漏连接"

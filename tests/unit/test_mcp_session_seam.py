"""MCP 会话接缝（#322 候选③）：工具不再自开会话，会话与事务收进派发入口。

四条行为钉子 + 一条防回归钉子：
1. 改造后的只读工具仍返回正确数据（知识规则、覆盖矩阵、资产负债表）；
2. 改造后的写工具仍以 operator='ai' 写审计日志（OperationLog）；
3. run_write 在函数抛异常时回滚，不留下半条记录；
4. mcp_server/tools.py 函数体内不得再出现 SessionLocal(（AST 扫描，0 处）。

第 4 条是本票完成与否的机械判据：它拦的不是「写法不好看」，而是工具层重新
长出一条绕过派发入口、自己管事务与写权限的通路。

本模块自建内存库并把 database.SessionLocal 指向它（同 test_knowledge_rules_36
的既有写法）：工具走的是 database.SessionLocal，不指向夹具库就测不到真实路径。
"""
import ast
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
import models
import models_finance  # noqa: F401  注册 ORM 元数据
import models_knowledge  # noqa: F401
from errors import BusinessError, ErrorCode
from mcp_server import tool_dispatcher

TOOLS_PATH = Path(__file__).resolve().parents[2] / "mcp_server" / "tools.py"
ACCOUNT_ID = 1


def _wrap_init(original_init, calls):
    """包一层 SecureSession.__init__，给每个新会话挂 after_rollback 监听。

    在 __init__ 里挂是必须的：run_write 自己 new 会话，测试拿不到那个对象，
    只能从类这一层伸手。
    """
    def _init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        from sqlalchemy import event

        @event.listens_for(self, "after_rollback")
        def _record(session):
            calls.append("after_rollback")

    return _init


@pytest.fixture
def seam(monkeypatch, catalog):
    """隔离内存库 + 默认账本，并把会话工厂换成本库。

    返回一个查询用 session；工具调用期间各自开会话，共享同一个内存连接
    （StaticPool），所以写入对断言可见。
    """
    from factories import ensure_default_account

    engine = create_engine("sqlite:///:memory:",
                           connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    database.Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(class_=database.SecureSession, bind=engine)
    monkeypatch.setattr(database, "SessionLocal", session_factory)
    # account_context 在导入期就把会话工厂绑成了名字（`from database import SessionLocal`），
    # 只换 database 的名字对它无效；夹具一并对齐，否则它仍查旧库。
    from mcp_server import account_context
    monkeypatch.setattr(account_context, "SessionLocal", session_factory)

    database.set_maintenance_mode(True)
    try:
        bootstrap = session_factory()
        ensure_default_account(bootstrap, account_id=ACCOUNT_ID)
        from knowledge.seed import apply_catalog
        apply_catalog(bootstrap, catalog)
        bootstrap.commit()
        bootstrap.close()
    finally:
        database.set_maintenance_mode(False)

    from mcp_server import account_context, tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": ACCOUNT_ID,
                               "instance_id": identity["instance_id"]})

    query = session_factory()
    try:
        yield query
    finally:
        query.close()
        account_context._current_account_id = 0
        engine.dispose()


# ══════════════════════════════════════════════════════════════
# 1. 只读工具仍返回正确数据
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

        主数据 ORM 写入（add_product/setup_basic_data）改造前后都不写 OperationLog，
        所以审计判据只对命令层写入成立；这里用采购单+发票（CreateInvoiceIntake →
        PostInvoiceIntake）这条真实命令链取证。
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

    def test_切换纳税人类型落身份记录(self, seam):
        """execute_command/run_write 路径都要把身份变更落进真相源表。"""
        from mcp_server import tools

        tools.switch_taxpayer_type({"taxpayer_type": "general",
                                    "effective_date": "2026-06-17"})

        rows = seam.query(models.TaxpayerTypeHistory).filter(
            models.TaxpayerTypeHistory.account_id == ACCOUNT_ID).all()
        assert rows, "切换纳税人类型必须落身份记录"
        assert rows[-1].taxpayer_type_l3 == "general"
        assert rows[-1].confirmation_status == "confirmed"

    def test_主数据写入不写审计是既有行为(self, seam):
        """把「主数据 ORM 写入不产生 OperationLog」钉成显式事实。

        这不是本票引入的：add_product/setup_basic_data 直接走 ORM，没有 log_op。
        写成断言是为了让将来「顺手补审计」成为一次有意识的行为变更，
        而不是悄悄改掉 operator 口径。
        """
        from mcp_server import tools

        before = seam.query(models.OperationLog).count()
        tools.add_product({"name": "接缝商品甲", "sku": "SEAM-001", "category": "商品",
                           "unit": "个", "track_inventory": True})
        tools.setup_basic_data({"customers": ["接缝客户甲"]})
        assert seam.query(models.OperationLog).count() == before
        # 但数据确实落库了，证明「没日志」不等于「没写」
        assert seam.query(models.Product).filter(
            models.Product.sku == "SEAM-001").count() == 1


# ══════════════════════════════════════════════════════════════
# 3. run_write 异常回滚
# ══════════════════════════════════════════════════════════════
class TestRunWrite异常回滚:
    def test_函数抛异常时回滚未提交的写入(self, seam):
        """同一事务里写一条再抛异常：异常抛出后库里不能有那条记录。

        只靠「close() 会隐式回滚」测不出显式 rollback 是否还在——两者最终都不落库。
        判据改成观察「事务里已 flush 的行」：抛异常后该行既不在库、也不残留可提交状态。
        """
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
        这样即使最终数据看起来一样，也能分辨显式回滚是否还在。
        """
        from sqlalchemy import event

        calls = []
        monkeypatch.setattr(
            database.SecureSession, "__init__",
            _wrap_init(database.SecureSession.__init__, calls))

        def _write_then_fail(session, aid):
            session.add(models.Product(account_id=aid, name="残留探针商品",
                                       sku="ROLLBACK-002", category="商品",
                                       unit="个", track_inventory_l3=True))
            session.flush()
            raise RuntimeError("故意失败")

        with pytest.raises(RuntimeError):
            tool_dispatcher.run_write(_write_then_fail, account_id=ACCOUNT_ID)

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

    def test_成功路径真的提交(self, seam):
        """对照组：同一写法不抛异常时记录必须落库，证明上面的空不是「根本没写」。"""
        marker = "提交探针商品"

        def _write_ok(session, aid):
            obj = models.Product(account_id=aid, name=marker, sku="COMMIT-001",
                                 category="商品", unit="个", track_inventory_l3=True)
            session.add(obj)
            session.flush()
            return obj.id

        new_id = tool_dispatcher.run_write(_write_ok, account_id=ACCOUNT_ID)
        assert new_id > 0
        # 独立会话确认真的提交了（不是靠本会话 identity map 看到幻觉）
        observer = database.SessionLocal()
        try:
            assert observer.query(models.Product).filter(
                models.Product.id == new_id).count() == 1
        finally:
            observer.close()


# ══════════════════════════════════════════════════════════════
# 4. 防回归钉子：tools.py 函数体内不得再出现 SessionLocal(
# ══════════════════════════════════════════════════════════════
def _session_local_calls(tree):
    """函数体内出现的 SessionLocal( 调用，返回 [(函数名, 行号)]。"""
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                func = sub.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                if name == "SessionLocal":
                    offenders.append((node.name, sub.lineno))
    return offenders


def test_工具层不再自己开数据库会话():
    """mcp_server/tools.py 的函数体里 SessionLocal( 必须是 0 处。

    会话、事务、写权限一律由 tool_dispatcher 的三个入口负责；工具只做入参转换
    与结果整形。出现第二处即意味着有人重新绕开派发入口自己管事务。
    """
    tree = ast.parse(TOOLS_PATH.read_text(encoding="utf-8"))
    offenders = _session_local_calls(tree)
    assert offenders == [], (
        f"mcp_server/tools.py 函数体内仍有自开会话: {offenders}；"
        "请改用 tool_dispatcher.run_readonly / run_write / execute_command")


def test_防回归钉子能抓住真实形状():
    """负样例：把 SessionLocal( 加回函数体，扫描器必须报红（自证判据有效）。"""
    sample = ast.parse(
        "def tool(arguments):\n"
        "    from database import SessionLocal\n"
        "    db = SessionLocal()\n"
        "    return db\n"
    )
    assert _session_local_calls(sample) == [("tool", 3)]

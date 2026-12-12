"""AS-01~AS-07 运行时校验测试

验证 7 条会计实务规则的可执行校验函数能正确:
- 检出违规数据
- 通过合规数据

运行:python -m pytest tests/invariants/test_runtime_checks.py -v
"""
import sys
import pytest
from decimal import Decimal
from datetime import datetime
from pathlib import Path

# 把 backend 加入 sys.path
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="module", autouse=True)
def _load_rules():
    """模块级前置:加载 15 条规则定义"""
    from rules import load_all_rules
    load_all_rules()


# ═══════════════════════════════════════════════════════════════
# AS-02: 价税分离(最易测试,无需 db)
# ═══════════════════════════════════════════════════════════════

class TestAS02价税分离:
    """AS-02 校验:发票三段平衡"""

    def test_三段平衡无违规(self, db):
        from rules import validate_rules_runtime
        from models import Invoice

        inv = Invoice(
            account_id=1,
            invoice_no="TEST-AS02-OK",
            direction="out",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("100.00"),
            tax_amount_l1=Decimal("13.00"),
            amount_with_tax_l1=Decimal("113.00"),
            counterparty_name="测试客户",
            issue_date_l1=datetime(2026, 6, 1),
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()

        vs = validate_rules_runtime(db, "AS-02", {"invoice_id": inv.id})
        assert len(vs) == 0, f"三段平衡应无违规,实际 {[v.message for v in vs]}"

    def test_三段不平报违规(self, db):
        from rules import validate_rules_runtime
        from models import Invoice

        inv = Invoice(
            account_id=1,
            invoice_no="TEST-AS02-BAD",
            direction="out",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("100.00"),
            tax_amount_l1=Decimal("13.00"),
            amount_with_tax_l1=Decimal("114.00"),  # 故意不平
            counterparty_name="测试客户",
            issue_date_l1=datetime(2026, 6, 1),
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()

        vs = validate_rules_runtime(db, "AS-02", {"invoice_id": inv.id})
        assert len(vs) == 1
        assert "三段不平" in vs[0].message
        assert vs[0].rule_id == "AS-02"

    def test_税率非法报违规(self, db):
        from rules import validate_rules_runtime
        from models import Invoice

        inv = Invoice(
            account_id=1,
            invoice_no="TEST-AS02-RATE",
            direction="out",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.15"),  # 非法税率
            amount_without_tax_l1=Decimal("100.00"),
            tax_amount_l1=Decimal("15.00"),
            amount_with_tax_l1=Decimal("115.00"),
            counterparty_name="测试客户",
            issue_date_l1=datetime(2026, 6, 1),
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()

        vs = validate_rules_runtime(db, "AS-02", {"invoice_id": inv.id})
        # 三段平衡通过,但税率非法
        rate_vs = [v for v in vs if "税率" in v.message]
        assert len(rate_vs) == 1
        assert "0.15" in rate_vs[0].message

    def test_发票不存在无违规(self, db):
        from rules import validate_rules_runtime
        vs = validate_rules_runtime(db, "AS-02", {"invoice_id": 99999})
        assert len(vs) == 0


# ═══════════════════════════════════════════════════════════════
# AS-06: 增值税红字冲减
# ═══════════════════════════════════════════════════════════════

class TestAS06红字冲减:
    """AS-06 校验:红字发票金额为负"""

    def test_红字发票金额为正报违规(self, db):
        from rules import validate_rules_runtime
        from models import Invoice

        inv = Invoice(
            account_id=1,
            invoice_no="H-TEST-AS06-BAD",  # 红字发票前缀
            direction="out",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("100.00"),  # 应为负
            tax_amount_l1=Decimal("13.00"),  # 应为负
            amount_with_tax_l1=Decimal("113.00"),  # 应为负
            counterparty_name="测试客户",
            issue_date_l1=datetime(2026, 6, 1),
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()

        vs = validate_rules_runtime(db, "AS-06", {"invoice_id": inv.id})
        assert len(vs) == 2  # 不含税 + 税额 都应为负
        assert all(v.rule_id == "AS-06" for v in vs)

    @pytest.mark.parametrize("invoice_no, net, tax, gross, label", [
        pytest.param("H-TEST-AS06-OK", "-100.00", "-13.00", "-113.00",
                     "红字发票金额为负", id="red_negative"),
        pytest.param("NORMAL-TEST-AS06", "100.00", "13.00", "113.00",
                     "普通发票不校验红字", id="normal"),
    ])
    def test_as06_zero_violation(self, db, invoice_no, net, tax, gross, label):
        """AS-06 的两个零违规分支：红字金额为负、普通发票不适用。

        两档只有金额符号不同，断言同为「零违规」。
        """
        from rules import validate_rules_runtime
        from models import Invoice

        inv = Invoice(
            account_id=1,
            invoice_no=invoice_no,
            direction="out",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal(net),
            tax_amount_l1=Decimal(tax),
            amount_with_tax_l1=Decimal(gross),
            counterparty_name="测试客户",
            issue_date_l1=datetime(2026, 6, 1),
            certification_status_l3='n_a',
            change_type_l1='normal',
            is_red_invoice=False,
            review_status_l1='not_required',
        )
        db.add(inv)
        db.commit()

        vs = validate_rules_runtime(db, "AS-06", {"invoice_id": inv.id})
        assert len(vs) == 0, f"{label}: {[v.message for v in vs]}"


# ═══════════════════════════════════════════════════════════════
# AS-01: 资产负债恒等式
# ═══════════════════════════════════════════════════════════════

class TestAS01资产负债恒等式:
    """打桩资产负债表，只钉「缺金额键」这一支：报违规，不折 0 报平衡。"""

    def _check(self, monkeypatch, sheet):
        import services.report_statements as report_statements_module
        from rules import validate_rules_runtime
        monkeypatch.setattr(report_statements_module, "read_balance_sheet",
                            lambda *args, **kwargs: sheet)
        return validate_rules_runtime(
            db=None, rule_id="AS-01",
            context={"report_date": "2026-06-30", "account_id": 1})

    def test_平衡无违规(self, monkeypatch):
        vs = self._check(monkeypatch, {"total_assets": Decimal("100"),
                                       "total_liabilities": Decimal("60"),
                                       "total_equity": Decimal("40")})
        assert vs == [], [v.message for v in vs]

    @pytest.mark.parametrize("missing_key", ["total_assets", "total_liabilities", "total_equity"])
    def test_缺金额键报违规不报平衡(self, monkeypatch, missing_key):
        """资产 100、负债 100、权益缺键：折 0 会算出 100 ≠ 100 + 0，报「不平」而把缺字段说成差额；
        资产 0、负债 100 缺键、权益 0：折 0 会算成 0 = 0 + 0，真不平被漏报。
        两种都应报「缺字段」，而不是给出恒等式差额。"""
        sheet = {"total_assets": Decimal("100"),
                 "total_liabilities": Decimal("100"),
                 "total_equity": Decimal("100")}
        del sheet[missing_key]
        vs = self._check(monkeypatch, sheet)
        assert len(vs) == 1, [v.message for v in vs]
        assert "缺金额字段" in vs[0].message
        assert vs[0].detail["missing_fields"] == [missing_key]
        assert "BS 不平" not in vs[0].message

    def test_报表生成失败报违规(self, monkeypatch):
        import services.report_statements as report_statements_module
        from rules import validate_rules_runtime

        def _boom(*args, **kwargs):
            raise RuntimeError("engine down")
        monkeypatch.setattr(report_statements_module, "read_balance_sheet", _boom)
        vs = validate_rules_runtime(
            db=None, rule_id="AS-01",
            context={"report_date": "2026-06-30", "account_id": 1})
        assert len(vs) == 1
        assert "BS 生成失败" in vs[0].message


# ═══════════════════════════════════════════════════════════════
# API 完整性
# ═══════════════════════════════════════════════════════════════

class TestAPI完整性:
    """验证 validate_rules_runtime API 行为"""

    def test_未知规则返回违规(self, db):
        from rules import validate_rules_runtime
        vs = validate_rules_runtime(db, "AS-99", {})
        assert len(vs) == 1
        assert "无运行时校验函数" in vs[0].message

    def test_无context字段时不报错(self, db):
        """空 context 不猜事实：逐条规则都必须返回精确空违规列表。"""
        from rules import validate_rules_runtime
        for rule_id in ["AS-01", "AS-02", "AS-03", "AS-04", "AS-05", "AS-06", "AS-07"]:
            vs = validate_rules_runtime(db, rule_id, {})
            assert vs == [], f"{rule_id} 空 context 应无违规，实际 {[v.message for v in vs]}"

    def test_validate_all_runtime不抛异常(self, db):
        """validate_all_runtime 对空 context 应返回精确空结果。"""
        from rules import validate_all_runtime
        vs = validate_all_runtime(db, {})
        assert vs == [], [v.message for v in vs]

    def test_8条规则全部注册(self):
        """运行时校验表恰好是 AS-01~07 + AS-15 这 8 条，不多不少。

        原名字写「7 条」，但断言集合一直是 8 个 ID（AS-15 是后来并入的），
        名字与断言不一致，已按实际改正。
        """
        from rules import RUNTIME_CHECKS
        expected = {"AS-01", "AS-02", "AS-03", "AS-04", "AS-05", "AS-06", "AS-07", "AS-15"}
        assert set(RUNTIME_CHECKS.keys()) == expected

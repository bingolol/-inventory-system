"""所得税报表测试 — 会计准则口径（利润表说话）

测试 routers/income_tax.py 和 crud/finance/tax_declarations.py 的所得税计算：
- 收入/成本/费用/利润全部取自《小企业会计准则》利润表（总账科目）。
- 确保企业所得税申报数据与财务报表一致。
"""
import pytest
from decimal import Decimal
from datetime import datetime, date

import models
import models_finance
from finance_integration import get_or_create_ledger_id
from crud.finance import generate_income_tax_prepayment
from tests.factories import ensure_identity_baseline, seed_qualification_fact


@pytest.fixture
def seed_data(db):
    """创建测试基础数据：账本、标准科目、一期凭证。"""
    account = models.Account(
        id=1, name="测试账本", type="company", code="test",
        taxpayer_type_l3="small_scale",
        urban_tax_rate_tier_l3="city",
    )
    db.add(account)
    db.flush()
    ensure_identity_baseline(db, account)

    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, account.id)
    ledger_id = get_or_create_ledger_id(db, account.id)

    # 获取需要使用的科目 ID
    def _la(code):
        return db.query(models_finance.LedgerAccount).filter(
            models_finance.LedgerAccount.ledger_id == ledger_id,
            models_finance.LedgerAccount.code == code
        ).first().id

    # 模拟一期业务凭证：
    # 1) 确认收入 10000（借：应收账款 10000 / 贷：主营业务收入 10000）
    move1 = models_finance.AccountMove(
        ledger_id=ledger_id, name="确认收入", move_type="manual",
        date_l1=date(2026, 1, 15), state="posted"
    )
    db.add(move1)
    db.flush()
    db.add_all([
        models_finance.AccountMoveLine(move_id=move1.id, ledger_account_id=_la("1122"), debit_l2=Decimal("10000"), credit_l2=Decimal("0")),
        models_finance.AccountMoveLine(move_id=move1.id, ledger_account_id=_la("6001"), debit_l2=Decimal("0"), credit_l2=Decimal("10000")),
    ])

    # 2) 结转销售成本 5000（借：主营业务成本 5000 / 贷：库存商品 5000）
    move2 = models_finance.AccountMove(
        ledger_id=ledger_id, name="结转成本", move_type="manual",
        date_l1=date(2026, 1, 15), state="posted"
    )
    db.add(move2)
    db.flush()
    db.add_all([
        models_finance.AccountMoveLine(move_id=move2.id, ledger_account_id=_la("6401"), debit_l2=Decimal("5000"), credit_l2=Decimal("0")),
        models_finance.AccountMoveLine(move_id=move2.id, ledger_account_id=_la("1405"), debit_l2=Decimal("0"), credit_l2=Decimal("5000")),
    ])

    # 3) 计提附加税 300（借：税金及附加 300 / 贷：应交税费-城建税/教育费附加/地方教育附加）
    move3 = models_finance.AccountMove(
        ledger_id=ledger_id, name="计提附加税", move_type="manual",
        date_l1=date(2026, 1, 31), state="posted"
    )
    db.add(move3)
    db.flush()
    db.add_all([
        models_finance.AccountMoveLine(move_id=move3.id, ledger_account_id=_la("6403"), debit_l2=Decimal("300"), credit_l2=Decimal("0")),
        models_finance.AccountMoveLine(move_id=move3.id, ledger_account_id=_la("222110"), debit_l2=Decimal("0"), credit_l2=Decimal("150")),
        models_finance.AccountMoveLine(move_id=move3.id, ledger_account_id=_la("222111"), debit_l2=Decimal("0"), credit_l2=Decimal("90")),
        models_finance.AccountMoveLine(move_id=move3.id, ledger_account_id=_la("222112"), debit_l2=Decimal("0"), credit_l2=Decimal("60")),
    ])

    # 4) 发生管理费用 2000（借：管理费用 2000 / 贷：银行存款 2000）
    move4 = models_finance.AccountMove(
        ledger_id=ledger_id, name="支付费用", move_type="manual",
        date_l1=date(2026, 2, 1), state="posted"
    )
    db.add(move4)
    db.flush()
    db.add_all([
        models_finance.AccountMoveLine(move_id=move4.id, ledger_account_id=_la("6601"), debit_l2=Decimal("2000"), credit_l2=Decimal("0")),
        models_finance.AccountMoveLine(move_id=move4.id, ledger_account_id=_la("1002"), debit_l2=Decimal("0"), credit_l2=Decimal("2000")),
    ])

    db.commit()
    return {"account_id": account.id, "ledger_id": ledger_id}


class TestIncomeTaxCaliber:
    def test_tax_caliber_uses_income_statement(self, db, seed_data):
        """会计准则口径：收入/成本取自利润表"""
        from routers.income_tax import get_income_tax_report
        import asyncio

        report = asyncio.run(get_income_tax_report(
            year=2026, quarter=None, db=db, account_id=1
        ))
        # 营业收入 = 总账 6001 贷方 = 10000
        assert report.total_revenue_l1 == Decimal("10000.00")
        # 营业成本 = 总账 6401 借方 = 5000
        assert report.total_cost == Decimal("5000.00")
        # 毛利 = 10000 - 5000 = 5000
        assert report.gross_profit == Decimal("5000.00")
        # 期间费用 = 6601 = 2000（不含税金及附加 300）
        assert report.operating_expenses == Decimal("2000.00")
        # 应纳税所得额 = 利润总额 = 10000 - 5000 - 300 - 2000 = 2700
        assert report.taxable_income == Decimal("2700.00")

    def test_prepayment_uses_income_statement(self, db, seed_data):
        """预缴表：会计准则口径取数（五个字段都来自利润表）。"""
        result = generate_income_tax_prepayment(db, 1, 2026, 1)
        # 营业收入 = 10000
        assert result["operating_revenue"] == Decimal("10000.00")
        # 营业成本 = 5000
        assert result["operating_cost"] == Decimal("5000.00")
        # 注意：这个键名叫 gross_profit，但装的**不是毛利**，是利润总额。
        # 生产端 tax_declarations.py:708 取的是 is_data["gross_profit_total"]
        # 并注明「利润总额」，对应预缴表第 10 行口径。键名与语义不符属接口命名问题，
        # 改动会牵动申报表消费方，此处按现状断言并在注释里点明。
        assert result["gross_profit"] == Decimal("2700.00")
        # 期间费用 = 2000
        assert result["operating_expenses"] == Decimal("2000.00")
        # 税金及附加 = 300
        assert result["tax_and_surcharge"] == Decimal("300.00")


class TestMissingAccountNoGuess:
    """#161：账本行取不到时不得编造主体画像。

    利润表内部的 LedgerSnapshot 会先抛 ACCOUNT_NOT_FOUND，掩盖本函数自己的兜底
    分支；这里打桩利润表，单独验证"账本缺失即报错"不依赖上游副作用。
    """

    def test_missing_account_raises_even_when_statement_is_available(self, db, monkeypatch):
        from errors import BusinessError, ErrorCode
        import services.report_statements as report_statements_module

        monkeypatch.setattr(report_statements_module, "read_income_statement",
                            lambda *args, **kwargs: {})

        with pytest.raises(BusinessError) as exc:
            generate_income_tax_prepayment(db, 999, 2026, 1)
        assert exc.value.code == ErrorCode.ACCOUNT_NOT_FOUND

    @pytest.mark.parametrize("missing_key", [
        "revenue", "cost_of_goods_sold", "tax_surcharges",
        "total_operating_expenses", "gross_profit_total",
    ])
    def test_missing_statement_field_raises_instead_of_zero(self, db, seed_data, monkeypatch, missing_key):
        """利润表缺任何一个底数键都报 TRUTH_SOURCE_FIELD_MISSING，不按 0 算出预缴表。"""
        from errors import BusinessError, ErrorCode
        import services.report_statements as report_statements_module

        full = {"revenue": Decimal("10000"), "cost_of_goods_sold": Decimal("5000"),
                "tax_surcharges": Decimal("300"), "total_operating_expenses": Decimal("2300"),
                "gross_profit_total": Decimal("2700")}
        monkeypatch.setattr(report_statements_module, "read_income_statement",
                            lambda *args, **kwargs: {k: v for k, v in full.items() if k != missing_key})

        with pytest.raises(BusinessError) as exc:
            generate_income_tax_prepayment(db, 1, 2026, 1)
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == missing_key


class TestGeneralTaxpayerSmallMicroConvergence:
    """GT-D02：一般纳税人身份 + 利润 ≤300 万，月结与 A200000 必须同一口径。

    修复前 A200000 路径不调用 refine_small_micro：同一事实月结 840.64、
    申报表 4203.20、减免填 0。收敛后两条路都经 policy.calculate_income_tax。
    """

    def test_month_close_and_prepayment_agree(self, db):
        from engine_income_tax import IncomeTaxEngine

        account = models.Account(
            id=2, name="一般纳税人小微", type="company", code="gen-smallmicro",
            taxpayer_type_l3="general", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.flush()
        db.add(models.TaxpayerTypeHistory(
            account_id=2, taxpayer_type_l3="general",
            effective_period="2025-12", effective_date=date(2025, 12, 1),
            basis="测试基线", confirmation_status="confirmed",
            confirmed_at=datetime(2025, 12, 1), is_initial=True))
        db.flush()
        # P0-2 接线：月结（2026-03）与预缴表（2026 Q1）都按预缴口径事实判定资格，
        # 种已核实符合的合法事实，两路才同按 5% 出数（GT-D02 收敛的前提）。
        seed_qualification_fact(db, 2, caliber="prepayment", year=2026, quarter=1)

        from test_support.accounts import initialize_test_chart
        initialize_test_chart(db, 2)
        ledger_id = get_or_create_ledger_id(db, 2)

        def _la(code):
            return db.query(models_finance.LedgerAccount).filter(
                models_finance.LedgerAccount.ledger_id == ledger_id,
                models_finance.LedgerAccount.code == code).first().id

        # 收入 10000、成本 5000、费用 2000 → 利润 3000（低于 300 万小微门槛）
        for name, day, lines in [
            ("确认收入", date(2026, 3, 10),
             [("1122", "10000", "0"), ("6001", "0", "10000")]),
            ("结转成本", date(2026, 3, 10),
             [("6401", "5000", "0"), ("1405", "0", "5000")]),
            ("支付费用", date(2026, 3, 20),
             [("6601", "2000", "0"), ("1002", "0", "2000")]),
        ]:
            move = models_finance.AccountMove(
                ledger_id=ledger_id, name=name, move_type="manual",
                date_l1=day, state="posted")
            db.add(move)
            db.flush()
            db.add_all([
                models_finance.AccountMoveLine(
                    move_id=move.id, ledger_account_id=_la(code),
                    debit_l2=Decimal(debit), credit_l2=Decimal(credit))
                for code, debit, credit in lines
            ])
        db.commit()

        month = IncomeTaxEngine(db).calculate(2, "2026-03")
        prepay = generate_income_tax_prepayment(db, 2, 2026, 1)

        # 3000 × 25% × 20% = 150；减免 = 法定 750 − 150 = 600
        assert month.tax_payable_l2 == Decimal("150.00")
        assert prepay["actual_tax_payable"] == Decimal("150.00")
        assert prepay["small_micro_discount"] == Decimal("600.00")
        assert month.trace["rate"]["final_type"] == "small_micro"

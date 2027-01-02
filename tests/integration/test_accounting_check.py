"""集成测试：会计准则检查 (routers/accounting_check.py)"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
import models_finance
from crud.finance.tax_declarations import (
    declared_amount_for, load_declared_values, resolve_declaration_periods,
)
from engine_tax_check import TaxCheckEngine
from helpers import make_headers

HEADERS = make_headers()

_DEP_Q = "original_value=12000&salvage_rate=0.05&useful_life=12&months_used=3"


class TestInvoiceAmountsCheckRemoved:
    def test_invoice_amounts_check_is_gone(self, client):
        """发票金额自检已下线：它只拿含税金额与税额两个入参自减自加，结论恒为「平衡」。

        三件套是否平衡由写入时的 AccountingEngine.validate_invoice_amounts 校验；
        这里钉住下线结果，避免自证式检查被重新接回。
        """
        resp = client.get("/api/accounting/invoice-amounts?amount_with_tax=103&tax_amount=3",
                          headers=HEADERS)
        assert resp.status_code == 404, resp.text
        from services import accounting_checks
        assert not hasattr(accounting_checks, "invoice_amounts_check")


class TestCheckDepreciation:
    @pytest.mark.parametrize(
        "method",
        ["年限平均法", "双倍余额递减法", "年数总和法"],
        ids=["straight_line", "double_declining", "sum_of_years"],
    )
    def test_valid_depreciation(self, client, method):
        resp = client.get(f"/api/accounting/depreciation?method={method}&{_DEP_Q}", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["valid"] is True

    @pytest.mark.parametrize(
        "query,expected_fragment",
        [
            (f"method=未知法&{_DEP_Q}", "不支持"),
            (f"method=年限平均法&original_value=0&salvage_rate=0.05&useful_life=12&months_used=3",
             "原值必须大于0"),
        ],
        ids=["未知折旧方法", "原值非正"],
    )
    def test_invalid_depreciation(self, client, query, expected_fragment):
        resp = client.get(f"/api/accounting/depreciation?{query}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert expected_fragment in data["violations"][0]


class TestCheckAmortization:
    def test_valid_amortization(self, client):
        resp = client.get("/api/accounting/amortization?original_value=60000&useful_life=60&months_used=12", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_invalid_amortization_params(self, client):
        resp = client.get("/api/accounting/amortization?original_value=0&useful_life=60&months_used=0", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert "原值必须大于0" in data["violations"][0]


@pytest.mark.golden
class TestCheckVat:
    @pytest.mark.parametrize(
        "query",
        [
            "total_revenue_l1=100000&taxpayer_type=general&input_tax_l1=3000&output_tax_l1=13000&ref_date=2026-06-30",
            "total_revenue_l1=100000&taxpayer_type=small_scale&ref_date=2026-06-30",
        ],
        ids=["general", "small_scale"],
    )
    def test_vat_valid(self, client, query):
        resp = client.get(f"/api/accounting/vat?{query}", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["valid"] is True


class TestCheckVatHistoricalProfile:
    def test_vat_uses_period_profile(self, client, db):
        """现已转一般：按 ref_date 回溯 2024 年仍按小规模判断。"""
        from models import Account, TaxpayerTypeHistory

        account = Account(
            id=99, name="历史画像测试", code="hist-test", type="company",
            taxpayer_type_l3="general",
        urban_tax_rate_tier_l3='city',
        )
        db.add(account)
        db.flush()
        db.add(TaxpayerTypeHistory(
            account_id=99, taxpayer_type_l3="small_scale", effective_period="2024-01",
            effective_date=date(2024, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
        db.add(TaxpayerTypeHistory(
            account_id=99, taxpayer_type_l3="general", effective_period="2026-01",
            effective_date=date(2026, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
        db.commit()

        headers = {**HEADERS, "X-Account-ID": "99"}
        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&ref_date=2024-06-30",
            headers=headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True
        assert data["result"]["ordinary_tax"] == 0.0
        assert data["result"]["is_at_or_above_threshold"] is False


class TestCheckIncomeTax:
    @pytest.mark.parametrize(
        "query",
        [
            "profit=200000&taxpayer_type=small_micro&ref_date=2026-06-30",
            "profit=500000&taxpayer_type=general&ref_date=2026-06-30",
        ],
        ids=["small_micro", "general"],
    )
    def test_income_tax_valid(self, client, query):
        resp = client.get(f"/api/accounting/income-tax?{query}", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["valid"] is True


class TestCheckIncomeTaxHistoricalProfile:
    """G-36：所得税检查端点按所属期取身份，附加税减半取自营账配置（BR-25）。"""

    @staticmethod
    def _account_with_identity_change(db, account_id: int, surcharge_halved: bool):
        """当前是一般纳税人，2024 年时还是小规模；减半标记由账本配置给定。"""
        from models import Account, TaxpayerTypeHistory

        db.add(Account(
            id=account_id, name=f"跨期身份测试 {account_id}", code=f"g36-{account_id}",
            type="company", taxpayer_type_l3="general",
            surcharge_halved_l3=surcharge_halved,
        urban_tax_rate_tier_l3='city',
            # GT-D10：小规模同样要过人数/资产两道门，给合法小微事实
            employee_count_l3=10, total_assets_l3=1000000,
        ))
        db.flush()
        db.add(TaxpayerTypeHistory(
            account_id=account_id, taxpayer_type_l3="small_scale", effective_period="2024-01",
            effective_date=date(2024, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
        db.add(TaxpayerTypeHistory(
            account_id=account_id, taxpayer_type_l3="general", effective_period="2026-01",
            effective_date=date(2026, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1), is_initial=False))
        db.commit()
        return {**HEADERS, "X-Account-ID": str(account_id)}

    def test_income_tax_uses_period_identity(self, client, db):
        """同一账本：2024 小规模且在门槛内→小型微利；2026 一般且利润超 300 万→法定 25%。"""
        headers = self._account_with_identity_change(db, 101, False)

        before = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2024-06-30", headers=headers)
        after = client.get(
            "/api/accounting/income-tax?profit=4000000&ref_date=2026-06-30", headers=headers)

        assert before.status_code == 200
        assert before.json()["result"]["tax_payable"] == 25000.0
        assert "小型微利企业减免" in before.json()["result"]["reduction_item"]
        assert after.status_code == 200
        assert after.json()["result"]["tax_payable"] == 1000000.0

    def test_income_tax_rejects_unresolvable_identity(self, client, db):
        """无身份记录时不得回退当前 L3 字段猜测，按既有错误通道报错。"""
        from models import Account

        db.add(Account(id=102, name="无身份记录测试", code="g36-none",
                       type="company", taxpayer_type_l3="general", urban_tax_rate_tier_l3='city'))
        db.commit()

        resp = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2026-06-30",
            headers={**HEADERS, "X-Account-ID": "102"})

        assert resp.status_code == 409
        error = resp.json()["error"]
        assert error["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
        assert error["data"]["reason"] == "no_record"

    @pytest.mark.parametrize("account_id, halved, ref_date", [
        pytest.param(103, False, "2024-06-30", id="未减半-2024"),
        pytest.param(104, True, "2026-06-30", id="减半-2026"),
    ])
    def test_income_tax_surcharge_halved_from_account_config(
            self, client, db, account_id, halved, ref_date):
        """减半只认账本配置，不按属期身份推导：配置什么就回显什么。

        两档的 ref_date 不同（2024 属期 vs 2026 属期），是身份期差异，
        合并时一并作为参数保留，不只保留布尔值。
        """
        headers = self._account_with_identity_change(db, account_id, halved)

        resp = client.get(
            f"/api/accounting/income-tax?profit=200000&ref_date={ref_date}", headers=headers)

        assert resp.status_code == 200
        assert resp.json()["result"]["surcharge_halved_l3"] is halved

    def test_vat_surcharge_halved_from_account_config(self, client, db):
        """显式传小规模也不推导减半；减半只认账本配置。"""
        headers = self._account_with_identity_change(db, 105, False)

        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=small_scale"
            "&ref_date=2026-06-30", headers=headers)

        assert resp.status_code == 200
        assert resp.json()["result"]["surcharge_halved_l3"] is False


class TestCheckRequiresRefDate:
    """BR-21：政策所属期由调用方显式传入，禁止按当前日期兜底。"""

    def test_vat_requires_ref_date(self, client):
        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=general&output_tax_l1=13000",
            headers=HEADERS,
        )
        assert resp.status_code == 422
        assert "ref_date" in resp.json()["error"]["data"]["fields"]

    def test_income_tax_requires_ref_date(self, client):
        resp = client.get(
            "/api/accounting/income-tax?profit=200000&taxpayer_type=small_micro",
            headers=HEADERS,
        )
        assert resp.status_code == 422
        assert "ref_date" in resp.json()["error"]["data"]["fields"]


class TestCheckBalanceSheet:
    def test_balance_sheet_valid(self, client):
        """空账本：接口可达、结论为平衡、无缺口。

        恒等式在 0 == 0 + 0 时也成立，所以这条**不能**证明「平衡判得对」；
        有非零金额的判别用例在 test_finance_api.py::test_balance_sheet_reflects_posted_sale。
        """
        resp = client.get("/api/accounting/balance-sheet?date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True, data
        assert data["missing_fields"] == [], data
        result = data["result"]
        assert Decimal(str(result["total_assets"])) == (
            Decimal(str(result["total_liabilities"])) + Decimal(str(result["total_equity"]))), data


class TestCheckIncomeStatement:
    def test_income_statement_valid(self, client):
        resp = client.get("/api/accounting/income-statement?start_date=2026-01-01&end_date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True, data
        assert data["missing_fields"] == [], data
        assert data["result"], data


class TestCheckCashFlow:
    def test_cash_flow_valid(self, client):
        resp = client.get("/api/accounting/cash-flow?start_date=2026-01-01&end_date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True, data
        assert data["missing_fields"] == [], data
        assert data["result"], data


# ═══ #157 税务核对外部对照基准跟随增值税实际申报数 ═══
# Golden（与 #133 同源）：3 张 1% 专票票面税额合计 71.28；
# 小规模分段重算 7128.72×1%=71.2872 → ROUND_HALF_UP → 71.29（建议值）。
# 真实 2026-Q1 快照：建议 71.29 / 实际申报 71.28（verified）。
# 核对装载（load_declared_values）必须跟随实际申报数，
# 与缴款基准（declared_amount_for）同口径，否则外部填 71.28 会报 0.01 差异。
GOLDEN_SUGGESTED = Decimal("71.29")
GOLDEN_DECLARED = Decimal("71.28")


def _seed_golden_vat_row(db, declared_vat_l1):
    """每例独立历史合成快照。只插入首次事实，绝不重写已锁定申报。"""
    assert db.query(models_finance.VATDeclaration).filter_by(
        account_id=1, period="2026-Q1").count() == 0
    row = models_finance.VATDeclaration(
        account_id=1, period="2026-Q1", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("7128.72"), output_tax_l1=Decimal("71.28"),
        # 3张1%专票合计71.28；不拿其他票据或总数替代。
        output_tax_special_l1=Decimal("71.28"),
        input_tax_l1=Decimal("0"), vat_payable_l1=GOLDEN_SUGGESTED,
        declared_vat_l1=declared_vat_l1,
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
        verification_status="verified" if declared_vat_l1 is not None else "pending",
        declared_at=datetime(2026, 4, 7, 9, 0) if declared_vat_l1 is not None else None,
        source_evidence="合成历史申报表实际申报应缴71.28" if declared_vat_l1 is not None else "",
        snapshot_at=datetime(2026, 4, 7, 9, 0), created_at=datetime(2026, 4, 7, 9, 0),
    )
    db.add(row)
    db.commit()
    return row


def _seed_golden_invoices(db):
    """3 张 1% 专票：销售额合计 7128.72、票面税额合计 71.28。"""
    for i in range(3):
        db.add(models.Invoice(
            account_id=1, invoice_no=f"SPEC-GOLDEN-{i}", direction="out",
            invoice_type="special", tax_rate_l1=Decimal("0.01"),
            amount_without_tax_l1=Decimal("2376.24"), tax_amount_l1=Decimal("23.76"),
            amount_with_tax_l1=Decimal("2400.00"),
            issue_date_l1=datetime(2026, 1, 10),
            counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
        ))
    db.commit()


def _ledger_line(db, code, day, debit=None, credit=None):
    """在测试账簿记一笔最简分录行（与 tests/unit/test_tax_declaration_periods.py 同款）。"""
    ledger = db.query(models_finance.Ledger).filter_by(code="test").one()
    account = db.query(models_finance.LedgerAccount).filter_by(
        ledger_id=ledger.id, code=code).one()
    move = models_finance.AccountMove(
        ledger_id=ledger.id, name=f"TEST-157-{day.isoformat()}-{code}",
        move_type="test", date_l1=day, state="draft",
    )
    db.add(move)
    db.flush()
    db.add(models_finance.AccountMoveLine(
        move_id=move.id, ledger_account_id=account.id,
        debit_l2=debit or Decimal("0"), credit_l2=credit or Decimal("0"),
        amount_residual_l2=debit or credit or Decimal("0"),
    ))
    db.flush()
    move.state = "posted"
    db.commit()


def _check(result, key):
    return next(c for c in result["checks"] if c["key"] == key)


@pytest.mark.usefixtures("fresh_tables")
class TestVatCheckBaselinePrefersDeclared:
    """#157：核对装载 vat 双轨——有实际申报数取实际数，缺证回落建议值。

    两条轨道共用同一组断言（装载值与缴款基准必须同一来源），只有 seed 与期望值不同，
    所以并成一张参数表；两个参数各自保留，缺证侧的回退语义不丢。
    """

    @pytest.mark.parametrize("declared_vat, expected, track", [
        pytest.param(GOLDEN_DECLARED, GOLDEN_DECLARED, "有实际申报数", id="actual"),
        pytest.param(None, GOLDEN_SUGGESTED, "缺证回落建议值", id="fallback"),
    ])
    def test_load_declared_values_matches_track(self, db, declared_vat, expected, track):
        _seed_golden_vat_row(db, declared_vat)

        declared = load_declared_values(db, 1, "2026-03")

        assert declared["unpaid_vat"] == expected, track
        assert declared["vat_payable_l1"] == expected, track

    @pytest.mark.parametrize("declared_vat, expected, track", [
        pytest.param(GOLDEN_DECLARED, GOLDEN_DECLARED, "有证", id="actual"),
        pytest.param(None, GOLDEN_SUGGESTED, "缺证", id="fallback"),
    ])
    def test_baseline_matches_payment_basis(self, db, declared_vat, expected, track):
        """一致性断言：同一快照下核对装载值 == 缴款基准（declared_amount_for）。"""
        _seed_golden_vat_row(db, declared_vat)

        vat_period, _ = resolve_declaration_periods(db, 1, "2026-03")
        loaded = load_declared_values(db, 1, "2026-03")["vat_payable_l1"]
        _, basis = declared_amount_for(db, 1, "vat", vat_period)

        assert loaded == basis == expected, track

    def test_confirmed_declaration_cannot_be_rewritten_as_missing_evidence(self, db):
        from sqlalchemy.exc import IntegrityError
        row = _seed_golden_vat_row(db, GOLDEN_DECLARED)
        identity = row.id
        # Same physical guard that rejected the old shared-fixture UPDATE.
        row.declared_vat_l1 = None
        row.verification_status = "pending"
        with pytest.raises(IntegrityError, match="已确认单据禁止改写或物理删除"):
            db.commit()
        db.rollback()
        saved = db.get(models_finance.VATDeclaration, identity)
        assert saved.declared_vat_l1 == GOLDEN_DECLARED
        assert saved.verification_status == "verified"
        assert load_declared_values(db, 1, "2026-03")["vat_payable_l1"] == GOLDEN_DECLARED

    def test_check_uses_actual_declared_amount(self, db):
        """2026-Q1 场景：快照镜像真实行，账面按实际数 71.28 转出未交增值税
        → snapshot 核对装载 71.28、增值税两项 diff=0 通过（外部填 71.28 核对通过）。"""
        _seed_golden_vat_row(db, GOLDEN_DECLARED)
        _seed_golden_invoices(db)
        _ledger_line(db, "222107", date(2026, 3, 15), credit=GOLDEN_DECLARED)
        _ledger_line(db, "222106", date(2026, 3, 15), debit=GOLDEN_DECLARED)

        result = TaxCheckEngine(db, 1).execute("2026-03")

        unpaid = _check(result, "unpaid_vat")
        assert unpaid["declared_exact"] == "71.28", "外部对照基准应装载实际申报数，不是建议值"
        assert unpaid["diff_exact"] == "0.00"
        assert unpaid["passed"] is True
        transfer = _check(result, "vat_payable_l1")
        assert transfer["declared_exact"] == "71.28"
        assert transfer["diff_exact"] == "0.00"
        assert transfer["passed"] is True
        # 发票侧（销售额/销项税额）与快照对齐，确认场景无其他噪声
        assert _check(result, "sales")["passed"] is True
        assert _check(result, "output_vat")["passed"] is True



@pytest.mark.usefixtures("fresh_tables")
class TestVatCheckBaselineAtHttpLayer:
    """#157 第三条：对照基准的取数要在公开入口（GET /api/tax/check）钉住。

    引擎直调用例只证明函数行为；软件与助手走的是这个端点，端点一旦绕过
    load_declared_values 自己拼基准，引擎用例照样绿、界面却报错数。
    每例用独立合成历史快照，缺证回落也走实际端点，不覆盖已锁定的申报。
    """

    def _checks(self, client, period="2026-03"):
        response = client.get("/api/tax/check", params={"period": period}, headers=HEADERS)
        assert response.status_code == 200, response.text
        return {row["key"]: row for row in response.json()["checks"]}

    @pytest.mark.parametrize("declared_vat,expected", [
        pytest.param(GOLDEN_DECLARED, GOLDEN_DECLARED, id="actual"),
        pytest.param(None, GOLDEN_SUGGESTED, id="fallback"),
    ])
    def test_http_check_uses_declared_evidence_when_verified(self, client, db, declared_vat, expected):
        row = _seed_golden_vat_row(db, declared_vat)
        _seed_golden_invoices(db)
        _ledger_line(db, "222107", date(2026, 3, 15), credit=expected)
        _ledger_line(db, "222106", date(2026, 3, 15), debit=expected)

        checks = self._checks(client)

        for key in ("unpaid_vat", "vat_payable_l1"):
            assert checks[key]["declared_exact"] == str(expected), key
            assert checks[key]["diff_exact"] == "0.00", key
            assert checks[key]["passed"] is True, key
        db.expire_all()
        assert row.declared_vat_l1 == declared_vat
        assert row.vat_payable_l1 == GOLDEN_SUGGESTED

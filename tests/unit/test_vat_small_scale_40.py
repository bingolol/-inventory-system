"""Issue #40 — 季度末月结/申报联动回归（独立测试数据库）。

覆盖：
- 未达到起征点：普票免征、专票 1%/3% 按交易计税、其他普票仍免；
- 专票把季度总额推过 30 万：全部销售额计税、不结转免税；
- 2025 年正好 30 万元：含本数，仍免征；
- 月结与申报共用同一套判断；申报快照销项税额取票面税额合计；
- 凭证借贷平衡；小规模放弃减免不产生 36 个月锁定记录。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures
from sqlalchemy import func

import models
import models_finance
from commands.base import dispatch
from commands.tax_declaration_commands import DeclareVAT
from test_support.period_source import explicit_test_period_id
from engine_tax import TaxAccrualEngine
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import ensure_default_account
from utils import _d, Q2


db = command_fixtures.signed_db


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    account = db.query(models.Account).filter(models.Account.code == "test").one()
    account.taxpayer_type_l3 = "small_scale"
    account.surcharge_halved_l3 = True
    db.flush()
    return db.query(Ledger).filter(Ledger.code == account.code).one()


def _account_id(db):
    return db.query(models.Account).filter(models.Account.code == "test").one().id


def _invoice(db, invoice_type, rate, revenue, tax, issue_date, invoice_no):
    inv = models.Invoice(
        account_id=_account_id(db), invoice_no=invoice_no, direction="out", invoice_type=invoice_type,
        tax_rate_l1=rate, amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="客户", seller_name="本公司", buyer_name="客户",
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    )
    db.add(inv)
    db.flush()
    return inv


def _ensure_service_product(db):
    """建一个服务类商品（不追踪库存），让 _sale_journal 的 product_id=1 不再是悬空引用。

    #247：用例给业务真相源字段传的实参，必须与该用例自己创建对象时的字段值一致；
    原来这里根本没建 Product，product_id=1 指向不存在的行，track_inventory=False
    只是「没有商品可查」时的唯一能跑通的值，绿灯不代表真实路径。
    """
    if db.query(models.Product).filter(models.Product.id == 1).first() is None:
        db.add(models.Product(id=1, account_id=1, name="服务样例", sku="SVC-001",
                              category="服务", unit="次",
                              purchase_price_l3=Decimal("0"), sale_price_l3=Decimal("100"),
                              track_inventory_l3=False))
        db.flush()


def _sale_journal(db, revenue, tax, move_date, source_id):
    _ensure_service_product(db)
    post_journal(db, 1, "sale_order", {
        "partner_id": 1,
        "total_with_tax": revenue + tax,
        "total_without_tax": revenue,
        "tax_amount": tax,
        # 服务类商品（track_inventory_l3=False）：与 product_id=1 的真实形态一致，
        # 不能一边建追踪商品一边传 False（#247）
        "items": [{"product_id": 1, "quantity": 1, "unit_cost": 0, "track_inventory": False}],
        "account_config": {"taxpayer_type": "small_scale"},
        "date": move_date,
        "source_model": "sale_order",
        "source_id": source_id,
    })
    db.flush()


def _net_credit(db, ledger_id, code):
    la = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code,
    ).one()
    credit, debit = db.query(
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMoveLine.ledger_account_id == la.id,
    ).one()
    return (_d(credit) - _d(debit)).quantize(Q2)


def _exemption_amount(db, ledger_id):
    move = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == "vat_exemption",
        AccountMove.is_reversal == False,
    ).first()
    if not move:
        return Decimal("0.00")
    la = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "222103",
    ).one()
    line = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == move.id,
        AccountMoveLine.ledger_account_id == la.id,
    ).one()
    return _d(line.debit_l2).quantize(Q2)


def _assert_moves_balanced(db, ledger_id):
    rows = db.query(
        AccountMove.id,
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
    ).join(AccountMoveLine, AccountMoveLine.move_id == AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
    ).group_by(AccountMove.id).all()
    for move_id, debit, credit in rows:
        assert _d(debit) == _d(credit), f"凭证 {move_id} 借贷不平: {debit} != {credit}"


def _declare(db, account_id, period):
    result = dispatch(DeclareVAT(account_id=account_id, operator="user", period=period), db)
    db.flush()
    declaration = db.query(models_finance.VATDeclaration).filter(
        models_finance.VATDeclaration.account_id == account_id,
        models_finance.VATDeclaration.period == period,
    ).one()
    return result, declaration


class TestQuarterEndMonthClose:
    def test_under_threshold_partial_waiver_other_ordinary_exempt(self, db, ledger):
        """季度 12 万：普票免、专票 1%/3% 按交易缴、其他普票仍免。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("100000"), Decimal("1000"), date(2026, 2, 10), "OUT-ORD-40-1")
        _invoice(db, "special", Decimal("0.01"), Decimal("10000"), Decimal("100"), date(2026, 2, 15), "OUT-SPC-40-1")
        _invoice(db, "special", Decimal("0.03"), Decimal("10000"), Decimal("300"), date(2026, 3, 10), "OUT-SPC-40-3")
        _sale_journal(db, Decimal("120000"), Decimal("1400"), date(2026, 3, 20), 4001)

        result = TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2026-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2026-03"))
        db.flush()

        assert result["status"] == "ok"
        # 用 Decimal 比较，不用 float 等值：出现分位税额时浮点等值会脆
        assert Decimal(str(result["curr_vat"])) == Decimal("400.00")
        assert _exemption_amount(db, ledger.id) == Decimal("1000.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("400.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2026-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("400.00")  # 附加税基数
        assert _d(declaration.output_tax_l1) == Decimal("1400.00")  # 票面税额合计
        # 加 account 过滤：不带作用域的绝对计数，一旦 fixture 播种了历史行就误红
        assert db.query(models.TaxpayerTypeHistory).filter(
            models.TaxpayerTypeHistory.account_id == _account_id(db),
            models.TaxpayerTypeHistory.is_initial == False,
        ).count() == 0

    def test_special_invoice_pushes_quarter_over_threshold(self, db, ledger):
        """普票 25 万 + 3% 专票 5 万 = 正好 30 万 → 全部销售额计税。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("250000"), Decimal("2500"), date(2026, 1, 20), "OUT-ORD-40-2")
        _invoice(db, "special", Decimal("0.03"), Decimal("50000"), Decimal("1500"), date(2026, 2, 20), "OUT-SPC-40-2")
        _sale_journal(db, Decimal("300000"), Decimal("4000"), date(2026, 3, 20), 4002)

        result = TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2026-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2026-03"))
        db.flush()

        assert result["status"] == "ok"
        assert Decimal(str(result["curr_vat"])) == Decimal("4000.00")
        assert _exemption_amount(db, ledger.id) == Decimal("0.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("4000.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2026-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("4000.00")
        assert _d(declaration.output_tax_l1) == Decimal("4000.00")

    def test_tax_report_uses_unified_boundary_2027(self, db, ledger):
        """报表路径同样走统一判断：2027 年（2026—2027 档）正好 30 万元应全额计税。

        注意：本层直测路由私有 helper `_calculate_tax_data`（unit 层没有 client
        fixture，走不了 HTTP）。helper 改名或拆模块时本条会红，那属代码搬家；
        接缝级同值断言在 integration 层的税率身份用例里。
        """
        from routers.tax import _calculate_tax_data
        account_id = _account_id(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2027, 2, 10), "OUT-REPORT-2027")
        data = _calculate_tax_data(db, account_id, datetime(2027, 1, 1), datetime(2027, 4, 1))
        assert data["tax_payable"] == Decimal("3000.00")
        assert data["output_tax_l1"] == Decimal("3000.00")
        # 与引擎口径交叉核对：报表路径与计提路径必须同值
        from engine_tax import TaxAccrualEngine
        accrued = TaxAccrualEngine(db).execute(account_id=account_id, period="2027-03", account_period_id=explicit_test_period_id(db, account_id, "2027-03"))
        assert Decimal(str(accrued["curr_vat"])) == data["tax_payable"], (
            f"报表 {data['tax_payable']} ≠ 引擎 {accrued['curr_vat']}")

    def test_tax_report_uses_unified_boundary_2024(self, db, ledger):
        """报表路径同样走统一判断：2024 年（2023—2025 档）正好 30 万元仍免征。"""
        from routers.tax import _calculate_tax_data
        account_id = _account_id(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2024, 2, 10), "OUT-REPORT-2024")
        data = _calculate_tax_data(db, account_id, datetime(2024, 1, 1), datetime(2024, 4, 1))
        assert data["tax_payable"] == Decimal("0.00")
        assert data["output_tax_l1"] == Decimal("3000.00")

    def test_unsupported_special_rate_fails_explicitly(self, db, ledger):
        """1%/3% 以外的小规模专票税率必须显式报错，不能静默按 1% 计税。"""
        _invoice(db, "special", Decimal("0.05"), Decimal("10000"), Decimal("500"), date(2026, 2, 1), "OUT-SPC-5PCT")
        with pytest.raises(BusinessError) as failure:
            TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2026-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2026-03"))
        # 钉错误码（同文件 test_engine_validates_historical_small_scale_rates 已这么写）：
        # 只断文案时，改标点即红、换错误码反而可能仍绿
        assert failure.value.code is ErrorCode.VAT_INVOICE_RATE_UNSUPPORTED
        # 被拒后不得留下任何计提凭证（读代码知先聚合后计提，但这是用例保证）
        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type.in_(("tax_income", "tax_income_reversal")),
        ).count() == 0, "税率不支持被拒后不应落计提凭证"
        assert "仅 1%/3%" in str(failure.value)

    def test_2025_exactly_300k_still_exempt(self, db, ledger):
        """2023—2025 含本数：正好 30 万元仍免征，减免额全额结转。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2025, 2, 10), "OUT-ORD-2025")
        _sale_journal(db, Decimal("300000"), Decimal("3000"), date(2025, 3, 20), 4003)

        result = TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2025-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2025-03"))
        db.flush()

        assert result["status"] == "ok"
        assert Decimal(str(result["curr_vat"])) == Decimal("0.00")
        assert _exemption_amount(db, ledger.id) == Decimal("3000.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("0.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2025-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("0.00")


class TestOrdinaryRateValidation:
    def test_ordinary_3pct_small_scale_rejected(self, db, ledger):
        """小规模普票 3% 应按专票处理；聚合层必须显式拒绝，不能按 1% 少计。"""
        _invoice(db, "ordinary", Decimal("0.03"), Decimal("10000"), Decimal("300"),
                 date(2026, 2, 1), "OUT-ORD-3PCT-40")
        with pytest.raises(BusinessError) as failure:
            TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2026-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2026-03"))
        assert "普通发票" in str(failure.value)
        assert "3% 放弃减税请开具专用发票" in str(failure.value)
        assert failure.value.code is ErrorCode.VAT_INVOICE_RATE_UNSUPPORTED
        # 被拒后不得留下任何计提凭证（读代码知先聚合后计提，但这是用例保证）
        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type.in_(("tax_income", "tax_income_reversal")),
        ).count() == 0, "税率不支持被拒后不应落计提凭证"


class TestHistoricalProfile:
    """主体类型变更后，历史属期必须按当时身份计算（#40 双轴审查修复回归）。"""

    def _convert_to_general_now(self, db):
        """用真实身份变更命令把账本转成一般纳税人（不手写历史行）。

        原来直接 `db.add(models.TaxpayerTypeHistory(...))` 绕过
        `services.taxpayer_history.record_type_change`：
        身份变更命令若回归（例如漏写 confirmed_at / 漏建基线行），
        这一族用例全绿。
        """
        from services.taxpayer_history import record_type_change

        account = db.query(models.Account).filter(models.Account.code == "test").one()
        # 先补小规模基线（2024-01-01），再由命令切到一般（2026-01-01）
        record_type_change(db, account, "small_scale",
                           effective_date=date(2024, 1, 1),
                           basis="测试身份变更：初始小规模")
        record_type_change(db, account, "general",
                           effective_date=date(2026, 1, 1),
                           basis="测试身份变更：转一般")
        db.flush()

    def test_engine_validates_historical_small_scale_rates(self, db, ledger):
        """现已转一般：2025 所属期仍按小规模校验专票税率，5% 必须显式报错。"""
        self._convert_to_general_now(db)
        _invoice(db, "special", Decimal("0.05"), Decimal("10000"), Decimal("500"), date(2025, 2, 1), "OUT-SPC-5PCT-HIST")
        with pytest.raises(BusinessError) as failure:
            TaxAccrualEngine(db).execute(account_id=_account_id(db), period="2025-03", account_period_id=explicit_test_period_id(db, _account_id(db), "2025-03"))
        assert "仅 1%/3%" in str(failure.value)
        assert failure.value.code is ErrorCode.VAT_INVOICE_RATE_UNSUPPORTED
        # 被拒后不得留下任何计提凭证（读代码知先聚合后计提，但这是用例保证）
        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type.in_(("tax_income", "tax_income_reversal")),
        ).count() == 0, "税率不支持被拒后不应落计提凭证"

    def test_report_and_declaration_use_period_profile(self, db, ledger):
        """现已转一般：2024-Q1 报表与申报仍按小规模含本数免征。"""
        self._convert_to_general_now(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2024, 2, 10), "OUT-ORD-HIST-2024")
        from routers.tax import _calculate_tax_data
        data = _calculate_tax_data(db, 1, datetime(2024, 1, 1), datetime(2024, 4, 1))
        assert data["tax_payable"] == Decimal("0.00")
        assert data["output_tax_l1"] == Decimal("3000.00")

        _, declaration = _declare(db, _account_id(db), "2024-Q1")
        assert declaration.taxpayer_type == "small_scale"
        assert _d(declaration.vat_payable_l1) == Decimal("0.00")

    def test_declare_general_month_uses_period_type(self, db, ledger):
        """现已转一般：月度期间按一般纳税人申报，不再依赖命令默认值。"""
        self._convert_to_general_now(db)
        _, declaration = _declare(db, _account_id(db), "2026-02")
        assert declaration.taxpayer_type == "general"

    def test_accounting_guide_uses_period_profile(self, db, ledger):
        """现已转一般：2024-Q1 会计指引仍按小规模身份展示。"""
        self._convert_to_general_now(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("100000"), Decimal("1000"),
                 date(2024, 2, 10), "OUT-ORD-GUIDE-2024")
        from accounting_guide.tax_modules import build_module_vat

        account = db.query(models.Account).filter(models.Account.code == "test").one()
        data = build_module_vat(
            db, _account_id(db), datetime(2024, 1, 1), datetime(2024, 4, 1), account,
        )
        assert data["taxpayer_type"] == "small_scale"
        assert data["vat_payable_l1"] == 0.0

    def test_accounting_guide_general_ordinary_tax_keeps_gross(self, db, ledger):
        """一般纳税人 ordinary_tax 仍取销项税额，保持旧 API 语义。"""
        self._convert_to_general_now(db)
        _invoice(db, "ordinary", Decimal("0.06"), Decimal("10000"), Decimal("600"),
                 date(2026, 2, 10), "OUT-GEN-GUIDE-2026")
        from accounting_guide.tax_modules import build_module_vat

        account = db.query(models.Account).filter(models.Account.code == "test").one()
        data = build_module_vat(
            db, _account_id(db), datetime(2026, 1, 1), datetime(2026, 4, 1), account,
        )
        assert data["taxpayer_type"] == "general"
        assert data["ordinary_tax"] == 600.0

    def test_period_type_mismatch_is_structured(self, db, ledger):
        """季度期间落在已转一般的属期时，显式报期间类型不匹配。"""
        self._convert_to_general_now(db)
        with pytest.raises(BusinessError) as failure:
            _declare(db, _account_id(db), "2026-Q1")
        assert failure.value.code is ErrorCode.VAT_PERIOD_TYPE_MISMATCH
        # 只断「抛了」不够：还要证明被拒后没有落申报行。
        # 命令在 resolve_vat_period 处就抛（tax_declaration_commands.py:68-69），
        # 但这是读代码的结论；换成「先写后校验」时这条断言会红。
        db.expire_all()
        assert db.query(models_finance.VATDeclaration).filter(
            models_finance.VATDeclaration.account_id == _account_id(db),
            models_finance.VATDeclaration.period == "2026-Q1",
        ).count() == 0, "期间类型不匹配被拒后不应落申报行"


class TestMCPPeriodType:
    def test_period_type_is_derived_from_format(self):
        """格式只校验节奏，不把按月小规模误判为一般纳税人。"""
        from mcp_server.tools import _validate_period_by_taxpayer

        assert _validate_period_by_taxpayer(period="2024-Q1",
                                            tool_name="declare_vat") == "quarterly"
        assert _validate_period_by_taxpayer(period="2024-06",
                                            tool_name="declare_vat") == "monthly"
        # 月结与纳税人类型无关：YYYY-MM 恒返回空串
        assert _validate_period_by_taxpayer(period="2026-07",
                                            tool_name="month_end_close") == ""
        # 格式不符时显式报错，不静默返回
        with pytest.raises(BusinessError) as failure:
            _validate_period_by_taxpayer(period="2026-7",
                                         tool_name="month_end_close")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
